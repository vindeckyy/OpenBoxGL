//! Publish recent games for the native tray menu (`pkg/parity/parity_tray_recent.py`).

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};

use jiff::Timestamp;
use openbox_io::atomic_write_text;
use serde_json::{Map, Value};

pub const RECENT_LIMIT: usize = 8;

fn clean_name(val: &str) -> String {
    let joined = val
        .replace('\t', " ")
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ");
    let clipped: String = joined.chars().take(120).collect();
    if clipped.is_empty() {
        "Untitled".to_owned()
    } else {
        clipped
    }
}

/// Read a game id from `game_id` or `id`, accepting a string or a number.
///
/// Both the game index and the `last_played` pass used this lookup; only the history
/// pass read `game_id` as a string, so a game whose id is numeric was listed twice or
/// dropped (RH-187).
fn game_id_of(obj: &Map<String, Value>) -> String {
    obj.get("game_id")
        .or_else(|| obj.get("id"))
        .map(|v| match v {
            Value::String(s) => s.clone(),
            Value::Number(n) => n.to_string(),
            _ => String::new(),
        })
        .unwrap_or_default()
}

/// The instant an ISO `last_played` names, or `None` when it is not a timestamp.
fn parse_last_played(value: &str) -> Option<Timestamp> {
    let text = value.trim();
    if text.is_empty() {
        return None;
    }
    if let Ok(stamp) = text.parse::<Timestamp>() {
        return Some(stamp);
    }
    // A naive timestamp is what the Python side writes for a local play session.
    let civil = text.parse::<jiff::civil::DateTime>().ok()?;
    civil
        .to_zoned_datetime(jiff::tz::TimeZone::UTC)
        .ok()
        .map(|z| z.timestamp())
}

/// Strip the characters `native-host-recent` uses as delimiters.
///
/// The native host splits each line on one tab and reads line by line, so a `game_id`
/// carrying `\t`/`\r`/`\n` injected extra entries into the file (RH-187).
fn clean_gid(gid: &str) -> String {
    gid.chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect::<String>()
        .trim()
        .to_owned()
}

pub fn recent_games(state: &Value, limit: usize) -> Vec<(String, String)> {
    let mut entries: Vec<(String, String)> = Vec::new();
    // `limit == 0` used to append its first entry before checking the bound, returning
    // one game instead of none (RH-187); parity_tray_recent.py already returns early.
    if limit == 0 {
        return entries;
    }
    let mut seen: HashSet<String> = HashSet::new();
    let mut games: HashMap<String, &Map<String, Value>> = HashMap::new();
    if let Some(arr) = state.get("games").and_then(Value::as_array) {
        for g in arr {
            if let Some(obj) = g.as_object() {
                let id = game_id_of(obj);
                if !id.is_empty() {
                    games.insert(id, obj);
                }
            }
        }
    }
    if let Some(history) = state.get("history").and_then(Value::as_array) {
        for session in history.iter().rev() {
            let Some(sobj) = session.as_object() else {
                continue;
            };
            let gid = sobj
                .get("game_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            if gid.is_empty() || !seen.insert(gid.clone()) {
                continue;
            }
            let name = sobj
                .get("game")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .or_else(|| {
                    games
                        .get(&gid)
                        .and_then(|g| g.get("name"))
                        .and_then(Value::as_str)
                })
                .unwrap_or("");
            entries.push((clean_name(name), gid));
            if entries.len() >= limit {
                return entries;
            }
        }
    }
    let mut played: Vec<(Option<Timestamp>, String, String)> = Vec::new();
    for g in games.values() {
        let lp = g.get("last_played").and_then(Value::as_str).unwrap_or("");
        let gid = game_id_of(g);
        if !lp.is_empty() && !gid.is_empty() && !seen.contains(&gid) {
            let name = g.get("name").and_then(Value::as_str).unwrap_or("");
            played.push((parse_last_played(lp), gid, name.to_owned()));
        }
    }
    // Sort by the parsed instant, not the text: `+02:00` and `Z` spellings of the
    // same moment ordered wrongly (PP-250). An unparsable value sorts last.
    played.sort_by(|a, b| {
        b.0.is_some()
            .cmp(&a.0.is_some())
            .then_with(|| b.0.cmp(&a.0))
            .then_with(|| b.1.cmp(&a.1))
            .then_with(|| b.2.cmp(&a.2))
    });
    for (_, gid, name) in played {
        if !seen.insert(gid.clone()) {
            continue;
        }
        entries.push((clean_name(&name), gid));
        if entries.len() >= limit {
            break;
        }
    }
    entries
}

pub fn write_recent_games(
    data_parent: &Path,
    state: &Value,
    limit: usize,
) -> Result<PathBuf, String> {
    let path = data_parent.join("native-host-recent");
    let mut content = String::new();
    for (name, gid) in recent_games(state, limit) {
        content.push_str(&name);
        content.push('\t');
        content.push_str(&clean_gid(&gid));
        content.push('\n');
    }
    atomic_write_text(&path, &content, 0o600).map_err(|e| e.to_string())?;
    Ok(path)
}
