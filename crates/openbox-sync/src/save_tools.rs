//! Optional Ludusavi and Hoard save-tool integrations (`pkg/parity/parity_save_tools.py`).

use std::path::PathBuf;
use std::process::Command;
use std::time::Duration;

use openbox_platform::{is_executable, run_command_timeout};
use serde_json::{Value, json};

use crate::saves::expand_user_path;

fn which_executable(name: &str) -> Option<PathBuf> {
    let path_var = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path_var) {
        let cand = dir.join(name);
        if is_executable(&cand) {
            return Some(cand);
        }
        #[cfg(windows)]
        {
            let exe = dir.join(format!("{name}.exe"));
            if is_executable(&exe) {
                return Some(exe);
            }
        }
    }
    None
}

pub fn save_tool_status() -> Value {
    json!({
        "ludusavi": which_executable("ludusavi").is_some(),
        "hoard": which_executable("hoard").is_some(),
    })
}

pub fn run_ludusavi(
    action: &str,
    game_name: &str,
    path: &str,
    force: bool,
) -> Result<Value, (u16, String)> {
    let Some(binary) = which_executable("ludusavi") else {
        return Err((
            404,
            "ludusavi is not installed. Install it from https://github.com/mtkennerly/ludusavi"
                .to_owned(),
        ));
    };
    if !matches!(action, "backup" | "restore" | "backups" | "find") {
        return Err((
            400,
            "Ludusavi action must be backup, restore, backups, or find.".to_owned(),
        ));
    }
    let mut cmd = Command::new(&binary);
    cmd.arg(action).arg("--api");
    if force && matches!(action, "backup" | "restore") {
        cmd.arg("--force");
    }
    if !path.trim().is_empty() {
        cmd.arg("--path").arg(expand_user_path(path));
    }
    if !game_name.trim().is_empty() && matches!(action, "backup" | "restore" | "find") {
        cmd.arg("--").arg(game_name);
    }
    let out = run_command_timeout(cmd, Duration::from_secs(120), 8 * 1024 * 1024)
        .map_err(|e| (500, format!("ludusavi failed: {e}")))?;
    let stdout = String::from_utf8_lossy(&out.stdout).trim().to_owned();
    let stderr = String::from_utf8_lossy(&out.stderr).trim().to_owned();
    let payload: Value = if stdout.is_empty() {
        json!({})
    } else {
        serde_json::from_str(&stdout).unwrap_or_else(|_| json!({"raw": stdout}))
    };
    if !out.status.success() && payload.as_object().is_some_and(|m| m.is_empty()) {
        let msg = if !stderr.is_empty() {
            stderr
        } else if !stdout.is_empty() {
            stdout
        } else {
            "ludusavi failed".to_owned()
        };
        return Err((500, msg));
    }
    Ok(json!({
        "ok": out.status.success(),
        "action": action,
        "result": payload,
        "stderr": stderr,
    }))
}

/// Reject a game name the Hoard CLI would read as an option.
///
/// `--` ends option parsing for the Hoard subcommands that honour it, but a
/// request-supplied name must never be able to become an option at all, so a
/// leading `-` and control characters (including NUL) are refused before the
/// command line is built. Mirrors `pkg/parity/parity_save_tools.py`.
fn checked_game_name(game_name: &str) -> Result<&str, (u16, String)> {
    if game_name.starts_with('-') {
        return Err((400, "Hoard game name must not start with '-'.".to_owned()));
    }
    if game_name.chars().any(char::is_control) {
        return Err((
            400,
            "Hoard game name must not contain control characters.".to_owned(),
        ));
    }
    Ok(game_name)
}

/// Hoard arguments after the binary; `--` keeps a title from becoming a flag.
fn hoard_arguments(action: &str, game_name: &str) -> Result<Vec<String>, (u16, String)> {
    if action == "list" {
        return Ok(vec!["list".to_owned()]);
    }
    if game_name.trim().is_empty() {
        return Ok(vec![action.to_owned()]);
    }
    // "--" ends option parsing so a title such as "--config-file=/tmp/evil.toml"
    // is passed as the positional name, never read as a flag (matches
    // `run_ludusavi`); the name is checked first so it can never be an option
    // even on a subcommand that ignores the terminator.
    Ok(vec![
        action.to_owned(),
        "--".to_owned(),
        checked_game_name(game_name)?.to_owned(),
    ])
}

pub fn run_hoard(action: &str, game_name: &str) -> Result<Value, (u16, String)> {
    let Some(binary) = which_executable("hoard") else {
        return Err((
            404,
            "hoard is not installed. Install it from https://github.com/rleeon/hoard".to_owned(),
        ));
    };
    if !matches!(action, "backup" | "restore" | "list") {
        return Err((
            400,
            "Hoard action must be backup, restore, or list.".to_owned(),
        ));
    }
    let mut cmd = Command::new(&binary);
    for argument in hoard_arguments(action, game_name)? {
        cmd.arg(argument);
    }
    let out = run_command_timeout(cmd, Duration::from_secs(120), 8 * 1024 * 1024)
        .map_err(|e| (500, format!("hoard failed: {e}")))?;
    let stdout = String::from_utf8_lossy(&out.stdout).trim().to_owned();
    let stderr = String::from_utf8_lossy(&out.stderr).trim().to_owned();
    if !out.status.success() {
        let msg = if !stderr.is_empty() {
            stderr
        } else if !stdout.is_empty() {
            stdout
        } else {
            "hoard failed".to_owned()
        };
        return Err((500, msg));
    }
    Ok(json!({
        "ok": true,
        "action": action,
        "output": stdout,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(action: &str, game_name: &str) -> Vec<String> {
        hoard_arguments(action, game_name).expect("arguments")
    }

    #[test]
    fn options_end_before_the_game_name() {
        assert_eq!(
            args("restore", "Chrono Trigger"),
            ["restore", "--", "Chrono Trigger"]
        );
        assert_eq!(args("backup", "Hades"), ["backup", "--", "Hades"]);
    }

    #[test]
    fn option_like_game_names_are_rejected() {
        for name in [
            "--config-file=/tmp/evil.toml",
            "--hoards-root=/tmp/pwn",
            "--help",
            "-h",
            "-",
        ] {
            let err = hoard_arguments("backup", name).expect_err(name);
            assert_eq!(err.0, 400, "{name}");
            assert!(err.1.contains("must not start with '-'"), "{name}");
        }
    }

    #[test]
    fn control_characters_are_rejected() {
        for name in ["Chrono\0Trigger", "Chrono\nTrigger", "Chrono\u{85}Trigger"] {
            let err = hoard_arguments("backup", name).expect_err(name);
            assert_eq!(err.0, 400, "{name}");
            assert!(
                err.1.contains("must not contain control characters"),
                "{name}"
            );
        }
    }

    #[test]
    fn list_and_nameless_backups_keep_their_arguments() {
        assert_eq!(args("list", "--config-file=/tmp/evil.toml"), ["list"]);
        assert_eq!(args("backup", ""), ["backup"]);
        assert_eq!(args("backup", "   "), ["backup"]);
    }
}
