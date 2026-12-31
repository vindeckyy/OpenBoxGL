//! Cross-platform process liveness, signaling, process-group trees, session identity
//! inspection, and child-process environment scrubbing.
//! Mirrors `pkg/platform_compat.py` lines 425-1015 & 1770-1969.

use std::ffi::{OsStr, OsString};
use std::path::Path;

/// Verified OS process identity pairing PID with an OS-level start token
/// so PID reuse cannot alias an unrelated process.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct ProcessIdentity {
    pub pid: i32,
    pub start_token: String,
}

/// True when `pid` exists in the OS process table as a dead/zombie entry.
pub fn process_is_zombie(pid: i32) -> bool {
    if pid <= 0 {
        return false;
    }
    #[cfg(target_os = "linux")]
    {
        let Ok(stat) = std::fs::read_to_string(format!("/proc/{pid}/stat")) else {
            return false;
        };
        let Some((_, after_comm)) = stat.rsplit_once(')') else {
            return false;
        };
        matches!(after_comm.split_whitespace().next(), Some("Z" | "X" | "x"))
    }
    #[cfg(target_os = "macos")]
    {
        // A zombie still answers `kill(pid, 0)` and still reports its start
        // time, so a check that only looks at liveness treats an unreaped game
        // child as running forever.
        macos_impl::is_zombie(pid)
    }
    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    {
        false
    }
}

/// Resolved executable image path for `pid`, or empty string when unavailable.
pub fn process_exe(pid: i32) -> String {
    if pid <= 0 {
        return String::new();
    }
    #[cfg(target_os = "linux")]
    {
        std::fs::read_link(format!("/proc/{pid}/exe"))
            .ok()
            .map(|p| {
                let raw = p.to_string_lossy();
                raw.strip_suffix(" (deleted)")
                    .unwrap_or(raw.as_ref())
                    .to_owned()
            })
            .unwrap_or_default()
    }
    #[cfg(target_os = "macos")]
    {
        macos_impl::pid_path(pid)
    }
    #[cfg(windows)]
    {
        windows_impl::image_path(pid as u32)
    }
}

/// Capture a verified live `(pid, start_token)` identity, rejecting dead, zombie,
/// or unidentifiable processes.
pub fn process_identity(pid: i32) -> Option<ProcessIdentity> {
    if pid <= 0 || !process_alive(pid) || process_is_zombie(pid) {
        return None;
    }
    let start_token = process_start_token(pid)
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty() && s != "0")?;
    if !process_alive(pid) || process_is_zombie(pid) {
        return None;
    }
    Some(ProcessIdentity { pid, start_token })
}

/// True iff `identity` still refers to the exact same live, non-zombie process.
pub fn process_identity_alive(identity: &ProcessIdentity) -> bool {
    if identity.pid <= 0 || identity.start_token.is_empty() {
        return false;
    }
    if !process_alive(identity.pid) || process_is_zombie(identity.pid) {
        return false;
    }
    process_start_token(identity.pid)
        .map(|actual| actual.trim() == identity.start_token)
        .unwrap_or(false)
}

#[cfg(unix)]
fn own_process_group() -> i32 {
    // SAFETY: `getpgrp` takes no arguments and cannot fail.
    unsafe { libc::getpgrp() }
}

/// Return the process group to signal for `pid`, or None when unsafe.
///
/// OpenBox's own process group is never returned. A game started without
/// `setsid` shares the launcher's group, and `killpg(getpgrp())` on that group
/// sends SIGTERM/SIGKILL/SIGSTOP to OpenBox itself: a self-kill or a permanent
/// freeze. Returning None makes `terminate_process_tree` and friends fall back
/// to `kill(pid, ...)`, which still terminates the game.
#[cfg(unix)]
fn group_target(pid: i32, pgid: Option<i32>) -> Option<i32> {
    if pid <= 1 {
        return None;
    }
    let candidate = match pgid {
        Some(explicit) if explicit > 1 => Some(explicit),
        _ => {
            let derived = process_group_id(pid);
            (derived > 1).then_some(derived)
        }
    };
    match candidate {
        Some(target) if target == own_process_group() => None,
        Some(target) => Some(target),
        None => None,
    }
}

/// Collect `pid` and its recursive descendants (excluding self and init), used when
/// `group_target` declines to signal a shared process group (RC-10).
#[cfg(unix)]
fn collect_tree_pids(root_pid: i32) -> Vec<i32> {
    let self_pid = std::process::id() as i32;
    let mut visited = std::collections::HashSet::new();
    let mut stack = vec![root_pid];
    let mut order = Vec::new();
    while let Some(pid) = stack.pop() {
        if pid <= 1 || pid == self_pid || !visited.insert(pid) {
            continue;
        }
        order.push(pid);
        for child in child_pids(pid) {
            if !visited.contains(&child) {
                stack.push(child);
            }
        }
    }
    order
}

#[cfg(unix)]
fn signal_tree_fallback(pid: i32, sig: libc::c_int) -> bool {
    let pids = collect_tree_pids(pid);
    let mut any = false;
    for target in pids.into_iter().rev() {
        // SAFETY: `collect_tree_pids` guarantees `target > 1 && target != self_pid`.
        if unsafe { libc::kill(target, sig) == 0 } {
            any = true;
        }
    }
    any
}

pub fn process_alive(pid: i32) -> bool {
    if pid <= 0 {
        return false;
    }
    #[cfg(unix)]
    {
        // SAFETY: `kill(pid, 0)` only checks existence and permissions.
        let rc = unsafe { libc::kill(pid, 0) };
        if rc == 0 {
            return true;
        }
        std::io::Error::last_os_error().raw_os_error() == Some(libc::EPERM)
    }
    #[cfg(windows)]
    {
        windows_impl::process_alive(pid as u32)
    }
}

pub fn terminate_process(pid: i32, force: bool) -> bool {
    if pid <= 1 {
        return false;
    }
    #[cfg(unix)]
    {
        let sig = if force { libc::SIGKILL } else { libc::SIGTERM };
        // SAFETY: pid > 1 verified above.
        unsafe { libc::kill(pid, sig) == 0 }
    }
    #[cfg(windows)]
    {
        windows_impl::terminate_process(pid as u32, force)
    }
}

pub fn terminate_process_tree(pid: i32, force: bool, pgid: Option<i32>) -> bool {
    if pid <= 1 {
        return false;
    }
    #[cfg(unix)]
    {
        let sig = if force { libc::SIGKILL } else { libc::SIGTERM };
        if let Some(target) = group_target(pid, pgid) {
            // SAFETY: target > 1 verified by `group_target`.
            if unsafe { libc::killpg(target, sig) == 0 } {
                return true;
            }
        }
        // SAFETY: pid > 1 verified above.
        if pid == std::process::id() as i32 {
            return false;
        }
        signal_tree_fallback(pid, sig)
    }
    #[cfg(windows)]
    {
        let _ = pgid;
        windows_impl::terminate_tree(pid as u32, force)
    }
}

pub fn suspend_process_tree(pid: i32, pgid: Option<i32>) -> bool {
    if pid <= 1 {
        return false;
    }
    #[cfg(unix)]
    {
        if let Some(target) = group_target(pid, pgid)
            && unsafe { libc::killpg(target, libc::SIGSTOP) == 0 }
        {
            return true;
        }
        if pid == std::process::id() as i32 {
            return false;
        }
        signal_tree_fallback(pid, libc::SIGSTOP)
    }
    #[cfg(windows)]
    {
        let _ = pgid;
        windows_impl::suspend_resume_tree(pid as u32, true)
    }
}

pub fn resume_process_tree(pid: i32, pgid: Option<i32>) -> bool {
    if pid <= 1 {
        return false;
    }
    #[cfg(unix)]
    {
        if let Some(target) = group_target(pid, pgid)
            && unsafe { libc::killpg(target, libc::SIGCONT) == 0 }
        {
            return true;
        }
        if pid == std::process::id() as i32 {
            return false;
        }
        signal_tree_fallback(pid, libc::SIGCONT)
    }
    #[cfg(windows)]
    {
        let _ = pgid;
        windows_impl::suspend_resume_tree(pid as u32, false)
    }
}

pub fn process_group_id(pid: i32) -> i32 {
    if pid <= 0 {
        return 0;
    }
    #[cfg(unix)]
    {
        // SAFETY: `getpgid` is read-only.
        let res = unsafe { libc::getpgid(pid) };
        if res < 0 { pid } else { res }
    }
    #[cfg(windows)]
    {
        pid
    }
}

pub fn process_start_token(pid: i32) -> Option<String> {
    if pid <= 0 {
        return None;
    }
    #[cfg(target_os = "linux")]
    {
        let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
        let after_comm = stat.rsplit_once(')')?.1;
        after_comm.split_whitespace().nth(19).map(ToOwned::to_owned)
    }
    #[cfg(target_os = "macos")]
    {
        macos_impl::start_token(pid)
    }
    #[cfg(windows)]
    {
        windows_impl::start_token(pid as u32)
    }
}

pub fn process_command_argv(pid: i32) -> Vec<String> {
    if pid <= 0 {
        return Vec::new();
    }
    #[cfg(target_os = "linux")]
    {
        let Ok(bytes) = std::fs::read(format!("/proc/{pid}/cmdline")) else {
            return Vec::new();
        };
        if bytes.is_empty() {
            return Vec::new();
        }
        let mut slice = bytes.as_slice();
        if slice.ends_with(&[0]) {
            slice = &slice[..slice.len() - 1];
        }
        if slice.is_empty() {
            return Vec::new();
        }
        slice
            .split(|&b| b == 0)
            .map(|part| String::from_utf8_lossy(part).into_owned())
            .collect()
    }
    #[cfg(not(target_os = "linux"))]
    {
        Vec::new()
    }
}

pub fn process_command_line(pid: i32) -> String {
    if pid <= 0 {
        return String::new();
    }
    #[cfg(target_os = "linux")]
    {
        std::fs::read(format!("/proc/{pid}/cmdline"))
            .ok()
            .map(|bytes| {
                let text = String::from_utf8_lossy(&bytes).replace('\0', " ");
                text.chars().take(100).collect()
            })
            .unwrap_or_default()
    }
    #[cfg(target_os = "macos")]
    {
        macos_impl::pid_path(pid)
    }
    #[cfg(windows)]
    {
        windows_impl::image_path(pid as u32)
            .chars()
            .take(100)
            .collect()
    }
}

pub fn process_name(pid: i32) -> String {
    if pid <= 0 {
        return String::new();
    }
    #[cfg(target_os = "linux")]
    {
        std::fs::read_to_string(format!("/proc/{pid}/comm"))
            .ok()
            .map(|s| s.trim().to_owned())
            .unwrap_or_default()
    }
    #[cfg(target_os = "macos")]
    {
        let p = macos_impl::pid_path(pid);
        Path::new(&p)
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_default()
    }
    #[cfg(windows)]
    {
        let p = windows_impl::image_path(pid as u32);
        Path::new(&p)
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_default()
    }
}

pub fn process_cwd(pid: i32) -> String {
    if pid <= 0 {
        return String::new();
    }
    #[cfg(target_os = "linux")]
    {
        std::fs::read_link(format!("/proc/{pid}/cwd"))
            .ok()
            .map(|p| p.to_string_lossy().into_owned())
            .unwrap_or_default()
    }
    #[cfg(target_os = "macos")]
    {
        macos_impl::process_cwd(pid)
    }
    #[cfg(windows)]
    {
        String::new()
    }
}

pub fn child_pids(pid: i32) -> Vec<i32> {
    if pid <= 0 {
        return Vec::new();
    }
    #[cfg(target_os = "linux")]
    {
        let Ok(entries) = std::fs::read_dir("/proc") else {
            return Vec::new();
        };
        let mut out = Vec::new();
        for entry in entries.flatten() {
            let name = entry.file_name();
            let Some(name_str) = name.to_str() else {
                continue;
            };
            let Ok(cand) = name_str.parse::<i32>() else {
                continue;
            };
            let Ok(stat) = std::fs::read_to_string(format!("/proc/{cand}/stat")) else {
                continue;
            };
            if let Some((_, after)) = stat.rsplit_once(')')
                && let Some(ppid_str) = after.split_whitespace().nth(1)
                && ppid_str.parse::<i32>().ok() == Some(pid)
            {
                out.push(cand);
            }
        }
        out
    }
    #[cfg(target_os = "macos")]
    {
        macos_impl::pid_list()
            .into_iter()
            .filter(|&c| c != pid && macos_impl::parent_pid(c) == pid)
            .collect()
    }
    #[cfg(windows)]
    {
        windows_impl::process_table()
            .into_iter()
            .filter(|e| e.parent == pid as u32)
            .map(|e| e.pid as i32)
            .collect()
    }
}

pub fn find_pids_by_name(pattern: &str) -> Vec<i32> {
    let needle = pattern.to_lowercase();
    if needle.is_empty() {
        return Vec::new();
    }
    #[cfg(target_os = "linux")]
    {
        let Ok(entries) = std::fs::read_dir("/proc") else {
            return Vec::new();
        };
        let mut out = Vec::new();
        for entry in entries.flatten() {
            if let Some(Ok(pid)) = entry.file_name().to_str().map(str::parse::<i32>) {
                if process_is_zombie(pid) {
                    continue;
                }
                let comm_match = process_name(pid).to_lowercase().contains(&needle);
                let exe_match = if comm_match {
                    true
                } else {
                    let exe = process_exe(pid);
                    Path::new(&exe)
                        .file_name()
                        .and_then(|n| n.to_str())
                        .is_some_and(|n| n.to_lowercase().contains(&needle))
                };
                if exe_match {
                    out.push(pid);
                }
            }
        }
        out
    }
    #[cfg(target_os = "macos")]
    {
        macos_impl::pid_list()
            .into_iter()
            .filter(|&c| process_name(c).to_lowercase().contains(&needle))
            .collect()
    }
    #[cfg(windows)]
    {
        windows_impl::process_table()
            .into_iter()
            .filter(|e| e.name.to_lowercase().contains(&needle))
            .map(|e| e.pid as i32)
            .collect()
    }
}

pub fn find_pids_in_folder(folder: &Path) -> Vec<i32> {
    let resolved = crate::paths::resolve_non_strict(&crate::paths::expand_user(folder));
    #[cfg(target_os = "linux")]
    {
        let Ok(entries) = std::fs::read_dir("/proc") else {
            return Vec::new();
        };
        let folder_str = resolved.to_string_lossy();
        let trimmed = folder_str.trim_end_matches('/');
        if trimmed.is_empty() {
            return Vec::new();
        }
        let prefix = format!("{trimmed}/");
        let mut out = Vec::new();
        for entry in entries.flatten() {
            if let Some(Ok(pid)) = entry.file_name().to_str().map(str::parse::<i32>) {
                if process_is_zombie(pid) {
                    continue;
                }
                let cwd = process_cwd(pid);
                let cwd_match = if cwd.is_empty() {
                    false
                } else {
                    let cwd_res = crate::paths::resolve_non_strict(Path::new(&cwd));
                    let cwd_s = cwd_res.to_string_lossy();
                    cwd_s.as_ref() == trimmed || cwd_s.starts_with(&prefix)
                };
                if cwd_match {
                    out.push(pid);
                    continue;
                }
                let exe = process_exe(pid);
                if !exe.is_empty() {
                    let exe_res = crate::paths::resolve_non_strict(Path::new(&exe));
                    let exe_s = exe_res.to_string_lossy();
                    if exe_s.as_ref() == trimmed || exe_s.starts_with(&prefix) {
                        out.push(pid);
                    }
                }
            }
        }
        out
    }
    #[cfg(target_os = "macos")]
    {
        let folder_fold = crate::paths::path_identity_fold(&resolved.to_string_lossy());
        let prefix = format!("{}/", folder_fold.trim_end_matches('/'));
        macos_impl::pid_list()
            .into_iter()
            .filter(|&c| {
                let cwd = macos_impl::process_cwd(c);
                if !cwd.is_empty() {
                    let f = crate::paths::path_identity_fold(&cwd);
                    if f == folder_fold || f.starts_with(&prefix) {
                        return true;
                    }
                }
                let img = macos_impl::pid_path(c);
                if !img.is_empty() {
                    let f = crate::paths::path_identity_fold(
                        &crate::paths::resolve_non_strict(Path::new(&img)).to_string_lossy(),
                    );
                    if f.starts_with(&prefix) {
                        return true;
                    }
                }
                false
            })
            .collect()
    }
    #[cfg(windows)]
    {
        // Windows paths are case-insensitive (and `/` and `\` are equivalent), so
        // compare folded identities like the macOS branch above; a raw
        // `Path::starts_with` missed processes whose drive/directory casing
        // differed from `folder`.
        let folder = resolved.to_string_lossy();
        windows_impl::process_table()
            .into_iter()
            .filter(|e| {
                !e.image.is_empty()
                    && folded_in_folder(
                        &crate::paths::resolve_non_strict(Path::new(&e.image)).to_string_lossy(),
                        &folder,
                        '\\',
                    )
            })
            .map(|e| e.pid as i32)
            .collect()
    }
}

/// True when `candidate` is `folder` itself or lies inside it.
///
/// Both sides are compared by folded identity so a case (or `/` vs `\`)
/// difference between a recorded install folder and the running executable
/// cannot hide a match, while the trailing separator keeps `C:\Games\Quake`
/// from matching `C:\Games\Quake2`.
#[cfg(any(windows, test))]
fn folded_in_folder(candidate: &str, folder: &str, separator: char) -> bool {
    let fold = |text: &str| {
        // `/` and `\` name the same separator on Windows, so unify them first.
        let unified = if separator == '\\' {
            text.replace('/', "\\")
        } else {
            text.to_owned()
        };
        crate::paths::path_identity_fold(&unified)
    };
    let folder_fold = fold(folder);
    let folded = fold(candidate);
    if folded == folder_fold {
        return true;
    }
    let trimmed = folder_fold.trim_end_matches(separator);
    if trimmed.is_empty() || trimmed.ends_with(':') {
        // A drive root such as `C:` already owns the separator.
        return folded.starts_with(&folder_fold);
    }
    folded.starts_with(&format!("{trimmed}{separator}"))
}

/// Find live verified process identities matching `pattern`, excluding the current process.
pub fn find_identities_by_name(pattern: &str) -> Vec<ProcessIdentity> {
    let self_pid = std::process::id() as i32;
    find_pids_by_name(pattern)
        .into_iter()
        .filter(|&pid| pid != self_pid)
        .filter_map(process_identity)
        .collect()
}

/// Find live verified process identities executing from or working inside `folder`,
/// excluding the current process.
pub fn find_identities_in_folder(folder: &Path) -> Vec<ProcessIdentity> {
    let self_pid = std::process::id() as i32;
    find_pids_in_folder(folder)
        .into_iter()
        .filter(|&pid| pid != self_pid)
        .filter_map(process_identity)
        .collect()
}

/// Name markers that make an environment variable a credential (RH-07).
/// Mirrors `parity_gamescope._SECRET_ENV_MARKERS` so the Rust and Python launch
/// paths hand launched children the same scrubbed environment.
pub const SECRET_ENV_MARKERS: &[&str] = &[
    "TOKEN",
    "PASSWORD",
    "SECRET",
    "API_KEY",
    "WEBHOOK",
    "OPENBOX_",
    "RETROACHIEVEMENTS_",
    "EMUMOVIES_",
    "GITHUB_",
    "STRIPE_",
    "IGDB_",
    "GAMEYFIN_",
    "SCREENSCRAPER_",
    "STEAMGRIDDB_",
];

/// True when `name` names a credential or an OpenBox-internal variable that a
/// launched game, emulator, or third-party mod must never inherit.
///
/// Names are compared case-insensitively and lossily, so a non-UTF-8 environment
/// never fails a launch. macOS also drops `DYLD_*` so an injected dynamic library
/// cannot follow the launcher into the child.
pub fn is_secret_env_name(name: impl AsRef<OsStr>) -> bool {
    let name = name.as_ref().to_string_lossy();
    if crate::features::IS_MACOS && name.starts_with("DYLD_") {
        return true;
    }
    let upper = name.to_ascii_uppercase();
    SECRET_ENV_MARKERS
        .iter()
        .any(|marker| upper.contains(marker))
}

/// Return `vars` without credential entries, ready for `Command::env_clear().envs()`.
///
/// Everything else (PATH, HOME, DISPLAY, WAYLAND_DISPLAY, XDG_*, locale, and any
/// game-specific variable) is preserved.
pub fn scrub_child_env<I, K, V>(vars: I) -> Vec<(K, V)>
where
    I: IntoIterator<Item = (K, V)>,
    K: AsRef<OsStr>,
{
    vars.into_iter()
        .filter(|(name, _)| !is_secret_env_name(name))
        .collect()
}

/// The launcher environment with every credential removed.
///
/// Uses `vars_os` so a non-UTF-8 entry cannot panic the launch path.
pub fn scrubbed_child_env() -> Vec<(OsString, OsString)> {
    scrub_child_env(std::env::vars_os())
}

/// Replace `cmd`'s environment with [`scrubbed_child_env`], blocking inheritance of
/// `OPENBOX_TOKEN` and provider secrets while keeping the variables a launch needs.
pub fn apply_scrubbed_env(cmd: &mut std::process::Command) {
    cmd.env_clear().envs(scrubbed_child_env());
}

#[cfg(target_os = "macos")]
mod macos_impl {
    use std::ffi::c_void;

    const PROC_PIDTBSDINFO: libc::c_int = 3;
    const PROC_PIDVNODEPATHINFO: libc::c_int = 9;
    const PROC_PIDPATHINFO_MAXSIZE: usize = 4096;

    const _: () = assert!(std::mem::size_of::<libc::proc_bsdinfo>() == 136);
    const _: () = assert!(std::mem::size_of::<libc::proc_vnodepathinfo>() == 2352);

    #[link(name = "proc")]
    unsafe extern "C" {
        fn proc_listallpids(buffer: *mut c_void, buffersize: libc::c_int) -> libc::c_int;
        fn proc_pidpath(pid: libc::c_int, buffer: *mut c_void, buffersize: u32) -> libc::c_int;
        fn proc_pidinfo(
            pid: libc::c_int,
            flavor: libc::c_int,
            arg: u64,
            buffer: *mut c_void,
            buffersize: libc::c_int,
        ) -> libc::c_int;
    }

    fn bsd_info(pid: i32) -> Option<libc::proc_bsdinfo> {
        let mut info: libc::proc_bsdinfo = unsafe { std::mem::zeroed() };
        let size = std::mem::size_of::<libc::proc_bsdinfo>() as libc::c_int;
        let written =
            unsafe { proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, (&raw mut info).cast(), size) };
        if written == size { Some(info) } else { None }
    }

    pub fn parent_pid(pid: i32) -> i32 {
        bsd_info(pid).map(|b| b.pbi_ppid as i32).unwrap_or(0)
    }

    /// `SZOMB` (state 5 in `<sys/proc.h>`): exited, not yet reaped.
    pub fn is_zombie(pid: i32) -> bool {
        if bsd_info(pid).is_some_and(|b| b.pbi_status == 5) {
            return true;
        }
        // proc_pidinfo does not reliably report a zombie child on macOS
        // (the task port is gone), so ask sysctl for the kinfo_proc, the
        // same record `ps` reads. Layout (64-bit <sys/sysctl.h>):
        // extern_proc starts with three pointers and p_flag, so p_stat is
        // at byte 28 and p_pid at byte 32; verify the pid matches before
        // trusting the state byte. No waitid: probing child state must
        // not disturb a stopped (paused) game process.
        let mut mib = [libc::CTL_KERN, libc::KERN_PROC, libc::KERN_PROC_PID, pid];
        let mut buf = [0u8; 1024];
        let mut size = buf.len();
        let rc = unsafe {
            libc::sysctl(
                mib.as_mut_ptr(),
                mib.len() as libc::c_uint,
                buf.as_mut_ptr().cast(),
                &mut size,
                std::ptr::null_mut(),
                0,
            )
        };
        if rc != 0 || size < 36 {
            return false;
        }
        let record_pid = i32::from_ne_bytes(buf[32..36].try_into().unwrap());
        record_pid == pid && buf[28] == 5
    }

    #[cfg(test)]
    pub fn zombie_debug(pid: i32) -> String {
        let bsd = bsd_info(pid).map(|b| (b.pbi_status, b.pbi_xstatus, b.pbi_pid));
        let mut mib = [libc::CTL_KERN, libc::KERN_PROC, libc::KERN_PROC_PID, pid];
        let mut buf = [0u8; 1024];
        let mut size = buf.len();
        let rc = unsafe {
            libc::sysctl(
                mib.as_mut_ptr(),
                mib.len() as libc::c_uint,
                buf.as_mut_ptr().cast(),
                &mut size,
                std::ptr::null_mut(),
                0,
            )
        };
        let err = std::io::Error::last_os_error();
        format!(
            "bsd={bsd:?} sysctl rc={rc} size={size} err={err} head={:02x?}",
            &buf[..48.min(size)]
        )
    }

    pub fn start_token(pid: i32) -> Option<String> {
        let b = bsd_info(pid)?;
        Some(format!("{}.{:06}", b.pbi_start_tvsec, b.pbi_start_tvusec))
    }

    pub fn pid_path(pid: i32) -> String {
        let mut buf = vec![0u8; PROC_PIDPATHINFO_MAXSIZE];
        let written = unsafe {
            proc_pidpath(
                pid,
                buf.as_mut_ptr().cast(),
                PROC_PIDPATHINFO_MAXSIZE as u32,
            )
        };
        if written <= 0 {
            return String::new();
        }
        let end = buf.iter().position(|&b| b == 0).unwrap_or(written as usize);
        String::from_utf8_lossy(&buf[..end]).into_owned()
    }

    pub fn pid_list() -> Vec<i32> {
        let mut cap: usize = 65536;
        for _ in 0..4 {
            let mut buf = vec![0i32; cap];
            let bytes = (cap * std::mem::size_of::<i32>()) as libc::c_int;
            let count = unsafe { proc_listallpids(buf.as_mut_ptr().cast(), bytes) };
            if count <= 0 {
                return Vec::new();
            }
            if (count as usize) < cap {
                buf.truncate(count as usize);
                return buf;
            }
            cap *= 4;
        }
        Vec::new()
    }

    pub fn process_cwd(pid: i32) -> String {
        let mut info: libc::proc_vnodepathinfo = unsafe { std::mem::zeroed() };
        let size = std::mem::size_of::<libc::proc_vnodepathinfo>() as libc::c_int;
        let written =
            unsafe { proc_pidinfo(pid, PROC_PIDVNODEPATHINFO, 0, (&raw mut info).cast(), size) };
        if written != size {
            return String::new();
        }
        let bytes: Vec<u8> = info
            .pvi_cdir
            .vip_path
            .iter()
            .flat_map(|row| row.iter().map(|&c| c as u8))
            .take_while(|&b| b != 0)
            .collect();
        let text = String::from_utf8_lossy(&bytes).into_owned();
        if text.starts_with('/') && text.chars().all(|c| !c.is_control()) {
            text
        } else {
            String::new()
        }
    }
}

#[cfg(windows)]
mod windows_impl {
    use std::collections::HashSet;
    use std::os::windows::process::CommandExt;
    use std::process::Command;
    use windows_sys::Win32::Foundation::{
        CloseHandle, ERROR_ACCESS_DENIED, FILETIME, GetLastError, INVALID_HANDLE_VALUE,
        WAIT_TIMEOUT,
    };
    use windows_sys::Win32::Storage::FileSystem::SYNCHRONIZE;
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, PROCESSENTRY32W, Process32FirstW, Process32NextW,
        TH32CS_SNAPPROCESS, TH32CS_SNAPTHREAD, THREADENTRY32, Thread32First, Thread32Next,
    };
    use windows_sys::Win32::System::Threading::{
        GetProcessTimes, OpenProcess, OpenThread, PROCESS_QUERY_LIMITED_INFORMATION,
        PROCESS_TERMINATE, QueryFullProcessImageNameW, ResumeThread, SuspendThread,
        THREAD_SUSPEND_RESUME, TerminateProcess, WaitForSingleObject,
    };

    const CREATE_NO_WINDOW: u32 = 0x0800_0000;

    pub struct ProcRow {
        pub pid: u32,
        pub parent: u32,
        pub name: String,
        pub image: String,
    }

    pub fn process_alive(pid: u32) -> bool {
        let handle =
            unsafe { OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
        if handle.is_null() {
            return unsafe { GetLastError() == ERROR_ACCESS_DENIED };
        }
        let alive = unsafe { WaitForSingleObject(handle, 0) == WAIT_TIMEOUT };
        unsafe { CloseHandle(handle) };
        alive
    }

    pub fn terminate_process(pid: u32, force: bool) -> bool {
        // A graceful request must never escalate to `TerminateProcess`: a
        // console game or emulator that ignores `WM_CLOSE` (taskkill without
        // /F fails) would be hard-killed before it could flush saves (RC-20).
        // Single-process termination also keeps `/T` off, so children survive.
        if !force {
            return graceful_close(pid, false);
        }
        let handle = unsafe { OpenProcess(PROCESS_TERMINATE, 0, pid) };
        if handle.is_null() {
            return false;
        }
        let ok = unsafe { TerminateProcess(handle, 1) != 0 };
        unsafe { CloseHandle(handle) };
        ok
    }

    fn graceful_close(pid: u32, tree: bool) -> bool {
        let mut cmd = Command::new("taskkill");
        cmd.args(["/PID", &pid.to_string()]);
        if tree {
            cmd.arg("/T");
        }
        let status = cmd.creation_flags(CREATE_NO_WINDOW).status();
        matches!(status, Ok(s) if s.success())
    }

    pub fn terminate_tree(pid: u32, force: bool) -> bool {
        if !force {
            return graceful_close(pid, true);
        }
        let status = Command::new("taskkill")
            .args(["/PID", &pid.to_string(), "/T", "/F"])
            .creation_flags(CREATE_NO_WINDOW)
            .status();
        if matches!(status, Ok(s) if s.success()) {
            return true;
        }
        terminate_process(pid, true)
    }

    pub fn suspend_resume_tree(pid: u32, suspend: bool) -> bool {
        if pid == 0 {
            return false;
        }
        let rows = process_table();
        let mut target_pids = HashSet::new();
        target_pids.insert(pid);
        loop {
            let before = target_pids.len();
            for row in &rows {
                if target_pids.contains(&row.parent) {
                    target_pids.insert(row.pid);
                }
            }
            if target_pids.len() == before {
                break;
            }
        }
        let snap = unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0) };
        if snap == INVALID_HANDLE_VALUE || snap.is_null() {
            return false;
        }
        let mut entry: THREADENTRY32 = unsafe { std::mem::zeroed() };
        entry.dwSize = std::mem::size_of::<THREADENTRY32>() as u32;
        let mut touched = 0usize;
        if unsafe { Thread32First(snap, &mut entry) != 0 } {
            loop {
                if target_pids.contains(&entry.th32OwnerProcessID) {
                    let th = unsafe { OpenThread(THREAD_SUSPEND_RESUME, 0, entry.th32ThreadID) };
                    if !th.is_null() {
                        let prev = unsafe {
                            if suspend {
                                SuspendThread(th)
                            } else {
                                ResumeThread(th)
                            }
                        };
                        if prev != u32::MAX {
                            touched += 1;
                        }
                        unsafe { CloseHandle(th) };
                    }
                }
                if unsafe { Thread32Next(snap, &mut entry) == 0 } {
                    break;
                }
            }
        }
        unsafe { CloseHandle(snap) };
        touched > 0
    }

    pub fn start_token(pid: u32) -> Option<String> {
        let handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
        if handle.is_null() {
            return None;
        }
        let mut creation: FILETIME = unsafe { std::mem::zeroed() };
        let mut exit: FILETIME = unsafe { std::mem::zeroed() };
        let mut kernel: FILETIME = unsafe { std::mem::zeroed() };
        let mut user: FILETIME = unsafe { std::mem::zeroed() };
        let ok = unsafe {
            GetProcessTimes(handle, &mut creation, &mut exit, &mut kernel, &mut user) != 0
        };
        unsafe { CloseHandle(handle) };
        if ok {
            Some(format!(
                "{:08x}{:08x}",
                creation.dwHighDateTime, creation.dwLowDateTime
            ))
        } else {
            None
        }
    }

    pub fn image_path(pid: u32) -> String {
        let handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
        if handle.is_null() {
            return String::new();
        }
        let mut buf = vec![0u16; 32768];
        let mut len = buf.len() as u32;
        let ok = unsafe { QueryFullProcessImageNameW(handle, 0, buf.as_mut_ptr(), &mut len) != 0 };
        unsafe { CloseHandle(handle) };
        if ok {
            String::from_utf16_lossy(&buf[..len as usize])
        } else {
            String::new()
        }
    }

    pub fn process_table() -> Vec<ProcRow> {
        let snap = unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) };
        if snap == INVALID_HANDLE_VALUE || snap.is_null() {
            return Vec::new();
        }
        let mut out = Vec::new();
        let mut entry: PROCESSENTRY32W = unsafe { std::mem::zeroed() };
        entry.dwSize = std::mem::size_of::<PROCESSENTRY32W>() as u32;
        if unsafe { Process32FirstW(snap, &mut entry) != 0 } {
            loop {
                let end = entry
                    .szExeFile
                    .iter()
                    .position(|&c| c == 0)
                    .unwrap_or(entry.szExeFile.len());
                let name = String::from_utf16_lossy(&entry.szExeFile[..end]);
                let pid = entry.th32ProcessID;
                out.push(ProcRow {
                    pid,
                    parent: entry.th32ParentProcessID,
                    name,
                    image: if pid > 0 {
                        image_path(pid)
                    } else {
                        String::new()
                    },
                });
                if unsafe { Process32NextW(snap, &mut entry) == 0 } {
                    break;
                }
            }
        }
        unsafe { CloseHandle(snap) };
        out
    }
}

#[cfg(all(test, unix, not(target_os = "macos")))]
fn zombie_debug(_pid: i32) -> String {
    String::new()
}
#[cfg(all(test, target_os = "macos"))]
use macos_impl::zombie_debug;

#[cfg(all(test, unix))]
mod tests {
    use super::*;

    #[test]
    fn group_target_refuses_openbox_own_process_group() {
        let own = own_process_group();
        assert_eq!(
            own_process_group(),
            process_group_id(std::process::id() as i32)
        );
        // Our own pid, an explicit own group, and the derived group all point
        // at OpenBox's group: signal only the pid instead of the launcher group.
        assert_eq!(group_target(std::process::id() as i32, None), None);
        assert_eq!(group_target(std::process::id() as i32, Some(own)), None);
        assert_eq!(group_target(std::process::id() as i32, Some(1)), None);
        assert_eq!(group_target(1, Some(own)), None);
        // A foreign group still wins, and a dead pid falls back to its own id.
        assert_eq!(group_target(4242, Some(4242)), Some(4242));
        assert_eq!(group_target(4242, None), Some(4242));
    }

    // RC-32: `process_is_zombie` was hardcoded to `false` off Linux, so on
    // macOS an unreaped game child looked alive forever (a zombie still answers
    // `kill(pid, 0)` and still reports its start time).
    #[test]
    fn an_unreaped_child_is_reported_as_a_zombie() {
        let mut child = std::process::Command::new("/bin/sh")
            .arg("-c")
            .arg("exit 0")
            .spawn()
            .expect("spawn");
        let pid = child.id() as i32;
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        while !process_is_zombie(pid) {
            assert!(
                std::time::Instant::now() < deadline,
                "an exited, unreaped child was never reported as a zombie: {}",
                zombie_debug(pid)
            );
            std::thread::sleep(std::time::Duration::from_millis(5));
        }
        child.wait().expect("reap");
        assert!(
            !process_is_zombie(pid),
            "a reaped pid must not report as a zombie"
        );
    }

    // RC-39: the Windows branch compared raw `Path::starts_with`, so a running
    // game whose drive/directory casing differed from the recorded folder was
    // missed. Comparisons now fold identities first.
    #[test]
    fn folded_in_folder_matches_case_and_separator_insensitively() {
        let folder = "c:\\games\\quake";
        assert!(folded_in_folder(
            "c:\\games\\quake\\quake.exe",
            folder,
            '\\'
        ));
        assert!(folded_in_folder("c:/games/quake/quake.exe", folder, '\\'));
        assert!(folded_in_folder("c:\\games\\quake", folder, '\\'));
        // A sibling folder sharing the name prefix must not match.
        assert!(!folded_in_folder(
            "c:\\games\\quake2\\quake2.exe",
            folder,
            '\\'
        ));
        // Drive roots own their separator.
        assert!(folded_in_folder("c:\\games\\quake.exe", "c:", '\\'));
        assert!(!folded_in_folder("d:\\games\\quake.exe", "c:", '\\'));
    }

    #[test]
    fn terminate_process_tree_refuses_to_signal_the_launcher_group() {
        // A pid in our own group (the test process itself) must not resolve to
        // killpg(getpgrp()): suspend_process_tree(os.getpid()) would freeze the
        // whole run, terminate_process_tree would kill it.
        let own = own_process_group();
        assert_eq!(group_target(std::process::id() as i32, Some(own)), None);
    }
}
