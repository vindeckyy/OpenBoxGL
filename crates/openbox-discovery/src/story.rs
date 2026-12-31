//! Per-game story — deterministic narrative timeline (`pkg/parity/parity_story.py`).

use std::collections::HashSet;

use jiff::Timestamp;
use jiff::civil::{Date, DateTime};
use openbox_imports::catalog::{normalize_manual_sessions, total_playtime_seconds};
use serde_json::{Value, json};

pub const MILESTONE_SECONDS: &[i64] =
    &[3600, 5 * 3600, 10 * 3600, 25 * 3600, 50 * 3600, 100 * 3600];

/// Progress values that mean "finished", lowercased. Compared case-insensitively
/// because imports write "completed", " Completed " and "Completed (100%)".
const COMPLETION_PROGRESS: [&str; 3] = ["beaten", "completed", "mastered"];

/// Sentences/annotations that may trail a completion word ("Completed (100%)",
/// "Beaten - NG+"). The completion state is the text before them.
const PROGRESS_ANNOTATION_SEPARATORS: [&str; 6] = ["(", "[", " -", "/", ":", "|"];

/// Case- and padding-insensitive completion key for a stored `progress` string.
fn progress_key(value: &str) -> String {
    let mut text = value.trim().to_lowercase();
    for separator in PROGRESS_ANNOTATION_SEPARATORS {
        if let Some((head, _)) = text.split_once(separator) {
            text = head.trim().to_owned();
        }
    }
    text
}

fn stamp(value: &str) -> (i64, String) {
    let trimmed = value.trim();
    if let Ok(ts) = trimmed.parse::<Timestamp>() {
        return (ts.as_second(), value.to_owned());
    }
    if let Ok(dt) = trimmed.replace(' ', "T").parse::<DateTime>()
        && let Ok(ts) = jiff::tz::TimeZone::UTC.to_timestamp(dt)
    {
        return (ts.as_second(), value.to_owned());
    }
    if let Some(prefix) = trimmed.get(..10)
        && let Ok(d) = prefix.parse::<Date>()
        && let Ok(ts) = jiff::tz::TimeZone::UTC.to_timestamp(d.at(0, 0, 0, 0))
    {
        return (ts.as_second(), value.to_owned());
    }
    (0, value.to_owned())
}

/// Non-negative finite seconds from a journal value; booleans and junk read as 0.
///
/// Journal rows are user-editable JSON and a negative `seconds` is not a
/// duration: it used to decrement the milestone `cumulative` (hiding marks) and
/// format as `-1.0h`. Clamp at the source, as `pkg/parity/parity_story.py` does.
fn num(v: Option<&Value>) -> f64 {
    match v {
        Some(Value::Number(n)) => n.as_f64().filter(|x| x.is_finite()).unwrap_or(0.0).max(0.0),
        _ => 0.0,
    }
}

fn format_hours(seconds: f64) -> String {
    let hours = seconds / 3600.0;
    if hours < 10.0 {
        format!("{hours:.1}h")
    } else {
        format!("{}h", hours.round() as i64)
    }
}

fn kind_order(kind: &str) -> usize {
    match kind {
        "added" => 0,
        "first_played" => 1,
        "session" => 2,
        "milestone" => 3,
        "progress" => 4,
        "moment" => 5,
        _ => 9,
    }
}

pub fn game_story(state: &Value, game: &Value) -> Value {
    let game_id = game.get("game_id").and_then(Value::as_str).unwrap_or("");
    let name = game
        .get("name")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .unwrap_or("Untitled");
    let mut events: Vec<Value> = Vec::new();

    let added_at = game.get("added_at").and_then(Value::as_str).unwrap_or("");
    if !added_at.is_empty() {
        events.push(json!({
            "kind": "added",
            "at": added_at,
            "title": "Added to library",
            "detail": game.get("source").and_then(Value::as_str).unwrap_or(""),
        }));
    }

    let mut sessions: Vec<&Value> = Vec::new();
    if let Some(history) = state.get("history").and_then(Value::as_array) {
        for row in history {
            if !row.is_object() {
                continue;
            }
            let row_id = row.get("game_id").and_then(Value::as_str).unwrap_or("");
            if !row_id.is_empty() && row_id != game_id {
                continue;
            }
            if row_id.is_empty() && row.get("game").and_then(Value::as_str).unwrap_or("") != name {
                continue;
            }
            sessions.push(row);
        }
    }

    let last_played = game
        .get("last_played")
        .and_then(Value::as_str)
        .unwrap_or("");

    // Manual playtime rows (F4c) live on the game record, not the journal. Fold
    // them into the session list so hand-entered playtime counts as sessions
    // and can cross milestones; an undated row falls back to last_played.
    let manual_rows: Vec<Value> = normalize_manual_sessions(game.get("manual_sessions"))
        .into_iter()
        .map(|row| {
            let date = row
                .get("date")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_owned();
            json!({
                "started": if date.is_empty() { last_played.to_owned() } else { date },
                "seconds": row.get("seconds").cloned().unwrap_or(json!(0)),
            })
        })
        .collect();
    let manual_seconds: f64 = manual_rows.iter().map(|row| num(row.get("seconds"))).sum();
    sessions.extend(manual_rows.iter());
    sessions.sort_by_key(|row| stamp(row.get("started").and_then(Value::as_str).unwrap_or("")));

    if let Some(&first) = sessions.first() {
        let f_secs = num(first.get("seconds"));
        events.push(json!({
            "kind": "first_played",
            "at": first.get("started").and_then(Value::as_str).unwrap_or(""),
            "title": "First played",
            "detail": if f_secs > 0.0 { format_hours(f_secs) } else { String::new() },
        }));
        if let Some(&longest) = sessions.iter().max_by(|a, b| {
            num(a.get("seconds"))
                .partial_cmp(&num(b.get("seconds")))
                .unwrap_or(std::cmp::Ordering::Equal)
        }) {
            let l_secs = num(longest.get("seconds"));
            if l_secs > 0.0 {
                events.push(json!({
                    "kind": "session",
                    "at": longest.get("started").and_then(Value::as_str).unwrap_or(""),
                    "title": "Longest session",
                    "detail": format_hours(l_secs),
                }));
            }
        }
    }

    // `total_playtime_seconds` is the canonical observed + manual sum. A raw
    // state record carries only `manual_sessions` (no derived
    // `manual_playtime_seconds`), so the folded session sum has to cover that
    // case too or hand-entered playtime reads as zero.
    let playtime = (total_playtime_seconds(game) as f64)
        .max(num(game.get("playtime_seconds")).max(0.0) + manual_seconds);

    // Milestones are point-in-time achievements; date them by the session that
    // crossed the mark when determinable, else by last_played. The journal pass
    // also runs for records whose `playtime_seconds` is zero, because manual
    // sessions can cross marks on their own.
    let mut cumulative = 0.0;
    let mut crossed: HashSet<i64> = HashSet::new();
    for &row in &sessions {
        cumulative += num(row.get("seconds"));
        for &mark in MILESTONE_SECONDS {
            if !crossed.contains(&mark) && cumulative >= mark as f64 {
                crossed.insert(mark);
                events.push(json!({
                    "kind": "milestone",
                    "at": row.get("started").and_then(Value::as_str).unwrap_or(""),
                    "title": format!("{}h played", mark / 3600),
                    "detail": "",
                }));
            }
        }
    }
    // Playtime recorded outside the journal (imports, stat edits) still earns
    // its milestones, dated at last_played.
    for &mark in MILESTONE_SECONDS {
        if !crossed.contains(&mark) && playtime >= mark as f64 {
            events.push(json!({
                "kind": "milestone",
                "at": last_played,
                "title": format!("{}h played", mark / 3600),
                "detail": "",
            }));
        }
    }

    let progress = game.get("progress").and_then(Value::as_str).unwrap_or("");
    let progress_text = progress.trim();
    let key = progress_key(progress_text);
    if COMPLETION_PROGRESS.contains(&key.as_str()) {
        // The completion date is the moment the game was finished; last_played
        // only stands in when the record never recorded one.
        let completed_at = game
            .get("completed_at")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let at = if completed_at.is_empty() {
            last_played
        } else {
            completed_at
        };
        events.push(json!({
            "kind": "progress",
            "at": at,
            "title": progress_text,
            "detail": "",
        }));
    }

    if let Some(moments) = game.get("moments").and_then(Value::as_array) {
        for item in moments {
            if !item.is_object() {
                continue;
            }
            let detail: String = item
                .get("note")
                .and_then(Value::as_str)
                .unwrap_or("")
                .chars()
                .take(200)
                .collect();
            events.push(json!({
                "kind": "moment",
                "at": item.get("created_at").and_then(Value::as_str).unwrap_or(""),
                "title": item.get("title").and_then(Value::as_str).filter(|s| !s.is_empty()).unwrap_or("Moment"),
                "detail": detail,
            }));
        }
    }

    events.sort_by_key(|ev| {
        (
            stamp(ev.get("at").and_then(Value::as_str).unwrap_or("")),
            kind_order(ev.get("kind").and_then(Value::as_str).unwrap_or("")),
        )
    });

    let moment_count = events
        .iter()
        .filter(|e| e.get("kind").and_then(Value::as_str) == Some("moment"))
        .count();

    json!({
        "game_id": game_id,
        "name": name,
        "platform": game.get("platform").and_then(Value::as_str).unwrap_or(""),
        "events": events,
        "totals": {
            "sessions": sessions.len(),
            "playtime_seconds": playtime as i64,
            "moments": moment_count,
            "progress": progress,
        },
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// `(kind, at, title)` triples, in the order the story emits them.
    fn events_of(story: &Value) -> Vec<(String, String, String)> {
        story["events"]
            .as_array()
            .expect("events")
            .iter()
            .map(|e| {
                (
                    e["kind"].as_str().unwrap_or("").to_owned(),
                    e["at"].as_str().unwrap_or("").to_owned(),
                    e["title"].as_str().unwrap_or("").to_owned(),
                )
            })
            .collect()
    }

    fn milestones(story: &Value) -> Vec<(String, String)> {
        events_of(story)
            .into_iter()
            .filter(|e| e.0 == "milestone")
            .map(|e| (e.1, e.2))
            .collect()
    }

    // PP-232: hand-entered playtime must count as playtime, sessions and
    // milestones. It used to read as 0s / 0 sessions / no milestones.
    #[test]
    fn manual_playtime_counts_as_playtime_sessions_and_milestones() {
        let state = json!({"history": []});
        let game = json!({
            "game_id": "m-1",
            "name": "Manual",
            "playtime_seconds": 0,
            "manual_playtime_seconds": 180000,
            "manual_sessions": [{"date": "2026-03-01", "seconds": 180000, "note": ""}],
            "last_played": "2026-04-01T10:00:00",
        });
        let story = game_story(&state, &game);
        assert_eq!(story["totals"]["playtime_seconds"], json!(180000));
        assert_eq!(story["totals"]["sessions"], json!(1));
        let marks = milestones(&story);
        // The manual row alone crosses every mark, dated at the row's own date.
        for label in [
            "1h played",
            "5h played",
            "10h played",
            "25h played",
            "50h played",
        ] {
            assert!(
                marks.iter().any(|m| m.1 == label && m.0 == "2026-03-01"),
                "missing {label} at the manual session's date: {marks:?}"
            );
        }
        assert!(!marks.iter().any(|m| m.1 == "100h played"));
    }

    // PP-232: a raw state record carries only `manual_sessions` — no derived
    // `manual_playtime_seconds` — so the folded rows must still supply the total.
    #[test]
    fn manual_sessions_alone_supply_the_playtime_total() {
        let state = json!({"history": []});
        let game = json!({
            "game_id": "m-1",
            "name": "Manual",
            "playtime_seconds": 0,
            "manual_sessions": [{"date": "2026-03-01", "seconds": 3600, "note": "imported"}],
        });
        let story = game_story(&state, &game);
        assert_eq!(story["totals"]["playtime_seconds"], json!(3600));
        assert_eq!(story["totals"]["sessions"], json!(1));
        assert_eq!(
            milestones(&story),
            vec![("2026-03-01".to_owned(), "1h played".to_owned())]
        );
    }

    // PP-232: the session crossing pass must run even when `playtime_seconds`
    // is 0 — journal sessions already crossed the mark.
    #[test]
    fn journal_milestones_do_not_need_playtime_seconds() {
        let state = json!({
            "history": [
                {"game_id": "j-1", "started": "2026-01-01T10:00:00", "seconds": 4000},
            ],
        });
        let game = json!({"game_id": "j-1", "name": "Journal", "playtime_seconds": 0});
        let story = game_story(&state, &game);
        assert_eq!(
            milestones(&story),
            vec![("2026-01-01T10:00:00".to_owned(), "1h played".to_owned())]
        );
    }

    // PP-232: progress matching is case-insensitive, tolerates import
    // annotations, and dates the event at `completed_at` rather than
    // `last_played`.
    #[test]
    fn progress_matching_is_case_insensitive_and_uses_completed_at() {
        for progress in [
            "Beaten",
            "beaten",
            " Completed ",
            "Completed (100%)",
            "Mastered - NG+",
        ] {
            let state = json!({"history": []});
            let game = json!({
                "game_id": "p-1",
                "name": "Progress",
                "progress": progress,
                "completed_at": "2026-02-02T10:00:00",
                "last_played": "2026-03-03T10:00:00",
            });
            let story = game_story(&state, &game);
            let progress_events: Vec<(String, String, String)> = events_of(&story)
                .into_iter()
                .filter(|e| e.0 == "progress")
                .collect();
            assert_eq!(
                progress_events,
                vec![(
                    "progress".to_owned(),
                    "2026-02-02T10:00:00".to_owned(),
                    progress.trim().to_owned(),
                )],
                "progress {progress:?} must produce one event at completed_at"
            );
        }

        // Unfinished states stay silent, and last_played still stands in when
        // no completion date was recorded.
        let state = json!({"history": []});
        let playing = json!({
            "game_id": "p-2", "name": "Playing", "progress": "Playing",
            "last_played": "2026-03-03T10:00:00",
        });
        assert!(
            events_of(&game_story(&state, &playing))
                .iter()
                .all(|e| e.0 != "progress")
        );
        let abandoned = json!({"game_id": "p-3", "name": "Abandoned", "progress": "Abandoned"});
        assert!(
            events_of(&game_story(&state, &abandoned))
                .iter()
                .all(|e| e.0 != "progress")
        );
        let undated = json!({
            "game_id": "p-4", "name": "Undated", "progress": "Beaten",
            "last_played": "2026-03-03T10:00:00",
        });
        assert_eq!(
            events_of(&game_story(&state, &undated))
                .into_iter()
                .find(|e| e.0 == "progress"),
            Some((
                "progress".to_owned(),
                "2026-03-03T10:00:00".to_owned(),
                "Beaten".to_owned(),
            ))
        );
    }

    // PP-276: a negative journal duration is not playtime. It used to decrement
    // the milestone running total (hiding marks) and could print as `-1.0h`.
    #[test]
    fn negative_session_seconds_are_clamped() {
        let state = json!({
            "history": [
                {"game_id": "n-1", "started": "2026-01-01T20:00:00", "seconds": -3600},
                {"game_id": "n-1", "started": "2026-01-02T20:00:00", "seconds": 3600},
            ],
            "games": [{"game_id": "n-1", "name": "Clamp", "platform": "SNES"}],
        });
        let story = game_story(&state, &state["games"][0]);
        let events = events_of(&story);
        let first_played = events
            .iter()
            .find(|e| e.0 == "first_played")
            .expect("first_played");
        assert_eq!(first_played.2, "First played");
        // A negative row is zero seconds: it cannot format as a negative hour.
        let detail = story["events"]
            .as_array()
            .expect("events")
            .iter()
            .find(|e| e["kind"] == json!("first_played"))
            .and_then(|e| e["detail"].as_str().map(ToOwned::to_owned))
            .unwrap_or_default();
        assert_eq!(detail, "", "a negative session must not print hours");
        // The 1h mark is crossed by the positive row, at that row's timestamp.
        assert_eq!(
            milestones(&story),
            vec![("2026-01-02T20:00:00".to_owned(), "1h played".to_owned())]
        );
        // The journal is not the game's stored playtime; it only earns marks.
        assert_eq!(story["totals"]["playtime_seconds"], json!(0));
        assert_eq!(story["totals"]["sessions"], json!(2));
    }
}
