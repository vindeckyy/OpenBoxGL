//! Discovery Center lists and richer related-game scoring (`pkg/parity/parity_discovery.py`).

use std::collections::HashSet;
use std::sync::LazyLock;
use std::time::{Duration, Instant};

use jiff::Timestamp;
use parking_lot::Mutex;
use rand::seq::SliceRandom;
use regex::Regex;
use serde_json::{Value, json};

static WORD_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\w+").expect("valid word regex"));

/// Fields every discovery list reads. A change to any of them changes the lists.
const DISCOVERY_FIELDS: &[&str] = &[
    "game_id",
    "name",
    "sort_title",
    "rating",
    "favorite",
    "hidden",
    "play_count",
    "playtime_seconds",
    "last_played",
    "progress",
    "has_achievements",
    "achievement_sources",
    "ra_progress_pct",
    "added_at",
    "genre",
    "series",
    "collection",
    "developer",
    "platform",
    "publisher",
];

type DiscoverySig = (usize, Vec<String>, usize);

/// Everything the lists read, for every game, plus the limit.
///
/// Sampling three games (first, middle, last) on three fields was cheap but
/// wrong: a change to `hidden`, `play_count`, `playtime_seconds`, `last_played`,
/// `progress`, `has_achievements`, `added_at`, ... -- or to any game that was not
/// one of the three probes -- left a stale result cached for the whole TTL. Only
/// an explicit `clear_discovery_cache()` could recover.
fn discovery_signature(games: &[Value], limit: usize) -> DiscoverySig {
    let rows: Vec<String> = games
        .iter()
        .map(|game| {
            let mut parts = Vec::with_capacity(DISCOVERY_FIELDS.len());
            for field in DISCOVERY_FIELDS {
                parts.push(match game.get(*field) {
                    None => String::new(),
                    Some(value) => value.to_string(),
                });
            }
            parts.join("\u{1f}")
        })
        .collect();
    (games.len(), rows, limit)
}

struct DiscoveryCache {
    at: Option<Instant>,
    signature: Option<DiscoverySig>,
    result: Option<Value>,
}

static DISCOVERY_CACHE: LazyLock<Mutex<DiscoveryCache>> = LazyLock::new(|| {
    Mutex::new(DiscoveryCache {
        at: None,
        signature: None,
        result: None,
    })
});

const DISCOVERY_TTL: Duration = Duration::from_secs(30);

pub fn clear_discovery_cache() {
    let mut cache = DISCOVERY_CACHE.lock();
    cache.at = None;
    cache.signature = None;
    cache.result = None;
}

fn val_str(v: Option<&Value>) -> String {
    match v {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(s)) => s.clone(),
        Some(Value::Number(n)) => n.to_string(),
        Some(Value::Bool(b)) => {
            if *b {
                "True".to_owned()
            } else {
                "False".to_owned()
            }
        }
        Some(other) => other.to_string(),
    }
}

fn number(v: Option<&Value>) -> f64 {
    // `"NaN"`/`"inf"` parse successfully as `f64`, but they poison every
    // comparison downstream (`partial_cmp` becomes non-transitive, which is
    // undefined behaviour for `sort_by` and trips Rust's `driftsort` panic
    // guard). Treat them like a missing value (RH-161).
    let parsed = match v {
        Some(Value::Number(n)) => n.as_f64().unwrap_or(0.0),
        Some(Value::String(s)) => s.trim().parse::<f64>().unwrap_or(0.0),
        _ => 0.0,
    };
    if parsed.is_finite() { parsed } else { 0.0 }
}

pub fn item_rating(game: &Value) -> f64 {
    number(game.get("rating"))
}

fn has_any_achievements(game: &Value) -> bool {
    if game
        .get("has_achievements")
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        return true;
    }
    game.get("achievement_sources")
        .and_then(Value::as_object)
        .is_some_and(|sources| {
            sources.values().any(|entry| {
                entry.as_object().is_some_and(|e| {
                    e.get("total").and_then(Value::as_i64).unwrap_or(0) > 0
                        || e.get("earned").and_then(Value::as_i64).unwrap_or(0) > 0
                })
            })
        })
}

fn now_iso_seconds() -> String {
    let now = Timestamp::now();
    let dt = jiff::tz::TimeZone::system().to_datetime(now);
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}",
        dt.year(),
        dt.month(),
        dt.day(),
        dt.hour(),
        dt.minute(),
        dt.second()
    )
}

pub fn discovery_lists(games: &[Value], limit: usize) -> Value {
    let sig = discovery_signature(games, limit);
    let now = Instant::now();
    {
        let cache = DISCOVERY_CACHE.lock();
        if cache.signature.as_ref() == Some(&sig)
            && cache
                .at
                .is_some_and(|t| now.saturating_duration_since(t) < DISCOVERY_TTL)
            && let Some(res) = &cache.result
        {
            return res.clone();
        }
    }
    let res = discovery_lists_uncached(games, limit);
    let mut cache = DISCOVERY_CACHE.lock();
    cache.at = Some(now);
    cache.signature = Some(sig);
    cache.result = Some(res.clone());
    res
}

fn discovery_lists_uncached(games: &[Value], limit: usize) -> Value {
    let visible: Vec<(usize, &Value)> = games
        .iter()
        .enumerate()
        .filter(|(_, g)| !g.get("hidden").and_then(Value::as_bool).unwrap_or(false))
        .collect();

    let take = |rows: &[(usize, &Value)]| -> Vec<usize> {
        rows.iter().take(limit).map(|(idx, _)| *idx).collect()
    };

    let mut recently_added = visible.clone();
    recently_added.sort_by_key(|a| std::cmp::Reverse(val_str(a.1.get("added_at"))));

    let never_played: Vec<(usize, &Value)> = visible
        .iter()
        .copied()
        .filter(|(_, g)| g.get("play_count").and_then(Value::as_i64).unwrap_or(0) == 0)
        .collect();

    let mut short_sessions: Vec<(usize, &Value)> = visible
        .iter()
        .copied()
        .filter(|(_, g)| {
            g.get("playtime_seconds")
                .and_then(Value::as_i64)
                .unwrap_or(0)
                > 0
        })
        .collect();
    short_sessions.sort_by_key(|(_, g)| {
        g.get("playtime_seconds")
            .and_then(Value::as_i64)
            .unwrap_or(0)
    });

    let mut highly_rated: Vec<(usize, &Value)> = visible
        .iter()
        .copied()
        .filter(|(_, g)| item_rating(g) >= 4.0)
        .collect();
    // `total_cmp` is a total order even if a rating slipped through as a
    // non-finite float, so this can never trip the sort panic guard (RH-161).
    highly_rated.sort_by(|a, b| item_rating(b.1).total_cmp(&item_rating(a.1)));

    let mut continue_playing: Vec<(usize, &Value)> = visible
        .iter()
        .copied()
        .filter(|(_, g)| {
            g.get("progress").and_then(Value::as_str) == Some("Playing")
                || !val_str(g.get("last_played")).is_empty()
        })
        .collect();
    continue_playing.sort_by_key(|a| std::cmp::Reverse(val_str(a.1.get("last_played"))));

    let mut achievements: Vec<(usize, &Value)> = visible
        .iter()
        .copied()
        .filter(|(_, g)| has_any_achievements(g))
        .collect();
    achievements.sort_by(|a, b| {
        // `total_cmp` keeps the comparator a total order for any float input
        // (RH-161); the name tie-break keeps the result deterministic.
        number(b.1.get("ra_progress_pct"))
            .total_cmp(&number(a.1.get("ra_progress_pct")))
            .then_with(|| {
                val_str(a.1.get("name"))
                    .to_lowercase()
                    .cmp(&val_str(b.1.get("name")).to_lowercase())
            })
    });

    let mut random_pool = visible;
    let mut rng = rand::thread_rng();
    random_pool.shuffle(&mut rng);

    json!({
        "recently_added": take(&recently_added),
        "never_played": take(&never_played),
        "short_sessions": take(&short_sessions),
        "highly_rated": take(&highly_rated),
        "continue_playing": take(&continue_playing),
        "achievements": take(&achievements),
        "random_picks": take(&random_pool),
        "generated_at": now_iso_seconds(),
    })
}

/// A trimmed, lowercased text value for cross-game field comparison (PP-244).
fn norm_field(value: Option<&Value>) -> String {
    val_str(value).trim().to_lowercase()
}

pub fn related_with_reasons(games: &[Value], selected: usize, limit: usize) -> Vec<Value> {
    let Some(base) = games.get(selected) else {
        return Vec::new();
    };
    let base_genre_str = val_str(base.get("genre")).to_lowercase();
    let base_genres: HashSet<&str> = WORD_RE
        .find_iter(&base_genre_str)
        .map(|m| m.as_str())
        .collect();
    // Compare case-insensitively and stripped, like `genre`: "SEGA" and "Sega "
    // never shared a reason while `genre` did (PP-244).
    let base_series = norm_field(base.get("series"));
    let base_collection = norm_field(base.get("collection"));
    let base_dev = norm_field(base.get("developer"));
    let base_plat = norm_field(base.get("platform"));
    let base_pub = norm_field(base.get("publisher"));

    let mut ranked: Vec<(i64, String, usize, Vec<&'static str>, i64)> = Vec::new();
    for (index, game) in games.iter().enumerate() {
        if index == selected || game.get("hidden").and_then(Value::as_bool).unwrap_or(false) {
            continue;
        }
        let mut reasons: Vec<&'static str> = Vec::new();
        let mut score: i64 = 0;
        let g_genre_str = val_str(game.get("genre")).to_lowercase();
        let g_genres: HashSet<&str> = WORD_RE
            .find_iter(&g_genre_str)
            .map(|m| m.as_str())
            .collect();
        let shared = base_genres.intersection(&g_genres).count() as i64;
        if shared > 0 {
            score += 2 * shared;
            reasons.push("shared genre");
        }
        if !base_series.is_empty() && base_series == norm_field(game.get("series")) {
            score += 8;
            reasons.push("same series");
        }
        if !base_collection.is_empty() && base_collection == norm_field(game.get("collection")) {
            score += 5;
            reasons.push("same collection");
        }
        if !base_dev.is_empty() && base_dev == norm_field(game.get("developer")) {
            score += 3;
            reasons.push("same developer");
        }
        if !base_plat.is_empty() && base_plat == norm_field(game.get("platform")) {
            score += 2;
            reasons.push("same platform");
        }
        if !base_pub.is_empty() && base_pub == norm_field(game.get("publisher")) {
            score += 1;
            reasons.push("same publisher");
        }
        if score > 0 {
            let sort_name = game
                .get("sort_title")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .or_else(|| game.get("name").and_then(Value::as_str))
                .unwrap_or("")
                .to_lowercase();
            ranked.push((-score, sort_name, index, reasons, score));
        }
    }
    ranked.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
    ranked
        .into_iter()
        .take(limit)
        .map(|(_, _, id, reasons, score)| json!({"id": id, "score": score, "reasons": reasons}))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_cache_invalidates_on_a_field_the_old_sample_ignored() {
        // PP-166: the signature sampled three games on (game_id, rating, favorite),
        // so hiding a non-sampled game served a stale list for the whole TTL.
        clear_discovery_cache();
        let mut games: Vec<Value> = (0..5)
            .map(|index| {
                json!({
                    "game_id": index.to_string(),
                    "name": format!("Game {index}"),
                    "rating": 5,
                    "favorite": false,
                    "added_at": format!("2024-01-0{}T00:00:00", index + 1),
                })
            })
            .collect();
        let first = discovery_lists(&games, 12);
        games[2]["hidden"] = json!(true);
        let second = discovery_lists(&games, 12);
        assert_ne!(first["recently_added"], second["recently_added"]);
        clear_discovery_cache();
    }

    #[test]
    fn an_unchanged_library_reuses_the_cached_lists() {
        clear_discovery_cache();
        let games = vec![json!({"game_id": "1", "name": "One", "rating": 5})];
        let first = discovery_lists(&games, 12);
        let second = discovery_lists(&games, 12);
        assert_eq!(first["recently_added"], second["recently_added"]);
        clear_discovery_cache();
    }
}
