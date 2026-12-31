//! Controlled deterministic test executable for Work Package A (A1–A4) lifecycle tests.
//!
//! Pure `std` binary supporting file-based synchronization barriers (no assumed sleeps):
//! - `--record-argv <path>`: atomically writes argv as a JSON array.
//! - `--ready-file <path>`: atomically writes `{"pid": <u32>}` once started.
//! - `--wait-file <path>`: blocks until `<path>` exists (up to 30s safety cap).
//! - `--save-file <path>` / `--save-content <text>`: writes a known save after wait releases.
//! - `--arm-state <path>` / `--state-content <text>`: writes a state ONLY when armed.
//! - `--done-file <path>`: atomically writes `"done"` right before exit.
//! - `--exit-code <i32>`: process exit status (default 0).
//! - `--wrapper-spawn <exe>` / `--wrapper-cwd <dir>` / `--wrapper-wait-before-spawn <path>`
//!   followed by `-- <child_args...>`: spawns a detached child and exits immediately.

use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

fn write_atomic(path: &Path, bytes: &[u8]) {
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    // Append the suffix to the whole file name. `with_extension` *replaces* the current
    // extension, so siblings differing only by extension (`state.json` and
    // `state.state`) collided on the same temporary file (RH-185).
    let mut tmp_name = path
        .file_name()
        .map(|n| n.to_os_string())
        .unwrap_or_else(|| std::ffi::OsString::from("controlled-game"));
    tmp_name.push(format!(".tmp.{}", std::process::id()));
    let tmp = path.with_file_name(tmp_name);
    let _ = fs::write(&tmp, bytes);
    if fs::rename(&tmp, path).is_err() {
        let _ = fs::write(path, bytes);
        let _ = fs::remove_file(&tmp);
    }
}

fn wait_for_file(path: &Path, max_wait: Duration) -> bool {
    let deadline = Instant::now() + max_wait;
    while Instant::now() < deadline {
        if path.exists() {
            return true;
        }
        thread::sleep(Duration::from_millis(10));
    }
    path.exists()
}

fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

fn main() {
    let all_args: Vec<String> = std::env::args().collect();

    // Split at `--` if present so wrapper child args stay verbatim.
    let (own_args, child_args) = match all_args.iter().position(|a| a == "--") {
        Some(idx) => (&all_args[1..idx], &all_args[idx + 1..]),
        None => (&all_args[1..], &[][..]),
    };

    let mut record_argv: Option<PathBuf> = None;
    let mut ready_file: Option<PathBuf> = None;
    let mut wait_file: Option<PathBuf> = None;
    let mut save_file: Option<PathBuf> = None;
    let mut save_content = String::from("save-v1");
    let mut arm_state: Option<PathBuf> = None;
    let mut state_content = String::from("state-v1");
    let mut done_file: Option<PathBuf> = None;
    let mut exit_code: i32 = 0;
    let mut wrapper_spawn: Option<PathBuf> = None;
    let mut wrapper_cwd: Option<PathBuf> = None;
    let mut wrapper_wait_before_spawn: Option<PathBuf> = None;
    let mut wrapper_child_pid_file: Option<PathBuf> = None;

    let mut i = 0;
    while i < own_args.len() {
        let key = own_args[i].as_str();
        let next = own_args.get(i + 1).map(String::as_str);
        match (key, next) {
            ("--record-argv", Some(v)) => {
                record_argv = Some(PathBuf::from(v));
                i += 2;
            }
            ("--ready-file", Some(v)) => {
                ready_file = Some(PathBuf::from(v));
                i += 2;
            }
            ("--wait-file", Some(v)) => {
                wait_file = Some(PathBuf::from(v));
                i += 2;
            }
            ("--save-file", Some(v)) => {
                save_file = Some(PathBuf::from(v));
                i += 2;
            }
            ("--save-content", Some(v)) => {
                save_content = v.to_owned();
                i += 2;
            }
            ("--arm-state", Some(v)) => {
                arm_state = Some(PathBuf::from(v));
                i += 2;
            }
            ("--state-content", Some(v)) => {
                state_content = v.to_owned();
                i += 2;
            }
            ("--done-file", Some(v)) => {
                done_file = Some(PathBuf::from(v));
                i += 2;
            }
            ("--exit-code", Some(v)) => {
                exit_code = v.parse::<i32>().unwrap_or(0);
                i += 2;
            }
            ("--wrapper-spawn", Some(v)) => {
                wrapper_spawn = Some(PathBuf::from(v));
                i += 2;
            }
            ("--wrapper-cwd", Some(v)) => {
                wrapper_cwd = Some(PathBuf::from(v));
                i += 2;
            }
            ("--wrapper-wait-before-spawn", Some(v)) => {
                wrapper_wait_before_spawn = Some(PathBuf::from(v));
                i += 2;
            }
            ("--wrapper-child-pid-file", Some(v)) => {
                wrapper_child_pid_file = Some(PathBuf::from(v));
                i += 2;
            }
            _ => {
                // Ignore unknown/URI/positional args (e.g. `heroic://launch/...`)
                // while still recording them in `--record-argv`.
                i += 1;
            }
        }
    }

    if let Some(ref p) = record_argv {
        let json_items: Vec<String> = all_args.iter().map(|a| json_escape(a)).collect();
        let body = format!("[{}]", json_items.join(","));
        write_atomic(p, body.as_bytes());
    }

    if let Some(ref p) = ready_file {
        let body = format!(r#"{{"pid":{}}}"#, std::process::id());
        write_atomic(p, body.as_bytes());
    }

    if let Some(ref spawn_exe) = wrapper_spawn {
        if let Some(ref barrier) = wrapper_wait_before_spawn {
            let _ = wait_for_file(barrier, Duration::from_secs(30));
        }
        let mut cmd = Command::new(spawn_exe);
        cmd.args(child_args)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        if let Some(ref cwd) = wrapper_cwd {
            cmd.current_dir(cwd);
        }
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            // Put detached game in its own process group so it outlives the wrapper cleanly.
            cmd.process_group(0);
        }
        let mut spawned = None;
        for attempt in 0..20 {
            match cmd.spawn() {
                Ok(child) => {
                    spawned = Some(child);
                    break;
                }
                Err(err)
                    if err.kind() == std::io::ErrorKind::ExecutableFileBusy && attempt < 19 =>
                {
                    thread::sleep(Duration::from_millis(10));
                }
                Err(_) => break,
            }
        }
        if let Some(child) = spawned
            && let Some(ref pid_file) = wrapper_child_pid_file
        {
            let body = format!(r#"{{"pid":{}}}"#, child.id());
            write_atomic(pid_file, body.as_bytes());
        }
    }

    if let Some(ref barrier) = wait_file {
        let _ = wait_for_file(barrier, Duration::from_secs(30));
    }

    if let Some(ref p) = save_file {
        write_atomic(p, save_content.as_bytes());
    }

    if let Some(ref p) = arm_state {
        write_atomic(p, state_content.as_bytes());
    }

    if let Some(ref p) = done_file {
        write_atomic(p, b"done");
    }

    std::process::exit(exit_code);
}
