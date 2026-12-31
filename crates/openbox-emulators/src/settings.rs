//! Per-emulator settings schemas, validation, launch-argument application, and version probes.
//! Mirrors `pkg/parity/parity_emulator_settings.py`.

use std::collections::HashMap;
use std::path::Path;
use std::process::Command;
use std::sync::LazyLock;
use std::time::{Duration, Instant};

use openbox_io::atomic_write_text;
use openbox_platform::{resolve_native_executable, which};
use parking_lot::Mutex;
use serde_json::{Map, Value, json};

const VERSION_CACHE_TTL: Duration = Duration::from_secs(60);

static VERSION_CACHE: LazyLock<Mutex<HashMap<String, (Instant, Value)>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

pub fn settings_schemas() -> Value {
    json!({
        "mame": {
            "label": "MAME",
            "fields": {
                "monitor": {"type": "integer", "minimum": 1, "maximum": 4, "default": 1},
                "borderless": {"type": "boolean", "default": false},
                "screen_effect": {"type": "enum", "values": ["none", "scanlines"], "default": "none"},
                "lightgun": {"type": "boolean", "default": false},
                "trackball": {"type": "boolean", "default": false},
            },
        },
        "retroarch": {
            "label": "RetroArch",
            "fields": {
                "display_mode": {
                    "type": "enum",
                    "values": ["windowed", "fullscreen", "borderless"],
                    "default": "fullscreen",
                },
                "screen_effect": {"type": "enum", "values": ["none", "scanlines"], "default": "none"},
                "run_ahead": {"type": "integer", "minimum": 0, "maximum": 3, "default": 0},
                "rewind": {"type": "boolean", "default": false},
                "upscale": {"type": "integer", "minimum": 1, "maximum": 4, "default": 1},
            },
        },
    })
}

pub fn canonical_emulator_id(emulator_id: &str) -> Result<&'static str, String> {
    match emulator_id.trim().to_ascii_lowercase().as_str() {
        "mame" | "org.mamedev.mame" => Ok("mame"),
        "retroarch" | "org.libretro.retroarch" => Ok("retroarch"),
        "" => Err("Unknown emulator: (empty)".to_owned()),
        _ => Err(format!("Unknown emulator: {emulator_id}")),
    }
}

pub fn app_id_for_canonical(canonical: &str) -> &'static str {
    match canonical {
        "mame" => "org.mamedev.MAME",
        "retroarch" => "org.libretro.RetroArch",
        _ => "",
    }
}

fn coerce_field(field: &Value, val: &Value, name: &str) -> Result<Value, String> {
    let kind = field.get("type").and_then(Value::as_str).unwrap_or("");
    match kind {
        "integer" => {
            if val.is_boolean() {
                return Err(format!("{name} must be an integer."));
            }
            let n = if let Some(i) = val.as_i64() {
                i
            } else if let Some(f) = val.as_f64() {
                if f.fract() != 0.0 {
                    return Err(format!("{name} must be an integer."));
                }
                f as i64
            } else if let Some(s) = val.as_str() {
                s.trim()
                    .parse::<i64>()
                    .map_err(|_| format!("{name} must be an integer."))?
            } else {
                return Err(format!("{name} must be an integer."));
            };
            let min = field
                .get("minimum")
                .and_then(Value::as_i64)
                .unwrap_or(i64::MIN);
            let max = field
                .get("maximum")
                .and_then(Value::as_i64)
                .unwrap_or(i64::MAX);
            if n < min || n > max {
                return Err(format!("{name} must be between {min} and {max}."));
            }
            Ok(Value::from(n))
        }
        "boolean" => {
            if let Some(b) = val.as_bool() {
                return Ok(Value::Bool(b));
            }
            if let Some(i) = val.as_i64()
                && (i == 0 || i == 1)
            {
                return Ok(Value::Bool(i == 1));
            }
            if let Some(s) = val.as_str() {
                match s.trim().to_ascii_lowercase().as_str() {
                    "1" | "true" | "yes" | "on" => return Ok(Value::Bool(true)),
                    "0" | "false" | "no" | "off" => return Ok(Value::Bool(false)),
                    _ => {}
                }
            }
            Err(format!("{name} must be true or false."))
        }
        "enum" => {
            let allowed: Vec<&str> = field
                .get("values")
                .and_then(Value::as_array)
                .map(|a| a.iter().filter_map(Value::as_str).collect())
                .unwrap_or_default();
            if let Some(s) = val.as_str()
                && allowed.contains(&s)
            {
                return Ok(Value::String(s.to_owned()));
            }
            Err(format!("{name} must be one of: {}.", allowed.join(", ")))
        }
        _ => Err(format!("{name} has an unsupported type.")),
    }
}

pub fn normalize_values(
    emulator_id: &str,
    values: Option<&Value>,
) -> Result<Map<String, Value>, String> {
    let canonical = canonical_emulator_id(emulator_id)?;
    let schemas = settings_schemas();
    let schema = &schemas[canonical];
    let Some(val) = values else {
        return Ok(Map::new());
    };
    if val.is_null() {
        return Ok(Map::new());
    }
    let Some(obj) = val.as_object() else {
        return Err("Emulator settings values must be an object.".to_owned());
    };
    let Some(fields) = schema.get("fields").and_then(Value::as_object) else {
        return Err(format!(
            "Emulator settings schema for {canonical} is invalid."
        ));
    };
    let label = schema["label"].as_str().unwrap_or(canonical);
    let mut cleaned = Map::new();
    for (name, v) in obj {
        let Some(field) = fields.get(name) else {
            return Err(format!("Unknown setting for {label}: {name}"));
        };
        cleaned.insert(name.clone(), coerce_field(field, v, name)?);
    }
    Ok(cleaned)
}

fn lookup_entry<'a>(state: &'a Value, canonical: &str) -> Option<&'a Map<String, Value>> {
    let entries = state.get("emulator_settings")?.as_object()?;
    if let Some(e) = entries.get(canonical).and_then(Value::as_object) {
        return Some(e);
    }
    let app_id = app_id_for_canonical(canonical);
    entries.iter().find_map(|(k, v)| {
        let kl = k.to_ascii_lowercase();
        if (kl == canonical || kl == app_id.to_ascii_lowercase()) && v.is_object() {
            v.as_object()
        } else {
            None
        }
    })
}

pub fn is_managed(state: &Value, emulator_id: &str) -> bool {
    let Ok(canonical) = canonical_emulator_id(emulator_id) else {
        return false;
    };
    lookup_entry(state, canonical)
        .and_then(|e| e.get("managed"))
        .and_then(Value::as_bool)
        .unwrap_or(false)
}

pub fn effective_values(state: &Value, emulator_id: &str, platform: &str) -> Map<String, Value> {
    let Ok(canonical) = canonical_emulator_id(emulator_id) else {
        return Map::new();
    };
    let schemas = settings_schemas();
    let Some(fields) = schemas
        .get(canonical)
        .and_then(|s| s.get("fields"))
        .and_then(Value::as_object)
    else {
        return Map::new();
    };
    let mut values = Map::new();
    for (name, spec) in fields {
        values.insert(name.clone(), spec["default"].clone());
    }
    if let Some(entry) = lookup_entry(state, canonical) {
        if let Some(glob) = entry.get("global").and_then(Value::as_object) {
            for (k, v) in glob {
                if let Some(spec) = fields.get(k)
                    && let Ok(c) = coerce_field(spec, v, k)
                {
                    values.insert(k.clone(), c);
                }
            }
        }
        if !platform.is_empty()
            && let Some(plat) = entry
                .get("platforms")
                .and_then(|p| p.get(platform))
                .and_then(Value::as_object)
        {
            for (k, v) in plat {
                if let Some(spec) = fields.get(k)
                    && let Ok(c) = coerce_field(spec, v, k)
                {
                    values.insert(k.clone(), c);
                }
            }
        }
    }
    values
}

/// The Flatpak application ID a `flatpak run <app-id> ...` wrapper launches, if `argv`
/// is such a wrapper. `flatpak run` accepts its own options (`--arch`, `--command`, ...)
/// before the app ID, so the first non-flag argument after `run` is the app ID.
pub fn flatpak_app_id_from_argv(argv: &[String]) -> Option<&str> {
    let exe = argv
        .first()?
        .rsplit(['/', '\\'])
        .next()
        .unwrap_or("")
        .trim_end_matches(".exe")
        .to_ascii_lowercase();
    if exe != "flatpak" {
        return None;
    }
    let rest = argv.get(1..)?;
    let run_pos = rest.iter().position(|a| a == "run")?;
    rest.get(run_pos + 1..)?
        .iter()
        .find(|a| !a.starts_with('-'))
        .map(String::as_str)
}

/// Index into `argv` at which the *emulator's own* arguments begin.
///
/// For a native launch that is `0`; for a Flatpak-wrapped launch it is the position
/// just after the app ID, so wrapper-owned arguments are never split by emulator flags.
pub fn emulator_arg_start(argv: &[String]) -> usize {
    let Some(app_id) = flatpak_app_id_from_argv(argv) else {
        return 0;
    };
    argv.iter()
        .position(|a| a == app_id)
        .map_or(0, |pos| pos + 1)
}

fn insert_before_rom(argv: &[String], flags: &[String]) -> Vec<String> {
    if flags.is_empty() {
        return argv.to_vec();
    }
    // Only consider the emulator's own arguments: `flatpak run <app-id>` owns everything
    // before the app ID, and flags must land after it.
    let base = emulator_arg_start(argv);
    let own = argv.len().saturating_sub(base);
    let idx = if own < 2 || argv.last().is_some_and(|s| s.starts_with('-')) {
        argv.len()
    } else {
        argv.len() - 1
    };
    let mut out = Vec::with_capacity(argv.len() + flags.len());
    out.extend_from_slice(&argv[..idx]);
    out.extend_from_slice(flags);
    out.extend_from_slice(&argv[idx..]);
    out
}

/// Attach a RetroArch `--appendconfig` path to `argv`, merging into any existing
/// `--appendconfig` flag instead of emitting a duplicate flag (RetroArch only honors
/// the last `--appendconfig` argument when repeated).
pub fn attach_appendconfig(argv: &[String], config_path: &Path) -> Vec<String> {
    let path = config_path.to_string_lossy().into_owned();
    let mut updated = argv.to_vec();
    for idx in 0..updated.len() {
        if updated[idx] == "--appendconfig" {
            if idx + 1 < updated.len() {
                let existing = updated[idx + 1].trim();
                if existing.is_empty() {
                    updated[idx + 1] = path;
                } else if !existing.split('|').any(|part| part.trim() == path) {
                    updated[idx + 1] = format!("{existing}|{path}");
                }
            } else {
                updated.push(path);
            }
            return updated;
        }
        if let Some(existing) = updated[idx].strip_prefix("--appendconfig=") {
            let trimmed = existing.trim();
            if trimmed.is_empty() {
                updated[idx] = format!("--appendconfig={path}");
            } else if !trimmed.split('|').any(|part| part.trim() == path) {
                updated[idx] = format!("--appendconfig={trimmed}|{path}");
            }
            return updated;
        }
    }
    insert_before_rom(&updated, &["--appendconfig".to_owned(), path])
}

/// Replace any existing `--appendconfig` value in `argv` with a single merged `config_path`,
/// or insert `--appendconfig <config_path>` before the ROM argument if absent.
pub fn set_single_appendconfig(argv: &[String], config_path: &Path) -> Vec<String> {
    let path = config_path.to_string_lossy().into_owned();
    let mut updated = Vec::with_capacity(argv.len() + 2);
    let mut replaced = false;
    let mut idx = 0;
    while idx < argv.len() {
        if argv[idx] == "--appendconfig" {
            if !replaced {
                updated.push("--appendconfig".to_owned());
                updated.push(path.clone());
                replaced = true;
            }
            idx += if idx + 1 < argv.len() { 2 } else { 1 };
            continue;
        }
        if argv[idx].starts_with("--appendconfig=") {
            if !replaced {
                updated.push("--appendconfig".to_owned());
                updated.push(path.clone());
                replaced = true;
            }
            idx += 1;
            continue;
        }
        updated.push(argv[idx].clone());
        idx += 1;
    }
    if replaced {
        updated
    } else {
        insert_before_rom(&updated, &["--appendconfig".to_owned(), path])
    }
}

fn retroarch_config_lines(vals: &Map<String, Value>) -> Vec<String> {
    let mut lines = Vec::new();
    let mode = vals
        .get("display_mode")
        .and_then(Value::as_str)
        .unwrap_or("fullscreen");
    lines.push(format!(
        "video_fullscreen = \"{}\"",
        if mode == "windowed" { "false" } else { "true" }
    ));
    lines.push(format!(
        "video_windowed_fullscreen = \"{}\"",
        if mode == "borderless" {
            "true"
        } else {
            "false"
        }
    ));
    let run_ahead = vals.get("run_ahead").and_then(Value::as_i64).unwrap_or(0);
    lines.push(format!(
        "run_ahead_enabled = \"{}\"",
        if run_ahead > 0 { "true" } else { "false" }
    ));
    if run_ahead > 0 {
        lines.push(format!("run_ahead_frames = \"{run_ahead}\""));
    }
    let rewind = vals.get("rewind").and_then(Value::as_bool).unwrap_or(false);
    lines.push(format!(
        "rewind_enable = \"{}\"",
        if rewind { "true" } else { "false" }
    ));
    let upscale = vals
        .get("upscale")
        .and_then(Value::as_i64)
        .unwrap_or(1)
        .clamp(1, 4);
    lines.push(format!("video_scale = \"{upscale}\""));
    if let Some(effect) = vals
        .get("screen_effect")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty() && *s != "none")
    {
        if effect == "scanlines" || effect == "crt" {
            lines.push("video_shader_enable = \"true\"".to_owned());
        } else if effect == "smooth" {
            lines.push("video_smooth = \"true\"".to_owned());
        }
    }
    lines
}

/// Return RetroArch config lines when OpenBox manages RetroArch settings for `state`.
/// Returns an empty vector when RetroArch settings are unmanaged.
pub fn retroarch_managed_config_lines(state: &Value, platform: &str) -> Vec<String> {
    if !is_managed(state, "retroarch") {
        return Vec::new();
    }
    let vals = effective_values(state, "retroarch", platform);
    retroarch_config_lines(&vals)
}

pub fn apply_to_command(
    emulator_id: &str,
    platform: &str,
    argv: &[String],
    state: &Value,
    data_dir: &Path,
) -> (Vec<String>, Vec<String>) {
    let Ok(canonical) = canonical_emulator_id(emulator_id) else {
        return (argv.to_vec(), Vec::new());
    };
    let vals = effective_values(state, canonical, platform);
    let mut warnings = Vec::new();
    match canonical {
        "mame" => {
            let mut flags = Vec::new();
            let monitor = vals.get("monitor").and_then(Value::as_i64).unwrap_or(1);
            if monitor > 1 {
                #[cfg(windows)]
                {
                    flags.push("-screen".to_owned());
                    flags.push(format!("\\\\.\\DISPLAY{monitor}"));
                }
                #[cfg(not(windows))]
                {
                    flags.push("-screen".to_owned());
                    flags.push(format!("display{monitor}"));
                }
            }
            if vals
                .get("borderless")
                .and_then(Value::as_bool)
                .unwrap_or(false)
            {
                flags.push("-window".to_owned());
                flags.push("-maximize".to_owned());
            }
            if vals.get("screen_effect").and_then(Value::as_str) == Some("scanlines") {
                flags.push("-effect".to_owned());
                flags.push("scanlines".to_owned());
            }
            if vals
                .get("lightgun")
                .and_then(Value::as_bool)
                .unwrap_or(false)
            {
                flags.push("-lightgun".to_owned());
            }
            if vals
                .get("trackball")
                .and_then(Value::as_bool)
                .unwrap_or(false)
            {
                flags.push("-mouse".to_owned());
            }
            (insert_before_rom(argv, &flags), warnings)
        }
        "retroarch" => {
            let lines = retroarch_config_lines(&vals);
            let cfg_dir = data_dir.join("emulator-configs");
            let safe_plat: String = platform
                .chars()
                .map(|c| if c.is_ascii_alphanumeric() { c } else { '_' })
                .collect();
            let cfg_path = cfg_dir.join(format!(
                "retroarch-{}.cfg",
                if safe_plat.is_empty() {
                    "global"
                } else {
                    &safe_plat
                }
            ));
            match atomic_write_text(&cfg_path, &(lines.join("\n") + "\n"), 0o600) {
                Ok(_) => (set_single_appendconfig(argv, &cfg_path), warnings),
                Err(err) => {
                    warnings.push(format!("Could not write RetroArch config: {err}"));
                    (argv.to_vec(), warnings)
                }
            }
        }
        _ => (argv.to_vec(), warnings),
    }
}

fn first_non_empty_line(text: &str) -> String {
    text.lines()
        .map(str::trim)
        .find(|line| !line.is_empty())
        .unwrap_or("")
        .chars()
        .take(120)
        .collect()
}

fn parse_remote_version(text: &str) -> String {
    for line in text.lines() {
        let trimmed = line.trim();
        if let Some(prefix) = trimmed.get(..8)
            && prefix.eq_ignore_ascii_case("version:")
            && let Some(rest) = trimmed.get(8..)
        {
            return rest.trim().chars().take(120).collect();
        }
    }
    first_non_empty_line(text)
}

fn run_probe_capture(cmd: Command, timeout: Duration) -> (bool, String, String) {
    match openbox_platform::run_command_timeout(cmd, timeout, 64 * 1024) {
        Ok(out) => {
            let stdout = String::from_utf8_lossy(&out.stdout);
            let stderr = String::from_utf8_lossy(&out.stderr);
            let combined = format!("{stdout}{stderr}");
            if out.status.success() {
                (true, combined, String::new())
            } else {
                let err = first_non_empty_line(&stderr);
                (
                    false,
                    combined,
                    if err.is_empty() {
                        "probe failed".to_owned()
                    } else {
                        err
                    },
                )
            }
        }
        Err(err) => (false, String::new(), err.to_string()),
    }
}

/// Flatpak installation scopes for a probe, in order. The first entry omits the scope
/// flag so Flatpak inspects *both* installs: many distributions (SteamOS, Bazzite, Fedora,
/// Ubuntu software centres) install emulators system-wide, and a hardcoded `--user` then
/// reports them as missing.
const FLATPAK_PROBE_SCOPES: [&[&str]; 3] = [&[], &["--user"], &["--system"]];

/// Run `flatpak <sub>:<tail...>` once per installation scope until one succeeds.
fn probe_flatpak(
    flatpak: &str,
    head: &[&str],
    app_id: &str,
    timeout: Duration,
) -> (bool, String, String) {
    let mut last_err = String::new();
    for scope in FLATPAK_PROBE_SCOPES {
        let mut cmd = Command::new(flatpak);
        if let Some((sub, tail)) = head.split_first() {
            cmd.arg(sub);
            cmd.args(scope);
            cmd.args(tail);
        } else {
            cmd.args(scope);
        }
        cmd.arg(app_id);
        let (ok, text, err) = run_probe_capture(cmd, timeout);
        if ok {
            return (ok, text, err);
        }
        if !err.is_empty() {
            last_err = err;
        }
    }
    (false, String::new(), last_err)
}

pub fn version_probe(app_id: &str, native_exe: &str) -> Value {
    let key = format!("{app_id}:{native_exe}");
    {
        let cache = VERSION_CACHE.lock();
        if let Some((ts, val)) = cache.get(&key)
            && ts.elapsed() < VERSION_CACHE_TTL
        {
            return val.clone();
        }
    }
    let timeout = Duration::from_secs(5);
    let native_binary = if !native_exe.is_empty() {
        resolve_native_executable(native_exe)
    } else {
        None
    };
    let flatpak = which("flatpak");

    let mut version = String::new();
    let mut latest_version = String::new();
    let mut errors: Vec<String> = Vec::new();
    let mut flatpak_installed = false;

    if let Some(ref bin) = native_binary {
        let mut cmd = Command::new(bin);
        cmd.arg("--version");
        let (ok, text, err) = run_probe_capture(cmd, timeout);
        if ok {
            version = first_non_empty_line(&text);
        } else if !err.is_empty() {
            errors.push(err);
        }
    }

    if let Some(ref fp) = flatpak
        && !app_id.trim().is_empty()
    {
        let aid = app_id.trim();
        if native_binary.is_none() {
            let (ok, text, err) = probe_flatpak(
                &fp.to_string_lossy(),
                &["info", "--show-version"],
                aid,
                timeout,
            );
            flatpak_installed = ok;
            if ok {
                version = first_non_empty_line(&text);
            } else if !err.is_empty() {
                errors.push(err);
            }
        }
        let (ok, text, err) = probe_flatpak(
            &fp.to_string_lossy(),
            &["remote-info", "flathub"],
            aid,
            timeout * 2,
        );
        if ok {
            latest_version = parse_remote_version(&text);
        } else if !err.is_empty() {
            errors.push(err);
        }
    }

    let installed = native_binary.is_some() || flatpak_installed;
    let update_available = !version.is_empty()
        && !latest_version.is_empty()
        && version.trim() != latest_version.trim();
    let val = json!({
        "installed": installed,
        "native": native_binary.is_some(),
        "flatpak": flatpak_installed,
        "version": version,
        "latest_version": latest_version,
        "update_available": update_available,
        "error": errors.join("; "),
    });
    VERSION_CACHE
        .lock()
        .insert(key, (Instant::now(), val.clone()));
    val
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    #[test]
    fn attach_and_set_single_appendconfig_merge_cleanly() {
        let cfg = PathBuf::from("/data/resume_states/g1/openbox-session.cfg");
        assert_eq!(
            attach_appendconfig(
                &[
                    "retroarch".into(),
                    "--appendconfig".into(),
                    "/tmp/a.cfg".into(),
                    "/roms/game.sfc".into(),
                ],
                &cfg
            ),
            vec![
                "retroarch",
                "--appendconfig",
                "/tmp/a.cfg|/data/resume_states/g1/openbox-session.cfg",
                "/roms/game.sfc",
            ]
        );
        assert_eq!(
            attach_appendconfig(
                &[
                    "retroarch".into(),
                    "--appendconfig=/tmp/a.cfg".into(),
                    "/roms/game.sfc".into(),
                ],
                &cfg
            ),
            vec![
                "retroarch",
                "--appendconfig=/tmp/a.cfg|/data/resume_states/g1/openbox-session.cfg",
                "/roms/game.sfc",
            ]
        );
        assert_eq!(
            set_single_appendconfig(
                &[
                    "retroarch".into(),
                    "--appendconfig".into(),
                    "/tmp/a.cfg".into(),
                    "--appendconfig=/tmp/b.cfg".into(),
                    "/roms/game.sfc".into(),
                ],
                &cfg
            ),
            vec![
                "retroarch",
                "--appendconfig",
                "/data/resume_states/g1/openbox-session.cfg",
                "/roms/game.sfc",
            ]
        );
    }

    #[cfg(unix)]
    #[test]
    fn a_system_wide_flatpak_install_is_reported_as_installed() {
        // RH-141: `flatpak info --user` only sees per-user installs, so distributions that
        // ship emulators system-wide reported them as missing.
        use std::os::unix::fs::PermissionsExt;

        let dir = tempfile::tempdir().expect("temp dir");
        let fake = dir.path().join("flatpak");
        // Only the scope-less probe succeeds; `--user` fails like a system-only install.
        let script = concat!(
            "#!/bin/sh\n",
            "case \"$*\" in *--user*) echo 'error: not installed' >&2; exit 1;; esac\n",
            "case \"$*\" in *--show-version*) echo 1.19.0; exit 0;; esac\n",
            "echo version: 1.20.0\n",
        );
        std::fs::write(&fake, script).expect("write");
        std::fs::set_permissions(&fake, std::fs::Permissions::from_mode(0o755)).expect("chmod");

        let (ok, text, _) = probe_flatpak(
            &fake.to_string_lossy(),
            &["info", "--show-version"],
            "org.libretro.RetroArch",
            Duration::from_secs(10),
        );
        assert!(ok, "scope-less probe must be tried first and succeed");
        assert_eq!(text.trim(), "1.19.0");

        let (ok, text, _) = probe_flatpak(
            &fake.to_string_lossy(),
            &["remote-info", "flathub"],
            "org.libretro.RetroArch",
            Duration::from_secs(10),
        );
        assert!(ok);
        assert_eq!(parse_remote_version(&text), "1.20.0");
    }

    #[test]
    fn every_flatpak_probe_scope_is_tried() {
        assert_eq!(FLATPAK_PROBE_SCOPES.len(), 3);
        assert!(FLATPAK_PROBE_SCOPES[0].is_empty(), "both scopes first");
        assert_eq!(FLATPAK_PROBE_SCOPES[1], ["--user"]);
        assert_eq!(FLATPAK_PROBE_SCOPES[2], ["--system"]);
    }

    #[test]
    fn retroarch_managed_config_lines_respects_managed_flag() {
        let unmanaged = json!({
            "emulator_settings": {
                "retroarch": {"managed": false, "global": {"run_ahead": 2}}
            }
        });
        assert!(retroarch_managed_config_lines(&unmanaged, "SNES").is_empty());

        let managed = json!({
            "emulator_settings": {
                "retroarch": {
                    "managed": true,
                    "global": {"display_mode": "windowed", "run_ahead": 2, "rewind": true, "upscale": 3}
                }
            }
        });
        let lines = retroarch_managed_config_lines(&managed, "SNES");
        assert!(lines.iter().any(|l| l == "video_fullscreen = \"false\""));
        assert!(lines.iter().any(|l| l == "run_ahead_enabled = \"true\""));
        assert!(lines.iter().any(|l| l == "run_ahead_frames = \"2\""));
        assert!(lines.iter().any(|l| l == "rewind_enable = \"true\""));
        assert!(lines.iter().any(|l| l == "video_scale = \"3\""));
    }
}
