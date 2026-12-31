//! One-click Flatpak `:ro` folder access grant & undo for Launch Readiness.
//! Mirrors `pkg/parity/parity_flatpak_grant.py`.

use std::collections::HashSet;
use std::path::Path;
use std::process::Command;

use openbox_core::ApiError;
use openbox_platform::{IS_LINUX, home_dir};
use serde_json::{Value, json};

use crate::defs::Adapter;

pub const GRANT_TIMEOUT_SECONDS: u64 = 30;

/// The one timeout every grant runs under, so the published budget and the
/// subprocess cannot drift apart again (RH-136).
pub fn grant_timeout() -> std::time::Duration {
    std::time::Duration::from_secs(GRANT_TIMEOUT_SECONDS)
}

/// Flatpak keeps every grant in one semicolon-delimited `filesystems=` INI value
/// and reads `:` as the permission separator (`:ro`/`:rw`/`:create`). A folder
/// whose name carries either delimiter can therefore append a second grant or
/// upgrade this one from read-only, so both are refused before the command is
/// built. `:` stays legal on Windows, where it only appears as a drive letter.
pub const GRANT_DELIMITERS: [char; 4] = [';', '\r', '\n', '\0'];

/// The character in `folder` Flatpak would misread as a delimiter, if any.
pub fn unsafe_grant_delimiter(folder: &str) -> Option<char> {
    if let Some(ch) = folder.chars().find(|c| GRANT_DELIMITERS.contains(c)) {
        return Some(ch);
    }
    // A drive-letter colon (`C:\\...`) is the one legal colon; any other
    // colon is Flatpak's permission separator, on every platform. Flatpak
    // grants only ever name Linux paths, so this is not cfg!(windows)-gated.
    let mut chars = folder.chars();
    let drive_colon = matches!(chars.next(), Some(c) if c.is_ascii_alphabetic())
        && chars.next() == Some(':')
        && matches!(chars.next(), Some('\\' | '/'));
    let rest = if drive_colon { &folder[2..] } else { folder };
    if rest.contains(':') {
        return Some(':');
    }
    None
}

pub fn known_flatpak_ids(adapters: &[Adapter]) -> HashSet<String> {
    adapters
        .iter()
        .filter_map(|a| a.flatpak_app_id.clone())
        .collect()
}

pub fn validate_grant(
    adapters: &[Adapter],
    app_id: &str,
    folder: &str,
) -> Result<(String, String), ApiError> {
    let app = app_id.trim();
    if !known_flatpak_ids(adapters).contains(app) {
        return Err(ApiError::bad_request(
            "That Flatpak app is not one OpenBox has a definition for.",
        ));
    }
    let text = folder.trim();
    if text.is_empty() || !Path::new(text).is_absolute() {
        return Err(ApiError::bad_request(
            "The folder must be an absolute path.",
        ));
    }
    let resolved = std::fs::canonicalize(text)
        .map_err(|_| ApiError::bad_request("That folder does not exist."))?;
    let home = home_dir()
        .and_then(|h| std::fs::canonicalize(h).ok())
        .ok_or_else(|| ApiError::bad_request("Could not determine home directory."))?;
    if resolved == home || !resolved.starts_with(&home) {
        return Err(ApiError::bad_request(
            "Only a folder inside your home directory can be granted.",
        ));
    }
    if !resolved.is_dir() {
        return Err(ApiError::bad_request("That folder does not exist."));
    }
    let resolved_text = resolved.to_string_lossy().into_owned();
    if unsafe_grant_delimiter(&resolved_text).is_some() {
        return Err(ApiError::bad_request(
            "That folder's name contains a character Flatpak reads as part of the grant \
             (`;`, `:` or a line break); rename it first.",
        ));
    }
    Ok((app.to_owned(), resolved_text))
}

pub fn grant_command(app: &str, folder: &str, undo: bool) -> Vec<String> {
    if undo {
        vec![
            "flatpak".to_owned(),
            "override".to_owned(),
            "--user".to_owned(),
            format!("--nofilesystem={folder}"),
            app.to_owned(),
        ]
    } else {
        vec![
            "flatpak".to_owned(),
            "override".to_owned(),
            "--user".to_owned(),
            format!("--filesystem={folder}:ro"),
            app.to_owned(),
        ]
    }
}

pub fn apply_grant(
    adapters: &[Adapter],
    app_id: &str,
    folder: &str,
    undo: bool,
) -> Result<Value, ApiError> {
    if !IS_LINUX {
        return Err(ApiError::bad_request(
            "Flatpak grants are only available on Linux.",
        ));
    }
    let (app, path) = validate_grant(adapters, app_id, folder)?;
    let cmd = grant_command(&app, &path, undo);
    let mut proc = Command::new(&cmd[0]);
    proc.args(&cmd[1..]);
    let output = openbox_platform::run_command_timeout(proc, grant_timeout(), 256 * 1024)
        .map_err(|e| ApiError::bad_request(format!("flatpak did not finish the change: {e}")))?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        let stdout = String::from_utf8_lossy(&output.stdout);
        let detail = if !stderr.trim().is_empty() {
            stderr.trim()
        } else if !stdout.trim().is_empty() {
            stdout.trim()
        } else {
            "no detail given"
        };
        let snippet: String = detail.chars().take(300).collect();
        return Err(ApiError::bad_request(format!(
            "flatpak refused the change: {snippet}"
        )));
    }
    Ok(json!({
        "applied": true,
        "undone": undo,
        "app_id": app,
        "path": path,
        "command": cmd.join(" "),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn grant_command_is_read_only_for_a_plain_path() {
        let cmd = grant_command("org.libretro.RetroArch", "/home/u/Games", false);
        assert_eq!(
            cmd,
            vec![
                "flatpak",
                "override",
                "--user",
                "--filesystem=/home/u/Games:ro",
                "org.libretro.RetroArch",
            ]
        );
        assert_eq!(
            grant_command("org.libretro.RetroArch", "/home/u/Games", true),
            vec![
                "flatpak",
                "override",
                "--user",
                "--nofilesystem=/home/u/Games",
                "org.libretro.RetroArch",
            ]
        );
    }

    #[test]
    fn the_grant_runs_under_the_published_timeout() {
        // RH-136: `apply_grant` used to hardcode 15s while the documented budget
        // (and Python) allow 30s, so a slow `flatpak override` was killed early.
        assert_eq!(grant_timeout().as_secs(), GRANT_TIMEOUT_SECONDS);
        assert_eq!(grant_timeout().as_secs(), 30);
    }

    #[test]
    fn a_delimiter_in_the_folder_name_is_reported() {
        // `;` appends a second grant to the `filesystems=` INI value.
        assert_eq!(unsafe_grant_delimiter("/home/u/roms;host"), Some(';'));
        // `:` upgrades the request from `:ro` to `:rw`.
        assert_eq!(unsafe_grant_delimiter("/home/u/roms:rw"), Some(':'));
        assert_eq!(unsafe_grant_delimiter("/home/u/roms\nhost"), Some('\n'));
        assert_eq!(unsafe_grant_delimiter("/home/u/roms\rhost"), Some('\r'));
        assert_eq!(unsafe_grant_delimiter("/home/u/roms\0host"), Some('\0'));
        assert_eq!(unsafe_grant_delimiter("/home/u/Games"), None);
    }
}
