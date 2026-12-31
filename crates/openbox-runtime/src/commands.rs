//! Command validation and execution helpers. Mirrors `pkg/state/commands.py`.

use std::path::Path;
use std::process::Command;

use openbox_platform::{expand_user, spawn_detached_pid, split_command};
use serde_json::Value;

pub fn clean_commands(commands: &Value) -> Result<Vec<String>, String> {
    let Some(arr) = commands.as_array() else {
        return Err("Application commands must be a list of at most 25 entries.".to_owned());
    };
    if arr.len() > 25 {
        return Err("Application commands must be a list of at most 25 entries.".to_owned());
    }
    let mut clean = Vec::new();
    for item in arr {
        let cmd = match item {
            Value::String(s) => s.trim().to_owned(),
            other => other.to_string().trim().to_owned(),
        };
        if !cmd.is_empty() {
            let parts =
                split_command(&cmd).map_err(|e| format!("Invalid application command: {e}"))?;
            if parts.is_empty() {
                return Err("Application command is empty.".to_owned());
            }
            clean.push(cmd);
        }
    }
    Ok(clean)
}

pub fn run_configured_commands(state: &Value, key: &str) {
    let Some(commands) = state
        .get("settings")
        .and_then(|s| s.get(key))
        .and_then(Value::as_array)
    else {
        return;
    };
    for raw in commands {
        let Some(cmd) = raw.as_str() else {
            continue;
        };
        let Ok(mut args) = split_command(cmd) else {
            continue;
        };
        if args.is_empty() {
            continue;
        }
        let exe = expand_user(Path::new(&args[0]));
        args[0] = exe.to_string_lossy().into_owned();
        let mut proc = Command::new(&args[0]);
        proc.args(&args[1..]);
        // Reap the child: dropping a `Child` without waiting leaves every
        // configured command as a zombie in the process table for the lifetime
        // of the server. `spawn_detached_pid` also points the stdio at /dev/null.
        if let Err(err) = spawn_detached_pid(proc) {
            tracing::warn!("run_configured_commands({key}): {err}");
        }
    }
}

#[cfg(all(test, target_os = "linux"))]
mod tests {
    use super::*;
    use std::time::{Duration, Instant};

    use serde_json::json;

    /// `(pid, state)` for every direct child of this process.
    fn child_states() -> Vec<(i32, String)> {
        let me = std::process::id() as i32;
        let mut out = Vec::new();
        let Ok(entries) = std::fs::read_dir("/proc") else {
            return out;
        };
        for entry in entries.flatten() {
            let Ok(pid) = entry.file_name().to_string_lossy().parse::<i32>() else {
                continue;
            };
            let Ok(stat) = std::fs::read_to_string(format!("/proc/{pid}/stat")) else {
                continue;
            };
            // The command name may contain spaces; fields resume after the `)`.
            let Some((_, fields)) = stat.rsplit_once(')') else {
                continue;
            };
            let fields: Vec<&str> = fields.split_whitespace().collect();
            if fields.get(1).and_then(|v| v.parse::<i32>().ok()) == Some(me) {
                out.push((pid, fields.first().copied().unwrap_or("").to_owned()));
            }
        }
        out
    }

    // RC-27: `run_configured_commands` spawned a `Child` and dropped it, so on
    // Unix every configured command stayed a zombie until the server exited.
    #[test]
    fn a_configured_command_is_reaped_instead_of_left_as_a_zombie() {
        let state = json!({"settings": {"startup_commands": ["/bin/sh -c exit"]}});
        run_configured_commands(&state, "startup_commands");

        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            let children = child_states();
            for (pid, state) in &children {
                assert_ne!(
                    state, "Z",
                    "the configured command {pid} was left as a zombie"
                );
            }
            if children.is_empty() {
                return;
            }
            assert!(
                Instant::now() < deadline,
                "the configured command was never reaped: {children:?}"
            );
            std::thread::sleep(Duration::from_millis(5));
        }
    }
}
