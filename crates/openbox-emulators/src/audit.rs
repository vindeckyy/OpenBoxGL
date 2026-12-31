//! Launch Audit (F1): run Launch Doctor across the whole library grouped by root cause.
//! Mirrors `pkg/parity/parity_launch_audit.py`.

use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};

use openbox_io::atomic_write_text;
use serde_json::{Map, Value, json};

use crate::defs::Adapter;
use crate::doctor::{ProbeCache, derive_status, run_preflight_checks};

pub const AUDIT_FILE_NAME: &str = "launch_audit.json";

fn audit_path(data_dir: &Path) -> PathBuf {
    data_dir.join("cache").join(AUDIT_FILE_NAME)
}

fn subject_of(check: &Value) -> String {
    let payload = check
        .get("fix_action")
        .and_then(|f| f.get("payload"))
        .and_then(Value::as_object);
    let Some(p) = payload else {
        return String::new();
    };
    for key in ["app_id", "core", "adapter_id", "extension"] {
        if let Some(s) = p.get(key).and_then(Value::as_str).filter(|s| !s.is_empty()) {
            return s.to_owned();
        }
    }
    String::new()
}

fn cause_payload(fix_action: Option<&Value>) -> Map<String, Value> {
    let Some(fix) = fix_action.and_then(Value::as_object) else {
        return Map::new();
    };
    let mut payload = fix
        .get("payload")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    let keep_path = fix.get("kind").and_then(Value::as_str) == Some("flatpak_grant");
    for key in ["path", "template", "name"] {
        if key == "path" && keep_path {
            continue;
        }
        payload.remove(key);
    }
    payload
}

fn group_key(check: &Value) -> String {
    let code = check.get("code").and_then(Value::as_str).unwrap_or("");
    let kind = check
        .get("fix_action")
        .and_then(|f| f.get("kind"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let mut key = format!("{code}|{kind}|{}", subject_of(check));
    if kind == "flatpak_grant"
        && let Some(path) = check
            .get("fix_action")
            .and_then(|f| f.get("payload"))
            .and_then(|p| p.get("path"))
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
    {
        key.push('|');
        key.push_str(path);
    }
    key
}

fn severity_rank(sev: &str) -> u8 {
    match sev {
        "error" => 0,
        "warning" => 1,
        "info" => 2,
        _ => 3,
    }
}

pub fn audit_library(
    games: &[Value],
    profiles: &Map<String, Value>,
    adapters: &[Adapter],
    data_dir: &Path,
    deep: bool,
) -> Value {
    let mut groups: HashMap<String, Value> = HashMap::new();
    let mut ready = 0usize;
    let mut warning = 0usize;
    let mut blocked = 0usize;
    // One probe cache for the whole pass: `flatpak info` /
    // `flatpak info --show-permissions` cost at most one spawn per distinct app id
    // instead of two per game, like Python's `ProbeCache` (RH-125).
    let mut probes = ProbeCache::new();
    let mut group_cause: HashMap<String, Map<String, Value>> = HashMap::new();

    for (idx, game) in games.iter().enumerate() {
        if !game.is_object() {
            continue;
        }
        let member = json!({
            "game_id": game.get("game_id").and_then(Value::as_str).unwrap_or(""),
            "index": idx,
            "name": game.get("name").and_then(Value::as_str).unwrap_or(""),
        });
        let (checks, _) =
            run_preflight_checks(game, profiles, adapters, data_dir, deep, &mut probes);
        match derive_status(&checks) {
            "blocked" => blocked += 1,
            "warning" => warning += 1,
            _ => ready += 1,
        }
        let mut seen = HashSet::new();
        for check in &checks {
            let key = group_key(check);
            if !seen.insert(key.clone()) {
                continue;
            }
            let cause = cause_payload(check.get("fix_action"));
            let stored_cause = group_cause
                .entry(key.clone())
                .or_insert_with(|| cause.clone());
            let entry = groups.entry(key.clone()).or_insert_with(|| {
                let fix = check.get("fix_action").and_then(Value::as_object).map(|f| {
                    let mut m = f.clone();
                    m.insert("payload".into(), Value::Object(cause.clone()));
                    Value::Object(m)
                });
                json!({
                    "key": key,
                    "code": check.get("code").and_then(Value::as_str).unwrap_or(""),
                    "subject": subject_of(check),
                    "severity": check.get("severity").and_then(Value::as_str).unwrap_or("info"),
                    "message": check.get("message").and_then(Value::as_str).unwrap_or(""),
                    "fix_action": fix,
                    "games": [],
                })
            });
            // A group's one button is only offered when the fix is the same for every
            // member. The first game's payload used to be applied to a heterogeneous
            // group, so acting on it fixed (or broke) the wrong games (RH-125).
            if *stored_cause != cause {
                entry["fix_action"] = Value::Null;
            }
            if let Some(arr) = entry.get_mut("games").and_then(Value::as_array_mut) {
                arr.push(member.clone());
            }
        }
    }

    let mut ordered: Vec<Value> = groups.into_values().collect();
    for g in &mut ordered {
        let cnt = g
            .get("games")
            .and_then(Value::as_array)
            .map(|a| a.len())
            .unwrap_or(0);
        g["count"] = Value::from(cnt);
    }
    ordered.sort_by(|a, b| {
        let sa = severity_rank(a["severity"].as_str().unwrap_or(""));
        let sb = severity_rank(b["severity"].as_str().unwrap_or(""));
        let ca = a["count"].as_u64().unwrap_or(0);
        let cb = b["count"].as_u64().unwrap_or(0);
        sa.cmp(&sb)
            .then_with(|| cb.cmp(&ca))
            .then_with(|| a["key"].as_str().cmp(&b["key"].as_str()))
    });

    json!({
        "computed_at": jiff::Timestamp::now().to_string(),
        "game_count": games.len(),
        "deep": deep,
        "totals": {"ready": ready, "warning": warning, "blocked": blocked},
        "groups": ordered,
        "failed": {"count": 0, "sample": []},
    })
}

pub fn load_audit(data_dir: &Path) -> Option<Value> {
    let text = fs::read_to_string(audit_path(data_dir)).ok()?;
    serde_json::from_str::<Value>(&text)
        .ok()
        .filter(Value::is_object)
}

pub fn store_audit(data_dir: &Path, report: &Value) -> Result<(), String> {
    let path = audit_path(data_dir);
    let text = serde_json::to_string_pretty(report).map_err(|e| e.to_string())?;
    atomic_write_text(&path, &text, 0o600)
        .map(|_| ())
        .map_err(|e| e.to_string())
}

pub fn public_summary(report: Option<&Value>, game_count: usize) -> Value {
    let Some(rep) = report else {
        return json!({"scanned": false});
    };
    let rep_count = rep.get("game_count").and_then(Value::as_u64).unwrap_or(0) as usize;
    let failed_count = rep
        .get("failed")
        .and_then(|f| f.get("count"))
        .and_then(Value::as_u64)
        .unwrap_or(0);
    let groups: Vec<Value> = rep
        .get("groups")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .map(|g| {
                    let mut m = Map::new();
                    for key in [
                        "key",
                        "code",
                        "subject",
                        "severity",
                        "message",
                        "count",
                        "fix_action",
                    ] {
                        m.insert(key.to_owned(), g.get(key).cloned().unwrap_or(Value::Null));
                    }
                    Value::Object(m)
                })
                .collect()
        })
        .unwrap_or_default();
    json!({
        "scanned": true,
        "computed_at": rep.get("computed_at").cloned().unwrap_or_else(|| json!("")),
        "game_count": rep_count,
        "stale": rep_count != game_count,
        "deep": rep.get("deep").and_then(Value::as_bool).unwrap_or(false),
        "totals": rep.get("totals").cloned().unwrap_or_else(|| json!({})),
        "failed": failed_count,
        "groups": groups,
    })
}

pub fn group_members(
    report: Option<&Value>,
    group_key: &str,
    offset: usize,
    limit: usize,
) -> Value {
    // Mirrors `group_members()` in pkg/parity/parity_launch_audit.py, including the
    // `"key"` field name -- the Rust port answered `"group"`, so clients reading the
    // documented shape got nothing (RH-181).
    let Some(games) = report
        .and_then(|r| r.get("groups"))
        .and_then(Value::as_array)
        .and_then(|arr| {
            arr.iter()
                .find(|g| g.get("key").and_then(Value::as_str) == Some(group_key))
        })
        .and_then(|g| g.get("games"))
        .and_then(Value::as_array)
    else {
        return json!({"key": group_key, "games": [], "total": 0, "offset": offset, "limit": limit});
    };
    let total = games.len();
    let start = offset.min(total);
    // `saturating_add`: a direct library caller may pass `usize::MAX` (the HTTP layer
    // clamps to 500), which overflowed `start + limit` (RH-181).
    let end = start.saturating_add(limit).min(total);
    json!({
        "key": group_key,
        "games": games[start..end],
        "total": total,
        "offset": offset,
        "limit": limit,
    })
}

pub fn readiness_statuses(report: Option<&Value>, game_count: usize) -> Map<String, Value> {
    let mut statuses = Map::new();
    let Some(rep) = report else {
        return statuses;
    };
    if rep.get("game_count").and_then(Value::as_u64).unwrap_or(0) as usize != game_count {
        return statuses;
    }
    let Some(groups) = rep.get("groups").and_then(Value::as_array) else {
        return statuses;
    };
    for g in groups {
        let sev = g.get("severity").and_then(Value::as_str).unwrap_or("");
        let st = match sev {
            "error" => "blocked",
            "warning" => "warning",
            _ => continue,
        };
        if let Some(members) = g.get("games").and_then(Value::as_array) {
            for m in members {
                if let Some(gid) = m
                    .get("game_id")
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty())
                    && statuses.get(gid).and_then(Value::as_str) != Some("blocked")
                {
                    statuses.insert(gid.to_owned(), Value::String(st.to_owned()));
                }
            }
        }
    }
    statuses
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn report(count: usize) -> Value {
        let games: Vec<Value> = (0..count)
            .map(|i| json!({"game_id": format!("g{i}")}))
            .collect();
        json!({"groups": [{"key": "missing-bios", "games": games}]})
    }

    /// RH-181: the members payload answered `"group"` where every other layer (and
    /// `parity_launch_audit.group_members`) answers `"key"`.
    #[test]
    fn group_members_uses_the_documented_key_field() {
        let out = group_members(Some(&report(3)), "missing-bios", 0, 50);
        assert_eq!(out["key"], json!("missing-bios"));
        assert_eq!(out["total"], json!(3));
        assert_eq!(out["games"].as_array().unwrap().len(), 3);
        assert!(out.get("group").is_none(), "{out}");

        // An unknown group keeps the same shape.
        let empty = group_members(Some(&report(3)), "nope", 0, 50);
        assert_eq!(empty["key"], json!("nope"));
        assert_eq!(empty["total"], json!(0));
        assert_eq!(empty["games"], json!([]));
    }

    /// RH-181: `start + limit` overflowed `usize` for a direct library caller.
    #[test]
    fn group_members_survives_an_unbounded_limit() {
        let out = group_members(Some(&report(4)), "missing-bios", 1, usize::MAX);
        assert_eq!(out["total"], json!(4));
        assert_eq!(out["games"].as_array().unwrap().len(), 3);
        let far = group_members(Some(&report(4)), "missing-bios", usize::MAX, usize::MAX);
        assert_eq!(far["games"], json!([]));
    }
}
