//! Command quoting/splitting, executable lookup (`which`), desktop openers, and Flatpak probing.
//! Mirrors `pkg/platform_compat.py`.

use std::env;
use std::io;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use crate::features::{IS_MACOS, IS_WINDOWS};
use crate::paths::{expand_user, home_dir, macos_app_executable};

pub const EXTERNAL_OPEN_DISABLED_ENV: &str = "OPENBOX_DISABLE_EXTERNAL_OPEN";
pub const FLATPAK_PROBE_TIMEOUT_SECONDS: u64 = 5;
#[cfg(windows)]
const WINDOWS_EXECUTABLE_SUFFIXES: &[&str] = &[".exe", ".bat", ".cmd", ".com", ".lnk", ".ps1"];

/// Split a command line using MSVCRT quoting rules (cross-platform testable).
pub fn split_windows_command(command: &str) -> Vec<String> {
    let chars: Vec<char> = command.chars().collect();
    let len = chars.len();
    let mut args = Vec::new();
    let mut current = String::new();
    let mut in_quotes = false;
    let mut started = false;
    let mut idx = 0;

    while idx < len {
        let ch = chars[idx];
        if (ch == ' ' || ch == '\t') && !in_quotes {
            if started {
                args.push(std::mem::take(&mut current));
                started = false;
            }
            idx += 1;
            continue;
        }
        if ch == '"' {
            if in_quotes && idx + 1 < len && chars[idx + 1] == '"' {
                current.push('"');
                idx += 2;
                continue;
            }
            in_quotes = !in_quotes;
            started = true;
            idx += 1;
            continue;
        }
        if ch == '\\' {
            let mut bs = 0;
            while idx < len && chars[idx] == '\\' {
                bs += 1;
                idx += 1;
            }
            if idx < len && chars[idx] == '"' {
                for _ in 0..(bs / 2) {
                    current.push('\\');
                }
                if bs % 2 == 1 {
                    current.push('"');
                } else {
                    in_quotes = !in_quotes;
                }
                idx += 1;
            } else {
                for _ in 0..bs {
                    current.push('\\');
                }
            }
            started = true;
            continue;
        }
        current.push(ch);
        started = true;
        idx += 1;
    }
    if in_quotes || started {
        args.push(current);
    }
    args
}

/// Split a POSIX shell-quoted command line (matching `shlex.split`).
pub fn split_posix_command(command: &str) -> Result<Vec<String>, String> {
    let mut args = Vec::new();
    let mut current = String::new();
    let mut in_single = false;
    let mut in_double = false;
    let mut token_started = false;
    let mut chars = command.chars().peekable();

    while let Some(ch) = chars.next() {
        if in_single {
            if ch == '\'' {
                in_single = false;
            } else {
                current.push(ch);
            }
            continue;
        }
        if in_double {
            match ch {
                '"' => in_double = false,
                '\\' => {
                    if let Some(&next) = chars.peek() {
                        if matches!(next, '"' | '\\' | '$' | '`' | '\n') {
                            let c = chars.next().expect("peeked");
                            if c != '\n' {
                                current.push(c);
                            }
                        } else {
                            current.push('\\');
                        }
                    } else {
                        return Err("No closing quotation".to_owned());
                    }
                }
                _ => current.push(ch),
            }
            continue;
        }
        match ch {
            c if c.is_whitespace() => {
                if token_started {
                    args.push(std::mem::take(&mut current));
                    token_started = false;
                }
            }
            '\'' => {
                in_single = true;
                token_started = true;
            }
            '"' => {
                in_double = true;
                token_started = true;
            }
            '\\' => {
                if let Some(next) = chars.next() {
                    if next != '\n' {
                        current.push(next);
                        token_started = true;
                    }
                } else {
                    return Err("No escaped character".to_owned());
                }
            }
            _ => {
                current.push(ch);
                token_started = true;
            }
        }
    }
    if in_single || in_double {
        return Err("No closing quotation".to_owned());
    }
    if token_started {
        args.push(current);
    }
    Ok(args)
}

pub fn split_command(command: &str) -> Result<Vec<String>, String> {
    if command.trim().is_empty() {
        return Ok(Vec::new());
    }
    if IS_WINDOWS {
        Ok(split_windows_command(command))
    } else {
        split_posix_command(command)
    }
}

pub fn join_command(parts: &[String]) -> String {
    if IS_WINDOWS {
        parts
            .iter()
            .map(|p| quote_windows_arg(p))
            .collect::<Vec<_>>()
            .join(" ")
    } else {
        parts
            .iter()
            .map(|p| quote_posix_arg(p))
            .collect::<Vec<_>>()
            .join(" ")
    }
}

fn quote_posix_arg(arg: &str) -> String {
    if arg.is_empty() {
        return "''".to_owned();
    }
    if arg.chars().all(|c| {
        c.is_ascii_alphanumeric()
            || matches!(c, '@' | '%' | '+' | '=' | ':' | ',' | '.' | '/' | '-' | '_')
    }) {
        return arg.to_owned();
    }
    format!("'{}'", arg.replace('\'', "'\"'\"'"))
}

fn quote_windows_arg(arg: &str) -> String {
    if !arg.is_empty() && !arg.contains([' ', '\t', '"']) {
        return arg.to_owned();
    }
    let mut out = String::from("\"");
    let mut bs = 0;
    for ch in arg.chars() {
        if ch == '\\' {
            bs += 1;
        } else if ch == '"' {
            for _ in 0..(bs * 2 + 1) {
                out.push('\\');
            }
            out.push('"');
            bs = 0;
        } else {
            for _ in 0..bs {
                out.push('\\');
            }
            bs = 0;
            out.push(ch);
        }
    }
    for _ in 0..(bs * 2) {
        out.push('\\');
    }
    out.push('"');
    out
}

pub fn is_executable(path: &Path) -> bool {
    if !path.is_file() {
        return false;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::metadata(path)
            .map(|m| (m.permissions().mode() & 0o111) != 0)
            .unwrap_or(false)
    }
    #[cfg(windows)]
    {
        let ext = path
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| format!(".{}", s.to_lowercase()))
            .unwrap_or_default();
        WINDOWS_EXECUTABLE_SUFFIXES.contains(&ext.as_str())
    }
}

/// Pure-Rust `shutil.which` equivalent.
pub fn which(binary: &str) -> Option<PathBuf> {
    let trimmed = binary.trim();
    if trimmed.is_empty() {
        return None;
    }
    let as_path = Path::new(trimmed);
    if as_path.components().count() > 1 {
        if is_executable(as_path) {
            return Some(as_path.to_path_buf());
        }
        // Windows `shutil.which` probes `PATHEXT` for an explicit path too, so
        // `which(r"C:\Tools\7z")` finds `7z.exe` instead of failing.
        #[cfg(windows)]
        {
            for ext in WINDOWS_EXECUTABLE_SUFFIXES {
                let with_ext = PathBuf::from(format!("{trimmed}{ext}"));
                if is_executable(&with_ext) {
                    return Some(with_ext);
                }
            }
        }
        return None;
    }
    let path_var = env::var_os("PATH")?;
    for dir in env::split_paths(&path_var) {
        let candidate = dir.join(trimmed);
        if is_executable(&candidate) {
            return Some(candidate);
        }
        #[cfg(windows)]
        {
            for ext in WINDOWS_EXECUTABLE_SUFFIXES {
                let with_ext = dir.join(format!("{trimmed}{ext}"));
                if is_executable(&with_ext) {
                    return Some(with_ext);
                }
            }
        }
    }
    None
}

pub fn executable_paths(commands: &[&str]) -> Vec<String> {
    commands
        .iter()
        .filter_map(|cmd| which(cmd).map(|p| p.to_string_lossy().into_owned()))
        .collect()
}

pub fn resolve_native_executable(name: &str) -> Option<String> {
    let text = name.trim();
    if text.is_empty() {
        return None;
    }
    if text.ends_with(".app") && IS_MACOS {
        let mut folders = vec![PathBuf::from("/Applications")];
        if let Some(home) = home_dir() {
            folders.push(home.join("Applications"));
        }
        for folder in folders {
            if let Some(prefix) = text.strip_suffix("*.app") {
                if let Ok(entries) = std::fs::read_dir(&folder) {
                    let mut matches: Vec<PathBuf> = entries
                        .flatten()
                        .map(|e| e.path())
                        .filter(|p| {
                            p.file_name()
                                .and_then(|n| n.to_str())
                                .is_some_and(|n| n.starts_with(prefix) && n.ends_with(".app"))
                        })
                        .collect();
                    matches.sort();
                    for bundle in matches {
                        if let Some(exec) = macos_app_executable(&bundle) {
                            return Some(exec.to_string_lossy().into_owned());
                        }
                    }
                }
            } else if let Some(exec) = macos_app_executable(&folder.join(text)) {
                return Some(exec.to_string_lossy().into_owned());
            }
        }
        return None;
    }
    which(text).map(|p| p.to_string_lossy().into_owned())
}

pub fn external_open_disabled() -> bool {
    env::var(EXTERNAL_OPEN_DISABLED_ENV).ok().is_some_and(|v| {
        matches!(
            v.trim().to_lowercase().as_str(),
            "1" | "true" | "yes" | "on"
        )
    })
}

#[cfg(windows)]
fn win_shell_open(target: &str) -> io::Result<()> {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use windows_sys::Win32::UI::Shell::ShellExecuteW;

    const SW_SHOWNORMAL: i32 = 1;
    let verb: Vec<u16> = OsStr::new("open").encode_wide().chain(Some(0)).collect();
    let file: Vec<u16> = OsStr::new(target).encode_wide().chain(Some(0)).collect();
    // SAFETY: `verb` and `file` are valid null-terminated UTF-16 strings for the call duration.
    let rc = unsafe {
        ShellExecuteW(
            std::ptr::null_mut(),
            verb.as_ptr(),
            file.as_ptr(),
            std::ptr::null(),
            std::ptr::null(),
            SW_SHOWNORMAL,
        )
    };
    if (rc as isize) <= 32 {
        return Err(io::Error::other(format!(
            "ShellExecuteW failed with code {}",
            rc as isize
        )));
    }
    Ok(())
}

fn spawn_detached(cmd: Command) -> io::Result<()> {
    spawn_detached_pid(cmd).map(|_| ())
}

/// Spawn a detached background child with stdio silenced, returning its OS PID while reaping it.
pub fn spawn_detached_pid(mut cmd: Command) -> io::Result<u32> {
    let mut child = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()?;
    let pid = child.id();
    // Reap short-lived desktop opener children so long-running servers do not accumulate zombies.
    let _ = std::thread::Builder::new()
        .name("openbox-reap-open".to_owned())
        .spawn(move || {
            let _ = child.wait();
        });
    Ok(pid)
}

pub fn open_path(target: &str) -> io::Result<()> {
    if external_open_disabled() {
        return Err(io::Error::new(
            io::ErrorKind::NotFound,
            format!("External opening is disabled ({EXTERNAL_OPEN_DISABLED_ENV} is set)."),
        ));
    }
    let clean = target.trim();
    if clean.is_empty() || clean.contains('\0') {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Invalid target path.",
        ));
    }
    #[cfg(windows)]
    {
        win_shell_open(clean)
    }
    #[cfg(not(windows))]
    {
        let safe_arg = if clean.starts_with('-') {
            format!("./{clean}")
        } else {
            clean.to_owned()
        };
        if IS_MACOS {
            let mut cmd = Command::new("/usr/bin/open");
            cmd.arg(safe_arg);
            return spawn_detached(cmd);
        }
        let opener = which("xdg-open").ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::NotFound,
                "xdg-open is required to open files and folders.",
            )
        })?;
        let mut cmd = Command::new(opener);
        cmd.arg(safe_arg);
        spawn_detached(cmd)
    }
}

/// Render `path` for `explorer /select,<path>`.
///
/// `explorer` parses that single argument itself: it does not understand `/`
/// separators, and a comma in the path makes it treat the remainder as a second
/// selection, so such paths report `None` and the caller falls back to opening
/// the containing folder.
fn windows_select_argument(path: &Path) -> Option<String> {
    let native = path.to_string_lossy().replace('/', "\\");
    (!native.contains(',')).then_some(native)
}

/// Argument for macOS `/usr/bin/open -R <path>`.
///
/// `open` would read a leading `-` as a flag, so pass the resolved absolute path
/// whenever one is available and fall back to a `./` prefix.
fn macos_reveal_argument(path: &Path) -> String {
    let resolved = std::fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
    let text = resolved.to_string_lossy().into_owned();
    if text.starts_with('-') {
        format!("./{text}")
    } else {
        text
    }
}

pub fn reveal_path(target: &Path) -> io::Result<()> {
    let path = expand_user(target);
    if external_open_disabled() {
        return Err(io::Error::new(
            io::ErrorKind::NotFound,
            format!("External opening is disabled ({EXTERNAL_OPEN_DISABLED_ENV} is set)."),
        ));
    }
    if IS_WINDOWS {
        if path.is_file() {
            match windows_select_argument(&path) {
                Some(native) => {
                    let mut cmd = Command::new("explorer");
                    cmd.arg(format!("/select,{native}"));
                    return spawn_detached(cmd);
                }
                None => {
                    let dir = path.parent().unwrap_or(path.as_path());
                    return open_path(&dir.to_string_lossy());
                }
            }
        } else {
            return open_path(&path.to_string_lossy());
        }
    }
    if IS_MACOS && path.exists() {
        let mut cmd = Command::new("/usr/bin/open");
        cmd.args(["-R", &macos_reveal_argument(&path)]);
        return spawn_detached(cmd);
    }
    let dir = if path.is_dir() {
        path.as_path()
    } else {
        path.parent().unwrap_or(path.as_path())
    };
    open_path(&dir.to_string_lossy())
}

pub fn open_url(url: &str) -> io::Result<()> {
    let trimmed = url.trim();
    let lower = trimmed.to_ascii_lowercase();
    if !(lower.starts_with("http://") || lower.starts_with("https://")) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Only http:// and https:// URLs may be opened.",
        ));
    }
    open_path(trimmed)
}

pub fn browser_application_commands() -> Vec<String> {
    if IS_WINDOWS {
        let mut out = Vec::new();
        for var in ["ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"] {
            if let Some(base) = env::var_os(var).filter(|v| !v.is_empty()) {
                let b = PathBuf::from(base);
                out.push(
                    b.join("Microsoft/Edge/Application/msedge.exe")
                        .to_string_lossy()
                        .into_owned(),
                );
                out.push(
                    b.join("Google/Chrome/Application/chrome.exe")
                        .to_string_lossy()
                        .into_owned(),
                );
                out.push(
                    b.join("BraveSoftware/Brave-Browser/Application/brave.exe")
                        .to_string_lossy()
                        .into_owned(),
                );
            }
        }
        out.extend(
            [
                "msedge.exe",
                "chrome.exe",
                "brave.exe",
                "chromium.exe",
                "firefox.exe",
            ]
            .into_iter()
            .map(String::from),
        );
        return out;
    }
    if IS_MACOS {
        return vec![
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "firefox",
        ]
        .into_iter()
        .map(String::from)
        .collect();
    }
    vec![
        "chromium",
        "chromium-browser",
        "google-chrome",
        "google-chrome-stable",
        "brave-browser",
        "microsoft-edge",
        "microsoft-edge-stable",
        "firefox",
    ]
    .into_iter()
    .map(String::from)
    .collect()
}

pub fn resolve_browser_application() -> Option<String> {
    for cand in browser_application_commands() {
        let p = Path::new(&cand);
        if p.is_absolute() || cand.contains(std::path::MAIN_SEPARATOR) {
            if p.is_file() {
                return Some(cand);
            }
            continue;
        }
        if let Some(found) = which(&cand) {
            return Some(found.to_string_lossy().into_owned());
        }
    }
    None
}

/// Spawn `cmd` with stdin closed and wait up to `timeout`, draining stdout/stderr on
/// helper threads to avoid pipe deadlocks and capping captured output at `max_capture` bytes.
pub fn run_command_timeout(
    mut cmd: Command,
    timeout: Duration,
    max_capture: usize,
) -> io::Result<std::process::Output> {
    use std::io::Read;

    fn read_capped<R: Read>(mut r: R, cap: usize) -> Vec<u8> {
        let mut captured = Vec::new();
        let mut chunk = [0u8; 8192];
        loop {
            match r.read(&mut chunk) {
                Ok(0) | Err(_) => break,
                Ok(n) => {
                    if captured.len() < cap {
                        let take = (cap - captured.len()).min(n);
                        captured.extend_from_slice(&chunk[..take]);
                    }
                }
            }
        }
        captured
    }

    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        // Isolate child into its own process group so timeouts terminate grandchildren cleanly.
        // SAFETY: `setpgid(0, 0)` is async-signal-safe and called in the pre-exec child hook.
        unsafe {
            cmd.pre_exec(|| {
                libc::setpgid(0, 0);
                Ok(())
            });
        }
    }
    let mut child = cmd.spawn()?;
    let pid = child.id() as i32;
    let stdout_pipe = child.stdout.take();
    let stderr_pipe = child.stderr.take();
    let deadline = Instant::now() + timeout;

    let out_h = std::thread::spawn(move || {
        stdout_pipe
            .map(|r| read_capped(r, max_capture))
            .unwrap_or_default()
    });
    let err_h = std::thread::spawn(move || {
        stderr_pipe
            .map(|r| read_capped(r, max_capture))
            .unwrap_or_default()
    });

    let status = loop {
        match child.try_wait() {
            Ok(Some(st)) => break Ok(st),
            Ok(None) => {
                if Instant::now() >= deadline {
                    crate::process::terminate_process_tree(pid, true, Some(pid));
                    let _ = child.kill();
                    let _ = child.wait();
                    break Err(io::Error::new(
                        io::ErrorKind::TimedOut,
                        "Command exceeded execution timeout.",
                    ));
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(e) => {
                crate::process::terminate_process_tree(pid, true, Some(pid));
                let _ = child.kill();
                let _ = child.wait();
                break Err(e);
            }
        }
    }?;
    let stdout = out_h.join().unwrap_or_default();
    let stderr = err_h.join().unwrap_or_default();
    Ok(std::process::Output {
        status,
        stdout,
        stderr,
    })
}

/// Probe `flatpak info <app_id>` with a 5-second timeout.
pub fn flatpak_app_installed(app_id: &str) -> bool {
    let mut cmd = Command::new("flatpak");
    cmd.args(["info", app_id]);
    run_command_timeout(
        cmd,
        Duration::from_secs(FLATPAK_PROBE_TIMEOUT_SECONDS),
        64 * 1024,
    )
    .is_ok_and(|out| out.status.success())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A unique scratch directory under the system temp dir (the crate has no
    /// `tempfile` dependency).
    fn scratch_dir(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "openbox-shell-test-{}-{tag}-{:?}",
            std::process::id(),
            std::thread::current().id()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("scratch dir");
        dir
    }

    #[test]
    fn windows_select_argument_normalizes_separators_and_rejects_commas() {
        assert_eq!(
            windows_select_argument(Path::new(r"C:\Games\Quake\save.sav")),
            Some(r"C:\Games\Quake\save.sav".to_owned())
        );
        // Forward slashes are normalized for `explorer /select,`.
        assert_eq!(
            windows_select_argument(Path::new("C:/Games/Quake/save.sav")),
            Some(r"C:\Games\Quake\save.sav".to_owned())
        );
        // A comma splits explorer's argument, so the caller must fall back.
        assert_eq!(
            windows_select_argument(Path::new(r"C:\Games\Quake, GOTY\save.sav")),
            None
        );
    }

    #[test]
    fn macos_reveal_argument_never_returns_a_flag_like_path() {
        let dir = scratch_dir("reveal");
        let file = dir.join("save.sav");
        std::fs::write(&file, b"SAVE").expect("write");
        // A resolvable path is passed as its canonical absolute form.
        let arg = macos_reveal_argument(&file);
        // Canonical form is a POSIX absolute path on macOS/Linux and the
        // verbatim long path on Windows; either way it is never flag-like.
        #[cfg(not(windows))]
        assert!(arg.starts_with('/'), "arg={arg}");
        assert!(!arg.starts_with('-'), "arg={arg}");
        assert!(arg.ends_with("save.sav"), "arg={arg}");
        let _ = std::fs::remove_dir_all(&dir);

        // A missing relative path that starts with `-` keeps the `./` guard.
        let arg = macos_reveal_argument(Path::new("-dash-start.sav"));
        assert!(!arg.starts_with('-'), "arg={arg}");
    }

    #[test]
    fn which_resolves_multi_component_paths_without_probing_path_var() {
        let dir = scratch_dir("which");
        // Windows executables need a PATHEXT suffix to count as executable.
        let tool = dir.join(if cfg!(windows) { "tool.exe" } else { "tool" });
        std::fs::write(&tool, b"#!/bin/sh\nexit 0\n").expect("write");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&tool, std::fs::Permissions::from_mode(0o755)).expect("chmod");
        }
        let found = which(&tool.to_string_lossy()).expect("explicit path resolves");
        assert_eq!(found, tool);
        // A missing path stays unresolved rather than guessing.
        let missing = dir.join("nope");
        assert!(which(&missing.to_string_lossy()).is_none());
        let _ = std::fs::remove_dir_all(&dir);
    }
}
