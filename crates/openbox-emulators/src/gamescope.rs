//! Portable Steam gamescope guest helpers and MangoHud / gamescope preset wrappers.
//! Mirrors `pkg/parity/parity_gamescope.py`.

use std::env;
use std::path::Path;
use std::process::Command;
use std::time::Duration;

use openbox_platform::{
    IS_LINUX, IS_MACOS, IS_WINDOWS, browser_application_commands, child_pids,
    external_open_disabled, open_path, resolve_browser_application, spawn_detached_pid, which,
};
use serde_json::{Value, json};
use sha1::{Digest, Sha1};

pub const OPENBOX_STEAM_GAME_ID: u64 = 413_091_001;

const FLATPAK_BROWSERS: &[&str] = &[
    "org.chromium.Chromium",
    "com.google.Chrome",
    "com.brave.Browser",
    "com.microsoft.Edge",
];

pub fn is_gamescope_guest(force: bool) -> bool {
    if force {
        return true;
    }
    if env::var("GAMESCOPE_WAYLAND_DISPLAY").is_ok_and(|v| !v.trim().is_empty()) {
        return true;
    }
    if env::var("STEAM_GAMESCOPE_RESTRICTED").is_ok_and(|v| !v.trim().is_empty()) {
        return true;
    }
    let desktop = format!(
        "{} {} {}",
        env::var("XDG_CURRENT_DESKTOP").unwrap_or_default(),
        env::var("XDG_SESSION_DESKTOP").unwrap_or_default(),
        env::var("DESKTOP_SESSION").unwrap_or_default(),
    )
    .to_ascii_lowercase();
    desktop.contains("gamescope")
}

pub fn should_nest_gamescope(force: bool) -> bool {
    !is_gamescope_guest(force)
}

pub fn is_mangohud_available() -> bool {
    IS_LINUX && which("mangohud").is_some()
}

pub fn is_gamescope_available() -> bool {
    IS_LINUX && which("gamescope").is_some()
}

pub const GAMESCOPE_PRESETS: &[(&str, &str, &[&str])] = &[
    (
        "deck",
        "Steam Deck",
        &[
            "-W",
            "1280",
            "-H",
            "800",
            "-w",
            "1280",
            "-h",
            "800",
            "-F",
            "fsr",
            "--fsr-sharpness",
            "2",
        ],
    ),
    (
        "deck_hd",
        "Steam Deck (HD)",
        &[
            "-W",
            "1280",
            "-H",
            "800",
            "-w",
            "1920",
            "-h",
            "1080",
            "-F",
            "fsr",
            "--fsr-sharpness",
            "2",
        ],
    ),
    (
        "1080p",
        "1080p Full HD",
        &[
            "-W",
            "1920",
            "-H",
            "1080",
            "-w",
            "1920",
            "-h",
            "1080",
            "-F",
            "fsr",
            "--fsr-sharpness",
            "2",
        ],
    ),
    (
        "1440p",
        "1440p QHD",
        &[
            "-W",
            "2560",
            "-H",
            "1440",
            "-w",
            "2560",
            "-h",
            "1440",
            "-F",
            "fsr",
            "--fsr-sharpness",
            "2",
        ],
    ),
    (
        "4k",
        "4K UHD",
        &[
            "-W",
            "3840",
            "-H",
            "2160",
            "-w",
            "3840",
            "-h",
            "2160",
            "-F",
            "fsr",
            "--fsr-sharpness",
            "2",
        ],
    ),
    ("integer", "Integer Scale", &["-F", "integer"]),
    ("stretch", "Stretch to Fit", &["-F", "stretch"]),
    ("borderless", "Borderless Window", &["-b"]),
];

fn custom_preset_args(preset: &Value) -> Vec<String> {
    let mut args = Vec::new();
    let int_field = |k: &str| -> i64 {
        match preset.get(k) {
            Some(Value::Number(n)) => n.as_i64().unwrap_or(0),
            Some(Value::String(s)) => s.trim().parse().unwrap_or(0),
            _ => 0,
        }
    };
    let width = int_field("width");
    let height = int_field("height");
    if width > 0 && height > 0 {
        args.push("-W".into());
        args.push(width.to_string());
        args.push("-H".into());
        args.push(height.to_string());
        let iw = int_field("inner_width");
        let ih = int_field("inner_height");
        if iw > 0 && ih > 0 {
            args.push("-w".into());
            args.push(iw.to_string());
            args.push("-h".into());
            args.push(ih.to_string());
        }
    }
    let refresh = int_field("refresh");
    if refresh > 0 {
        args.push("-r".into());
        args.push(refresh.to_string());
    }
    if preset
        .get("integer")
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        args.push("-F".into());
        args.push("integer".into());
    } else if preset
        .get("stretch")
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        args.push("-F".into());
        args.push("stretch".into());
    } else if preset.get("fsr").and_then(Value::as_bool).unwrap_or(false) {
        args.push("-F".into());
        args.push("fsr".into());
        let sharp = int_field("fsr_sharpness");
        let sharp = if sharp == 0 && preset.get("fsr_sharpness").is_none() {
            2
        } else {
            sharp.clamp(0, 5)
        };
        args.push("--fsr-sharpness".into());
        args.push(sharp.to_string());
    }
    if preset
        .get("borderless")
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        args.push("-b".into());
    }
    if let Some(extra) = preset.get("extra_args") {
        // `extra_args` can be a list or one string. A string is split on
        // whitespace rather than iterated: a char-per-entry reading of "-f"
        // would emit `-` and `f`. `--` is dropped because gamescope stops
        // parsing there, which would hand the rest to the nested command.
        let parts: Vec<String> = match extra {
            Value::Array(items) => items
                .iter()
                .filter_map(Value::as_str)
                .map(|s| s.trim().to_owned())
                .collect(),
            Value::String(text) => text.split_whitespace().map(str::to_owned).collect(),
            _ => Vec::new(),
        };
        for part in parts {
            if !part.is_empty() && part != "--" {
                args.push(part);
            }
        }
    }
    args
}

pub fn get_gamescope_preset(name: &str, custom: Option<&Value>) -> Option<Value> {
    let key = name.trim().to_lowercase();
    if key.is_empty() {
        return None;
    }
    if let Some(arr) = custom.and_then(Value::as_array) {
        for preset in arr {
            if let Some(pname) = preset.get("name").and_then(Value::as_str)
                && pname.trim().to_lowercase() == key
            {
                let label = pname.trim();
                return Some(json!({
                    "label": if label.is_empty() { key.as_str() } else { label },
                    "args": custom_preset_args(preset),
                    "custom": true,
                }));
            }
        }
    }
    for (id, label, args) in GAMESCOPE_PRESETS {
        if *id == key {
            return Some(json!({
                "label": label,
                "args": args,
                "custom": false,
            }));
        }
    }
    None
}

pub fn list_gamescope_presets(custom: Option<&Value>) -> Vec<Value> {
    let mut items: Vec<Value> = GAMESCOPE_PRESETS
        .iter()
        .map(|(name, label, _)| json!([name, label]))
        .collect();
    if let Some(arr) = custom.and_then(Value::as_array) {
        for item in arr {
            if let Some(name) = item.get("name").and_then(Value::as_str) {
                let trimmed = name.trim();
                if !trimmed.is_empty() {
                    items.push(json!([trimmed, format!("{trimmed} (custom)")]));
                }
            }
        }
    }
    items
}

/// The `STEAM_GAME` app id for a library game: its Steam id, or a synthetic one.
///
/// The synthetic id is derived exactly like `parity_gamescope.steam_game_id_for`,
/// so the controller profile Gamescope reads is the same whichever backend
/// launches the game. It also accepts a numeric `steam_app_id`, which importers
/// store as a JSON integer (RH-131).
pub fn steam_game_id_for(game: &Value) -> u64 {
    if !game.is_object() {
        return OPENBOX_STEAM_GAME_ID;
    }
    let raw = match game.get("steam_app_id") {
        Some(Value::String(s)) => s.trim().to_owned(),
        Some(Value::Number(n)) => n.to_string(),
        _ => String::new(),
    };
    if let Ok(id) = raw.parse::<u64>()
        && id > 0
    {
        return id;
    }
    // Python builds the seed with `str(game.get(key) or "")`, so a numeric
    // `lutris_id`/`heroic_app_id` still contributes its digits.
    let text = |key: &str| match game.get(key) {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Number(n)) => n.to_string(),
        _ => String::new(),
    };
    let seed = [
        text("source"),
        text("heroic_app_id"),
        text("lutris_id"),
        text("gameyfin_id"),
        text("path"),
        text("name"),
    ]
    .join("|");
    let digest = hex::encode(Sha1::digest(seed.as_bytes()));
    // Keep out of Steam's reserved low range; stay below signed 32-bit.
    let n = u32::from_str_radix(&digest[..8], 16).unwrap_or(0);
    700_000_000 + u64::from(n % 200_000_000)
}

pub fn wrap_launch_command(args: &[String], game: &Value, settings: &Value) -> Vec<String> {
    let mut wrapped = args.to_vec();
    if !IS_LINUX || wrapped.is_empty() {
        return wrapped;
    }
    let mangohud = settings
        .get("mangohud_enabled")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    if mangohud && is_mangohud_available() && wrapped[0] != "mangohud" {
        wrapped.insert(0, "mangohud".to_owned());
    }
    let preset_id = game
        .get("gamescope_preset")
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())
        .or_else(|| {
            settings
                .get("gamescope_preset")
                .and_then(Value::as_str)
                .filter(|s| !s.trim().is_empty())
        })
        .unwrap_or("");
    if !preset_id.is_empty()
        && should_nest_gamescope(false)
        && let Some(gs_bin) = which("gamescope")
        && let Some(preset) =
            get_gamescope_preset(preset_id, settings.get("gamescope_custom_presets"))
    {
        let mut prefix = vec![gs_bin.to_string_lossy().into_owned()];
        if let Some(gs_args) = preset.get("args").and_then(Value::as_array) {
            for a in gs_args {
                if let Some(s) = a.as_str() {
                    prefix.push(s.to_owned());
                }
            }
        }
        prefix.push("--".to_owned());
        prefix.extend(wrapped);
        wrapped = prefix;
    }
    wrapped
}

pub fn game_mode_url(base_url: &str) -> String {
    if let Ok(mut parsed) = reqwest::Url::parse(base_url) {
        let pairs: Vec<(String, String)> = parsed
            .query_pairs()
            .filter(|(k, _)| k != "deeplink")
            .map(|(k, v)| (k.into_owned(), v.into_owned()))
            .collect();
        {
            let mut qp = parsed.query_pairs_mut();
            qp.clear();
            for (k, v) in pairs {
                qp.append_pair(&k, &v);
            }
            qp.append_pair("deeplink", "bigbox");
        }
        return parsed.to_string();
    }
    if base_url.contains('?') {
        format!("{base_url}&deeplink=bigbox")
    } else {
        format!("{base_url}?deeplink=bigbox")
    }
}

pub fn bigbox_launch_url(url: &str, argv: &[String]) -> String {
    if argv.iter().any(|a| a == "--bigbox") {
        game_mode_url(url)
    } else {
        url.to_owned()
    }
}

/// Run `cmd`, returning its stdout when it exits successfully within `timeout`.
///
/// `run_command_timeout` drains the child's pipes on helper threads while it
/// waits. Polling `try_wait` and only reading stdout afterwards deadlocked:
/// `flatpak list`/`wmctrl`/`xdotool` output past the ~64 KiB pipe buffer blocks
/// the child in `write()`, so it never exits and is killed at the deadline (RH-129).
fn run_bounded_stdout(cmd: Command, timeout: Duration) -> Option<String> {
    let out = openbox_platform::run_command_timeout(cmd, timeout, 65_536).ok()?;
    if !out.status.success() {
        return None;
    }
    Some(String::from_utf8_lossy(&out.stdout).into_owned())
}

pub fn resolve_kiosk_browser() -> Option<Vec<String>> {
    for cand in browser_application_commands() {
        if cand.to_ascii_lowercase().contains("firefox") {
            continue;
        }
        let p = Path::new(&cand);
        if p.is_absolute() || cand.contains(std::path::MAIN_SEPARATOR) {
            if p.is_file() {
                return Some(vec![cand]);
            }
            continue;
        }
        if let Some(found) = which(&cand) {
            return Some(vec![found.to_string_lossy().into_owned()]);
        }
    }
    if IS_LINUX && let Some(flatpak) = which("flatpak") {
        for app_id in FLATPAK_BROWSERS {
            let mut cmd = Command::new(&flatpak);
            cmd.args(["info", app_id]);
            if run_bounded_stdout(cmd, Duration::from_secs(5)).is_some() {
                return Some(vec![
                    flatpak.to_string_lossy().into_owned(),
                    "run".to_owned(),
                    (*app_id).to_owned(),
                ]);
            }
        }
    }
    None
}

pub fn resolve_app_window_browser() -> Option<Vec<String>> {
    if let Some(b) = resolve_kiosk_browser() {
        return Some(b);
    }
    if let Some(resolved) = resolve_browser_application() {
        return Some(vec![resolved]);
    }
    which("firefox").map(|p| vec![p.to_string_lossy().into_owned()])
}

/// Whether an argv launches a Firefox-family browser.
///
/// Firefox takes `--new-window` plus a positional URL and sizes the window with
/// `--width`/`--height`; Chromium takes `--app=URL` and `--window-size=W,H`.
/// Only the argv says which it is: a Flatpak browser starts with `flatpak run`,
/// so the binary name alone cannot decide.
pub fn is_firefox_argv(browser_argv: &[String]) -> bool {
    browser_argv
        .iter()
        .any(|arg| arg.to_lowercase().contains("firefox"))
}

pub fn kiosk_command(
    browser_argv: &[String],
    url: &str,
    width: Option<u32>,
    height: Option<u32>,
) -> Vec<String> {
    if browser_argv.is_empty() {
        return Vec::new();
    }
    let mut args = browser_argv.to_vec();
    // Every Flatpak browser OpenBox launches is Chromium-family: it rejects
    // `--width`/`--height` and needs `--app=` for the chrome-less window.
    if is_firefox_argv(&args) {
        args.push("--new-window".to_owned());
        args.push(url.to_owned());
        if let (Some(w), Some(h)) = (width, height) {
            args.push("--width".to_owned());
            args.push(w.to_string());
            args.push("--height".to_owned());
            args.push(h.to_string());
        }
        return args;
    }
    args.push(format!("--app={url}"));
    args.push("--new-window".to_owned());
    if let (Some(w), Some(h)) = (width, height) {
        args.push(format!("--window-size={w},{h}"));
    }
    args
}

fn scrubbed_host_command(bin: &str) -> Command {
    let mut cmd = Command::new(bin);
    for var in [
        "LD_LIBRARY_PATH",
        "PYTHONHOME",
        "PYTHONPATH",
        "TCL_LIBRARY",
        "TK_LIBRARY",
    ] {
        cmd.env_remove(var);
    }
    cmd
}

/// Open the OpenBox UI in kiosk mode, a chrome-less `--app=` window, or the OS browser.
pub fn open_ui(
    url: &str,
    guest: bool,
    force_game_mode: bool,
    native_window: bool,
    width: Option<u32>,
    height: Option<u32>,
) -> Value {
    let target = if guest || force_game_mode {
        game_mode_url(url)
    } else {
        url.to_owned()
    };
    let disabled = external_open_disabled();
    if guest || force_game_mode || native_window {
        let (browser, mode) = if guest || force_game_mode {
            (resolve_kiosk_browser(), "kiosk")
        } else {
            (resolve_app_window_browser(), "app")
        };
        if let Some(browser_argv) = browser
            && !disabled
        {
            let argv = kiosk_command(&browser_argv, &target, width, height);
            if !argv.is_empty() {
                let mut cmd = scrubbed_host_command(&argv[0]);
                cmd.args(&argv[1..]);
                if let Ok(pid) = spawn_detached_pid(cmd) {
                    return json!({
                        "url": target,
                        "mode": mode,
                        "browser": browser_argv[0],
                        "pid": pid,
                    });
                }
            }
        }
    }
    if IS_MACOS && !disabled {
        let mut cmd = scrubbed_host_command("/usr/bin/open");
        cmd.arg(&target);
        if let Ok(pid) = spawn_detached_pid(cmd) {
            return json!({"url": target, "mode": "default", "browser": "", "pid": pid});
        }
    }
    if IS_WINDOWS && !disabled && open_path(&target).is_ok() {
        return json!({"url": target, "mode": "default", "browser": "", "pid": Value::Null});
    }
    if IS_LINUX
        && !disabled
        && let Some(xdg) = which("xdg-open")
    {
        let mut cmd = scrubbed_host_command(&xdg.to_string_lossy());
        cmd.arg(&target);
        if let Ok(pid) = spawn_detached_pid(cmd) {
            return json!({
                "url": target,
                "mode": "xdg-open",
                "browser": xdg.to_string_lossy(),
                "pid": pid,
            });
        }
    }
    tracing::info!("OpenBox server running at {target} — open this URL in a browser.");
    json!({"url": target, "mode": "webbrowser", "browser": "", "pid": Value::Null})
}

/// Best-effort X11/Xwayland window tagger setting `STEAM_GAME` property on Gamescope UI windows.
pub fn mark_process_windows(pid: u32, app_id: u64, window_class: Option<&str>) -> Vec<String> {
    if !IS_LINUX {
        return Vec::new();
    }
    let display = env::var("DISPLAY").unwrap_or_default();
    if display.trim().is_empty() {
        return Vec::new();
    }
    let xprop = which("xprop");
    let Some(xprop_bin) = xprop else {
        return Vec::new();
    };
    let xdotool = which("xdotool");
    let wmctrl = which("wmctrl");
    let mut marked = Vec::new();
    let app_str = app_id.to_string();

    for _ in 0..8 {
        // Re-read the child tree each attempt: launchers, Steam/Proton wrappers and
        // kiosk browsers fork the window-owning renderer after t=0, so a snapshot
        // taken once before the loop never contains it (RH-130).
        let pids = child_pids(pid as i32);
        let mut candidates = Vec::new();
        if let Some(ref xd) = xdotool {
            for p in &pids {
                let mut cmd = Command::new(xd);
                cmd.args(["search", "--pid", &p.to_string()]);
                if let Some(out) = run_bounded_stdout(cmd, Duration::from_secs(5)) {
                    for line in out.lines() {
                        let t = line.trim();
                        if !t.is_empty() && !candidates.iter().any(|c| c == t) {
                            candidates.push(t.to_owned());
                        }
                    }
                }
            }
            if candidates.is_empty()
                && let Some(cls) = window_class.map(str::trim).filter(|s| !s.is_empty())
            {
                let mut cmd = Command::new(xd);
                cmd.args(["search", "--class", cls]);
                if let Some(out) = run_bounded_stdout(cmd, Duration::from_secs(5)) {
                    for line in out.lines() {
                        let t = line.trim();
                        if !t.is_empty() && !candidates.iter().any(|c| c == t) {
                            candidates.push(t.to_owned());
                        }
                    }
                }
            }
        } else if let Some(ref wm) = wmctrl {
            let mut cmd = Command::new(wm);
            cmd.arg("-lp");
            if let Some(out) = run_bounded_stdout(cmd, Duration::from_secs(5)) {
                for line in out.lines() {
                    let parts: Vec<&str> = line.split_whitespace().collect();
                    if parts.len() >= 3
                        && let Ok(owner) = parts[2].parse::<i32>()
                        && pids.contains(&owner)
                        && !candidates.iter().any(|c| c == parts[0])
                    {
                        candidates.push(parts[0].to_owned());
                    }
                }
            }
        }
        for wid in candidates {
            if marked.contains(&wid) {
                continue;
            }
            let mut cmd = Command::new(&xprop_bin);
            cmd.args([
                "-id",
                &wid,
                "-f",
                "STEAM_GAME",
                "32c",
                "-set",
                "STEAM_GAME",
                &app_str,
            ]);
            if run_bounded_stdout(cmd, Duration::from_secs(5)).is_some() {
                marked.push(wid);
            }
        }
        if !marked.is_empty() {
            break;
        }
        std::thread::sleep(Duration::from_millis(250));
    }
    marked
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn steam_game_id_accepts_json_numbers_and_matches_python_synthetic_ids() {
        // RH-131: importers store `steam_app_id` as a JSON integer.
        assert_eq!(steam_game_id_for(&json!({"steam_app_id": 440})), 440);
        assert_eq!(steam_game_id_for(&json!({"steam_app_id": "440"})), 440);
        // Zero/absent ids fall through to the synthetic id.
        assert_ne!(steam_game_id_for(&json!({"steam_app_id": 0})), 0);

        // Synthetic ids are pinned to `parity_gamescope.steam_game_id_for`, so the
        // controller profile Gamescope reads is identical from either backend.
        assert_eq!(steam_game_id_for(&json!({})), 785_322_117);
        assert_eq!(
            steam_game_id_for(&json!({"name": "Celeste", "path": "/games/celeste/Celeste"})),
            835_248_282
        );
        assert_eq!(
            steam_game_id_for(&json!({
                "source": "Epic",
                "heroic_app_id": "abc123",
                "name": "Control",
                "path": "/games/control",
            })),
            852_560_272
        );
        assert_eq!(
            steam_game_id_for(&json!({
                "source": "Lutris",
                "lutris_id": 42,
                "name": "Wine Game",
                "path": "/games/wine.exe",
            })),
            853_658_680
        );
        // A non-object game is the OpenBox shelf itself.
        assert_eq!(steam_game_id_for(&json!(null)), OPENBOX_STEAM_GAME_ID);
    }

    #[test]
    fn gamescope_urls_and_kiosk_command_building() {
        assert_eq!(
            game_mode_url("http://127.0.0.1:8080/?token=abc"),
            "http://127.0.0.1:8080/?token=abc&deeplink=bigbox"
        );
        assert_eq!(
            bigbox_launch_url("http://127.0.0.1:8080/", &["--no-browser".to_owned()],),
            "http://127.0.0.1:8080/"
        );
        assert_eq!(
            bigbox_launch_url("http://127.0.0.1:8080/?token=abc", &["--bigbox".to_owned()],),
            "http://127.0.0.1:8080/?token=abc&deeplink=bigbox"
        );
        assert_eq!(
            kiosk_command(
                &["chromium".to_owned()],
                "http://127.0.0.1:8080/",
                Some(1280),
                Some(800),
            ),
            vec![
                "chromium",
                "--app=http://127.0.0.1:8080/",
                "--new-window",
                "--window-size=1280,800",
            ]
        );
        assert_eq!(
            kiosk_command(
                &["/usr/bin/firefox".to_owned()],
                "http://127.0.0.1:8080/",
                Some(1280),
                Some(800),
            ),
            vec![
                "/usr/bin/firefox",
                "--new-window",
                "http://127.0.0.1:8080/",
                "--width",
                "1280",
                "--height",
                "800",
            ]
        );
    }

    // PP-27: a Flatpak browser argv starts with `flatpak run`, so the app id is
    // the only thing that says whether the browser takes Chromium flags.
    #[test]
    fn flatpak_chromium_browsers_take_chromium_flags() {
        for app_id in [
            "org.chromium.Chromium",
            "com.google.Chrome",
            "com.brave.Browser",
            "com.microsoft.Edge",
        ] {
            let argv = vec![
                "/usr/bin/flatpak".to_owned(),
                "run".to_owned(),
                app_id.to_owned(),
            ];
            assert_eq!(
                kiosk_command(&argv, "http://127.0.0.1:8080/", Some(1280), Some(720)),
                vec![
                    "/usr/bin/flatpak",
                    "run",
                    app_id,
                    "--app=http://127.0.0.1:8080/",
                    "--new-window",
                    "--window-size=1280,720",
                ],
                "{app_id}"
            );
        }

        // A Flatpak Firefox still gets the Firefox flags.
        let firefox = vec![
            "/usr/bin/flatpak".to_owned(),
            "run".to_owned(),
            "org.mozilla.firefox".to_owned(),
        ];
        assert!(is_firefox_argv(&firefox));
        assert_eq!(
            kiosk_command(&firefox, "http://127.0.0.1:8080/", Some(1280), Some(720)),
            vec![
                "/usr/bin/flatpak",
                "run",
                "org.mozilla.firefox",
                "--new-window",
                "http://127.0.0.1:8080/",
                "--width",
                "1280",
                "--height",
                "720",
            ]
        );
    }
}
