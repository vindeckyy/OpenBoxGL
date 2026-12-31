//! Phase 8 Discovery, Query Grammar, Game DNA, Insights, Radio, Picker,
//! Constellation, Party, Story, Trophies, Player's Log, Backlog Itinerary, & Premium.

pub mod collections;
pub mod constellation;
pub mod discovery;
pub mod dna;
pub mod filter_presets;
pub mod insights;
pub mod itinerary;
pub mod party;
pub mod picker;
pub mod playerlog;
pub mod premium;
pub mod query;
pub mod radio;
pub mod story;
pub mod trophies;

#[cfg(test)]
mod tests {
    use std::path::PathBuf;

    use jiff::civil::Date;
    use serde_json::{Map, Value, json};

    use super::*;

    #[test]
    fn query_grammar_matches_golden_vectors_exactly() {
        let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let golden_path = manifest_dir
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .join("tests/golden/query_grammar.json");
        let raw = std::fs::read_to_string(&golden_path).expect("golden query_grammar.json");
        let golden: Value = serde_json::from_str(&raw).expect("valid golden json");
        let cases = golden["cases"].as_array().expect("cases array");
        assert!(!cases.is_empty());
        for case in cases {
            let q = case["query"].as_str().expect("query str");
            let expected = &case["parsed"];
            let actual = query::parse_query(q, None);
            assert_eq!(
                actual, *expected,
                "Query grammar mismatch for query: {q:?}\nactual:   {actual}\nexpected: {expected}"
            );
        }
    }

    #[test]
    fn dna_index_bm25_and_similarity_search() {
        let games = vec![
            json!({
                "game_id": "g1",
                "name": "Stardew Valley",
                "genre": "Farming, Simulation",
                "description": "Cozy relaxing farming life sim in a peaceful valley with crops and fishing.",
                "tags": ["cozy", "farming"],
                "user_rating": 5,
                "progress": "",
                "time_to_beat_hours": 50.0,
            }),
            json!({
                "game_id": "g2",
                "name": "Dark Souls",
                "genre": "Action RPG",
                "description": "Punishing difficult dark fantasy boss fights and stamina combat.",
                "tags": ["soulslike", "dark"],
                "user_rating": 4,
                "progress": "Beaten",
            }),
            json!({
                "game_id": "g3",
                "name": "Animal Crossing",
                "genre": "Life Sim",
                "description": "Peaceful gentle wholesome village life with fishing and charming neighbors.",
                "tags": ["cozy", "wholesome"],
            }),
        ];
        let mut idx = dna::rebuild_index(&games, "en", None);
        assert_eq!(idx["format"], json!(1));
        assert_eq!(idx["lexicon_version"], json!(3));
        assert_eq!(idx["doc_count"], json!(3));

        let res = dna::parse_dna_query("cozy farming", &games, &idx, "en", 10);
        assert_eq!(res["branch"], json!("bm25"));
        let top_id = res["results"][0]["game_id"].as_str().unwrap();
        assert_eq!(top_id, "g1");

        let sim = dna::parse_dna_query("games like Stardew Valley", &games, &idx, "en", 10);
        assert_eq!(sim["branch"], json!("similarity"));
        assert_eq!(sim["anchor"]["game_id"], json!("g1"));
        assert!(
            sim["results"]
                .as_array()
                .unwrap()
                .iter()
                .all(|r| r["game_id"] != json!("g1"))
        );

        dna::note_game_removed(&mut idx, "g2");
        assert_eq!(idx["doc_count"], json!(2));
    }

    #[test]
    fn playerlog_capsules_redaction_and_milestones() {
        let mut state = json!({
            "games": [
                {"game_id": "g1", "name": "Chrono Trigger", "platform": "SNES", "playtime_seconds": 40000, "progress": "Beaten", "added_at": "2024-01-10T10:00:00Z"},
            ],
            "history": [
                {"game_id": "g1", "started": "2024-02-01T10:00:00Z", "seconds": 40000},
            ],
        });
        let today = Date::constant(2026, 6, 1);
        let mut req = Map::new();
        req.insert("body".into(), json!("Secret future note"));
        req.insert("unlock_at".into(), json!("2026-12-25"));
        req.insert("game_id".into(), json!("g1"));
        let created = playerlog::create_capsule(&mut state, &req, Some(today), None).unwrap();
        assert_eq!(created["locked"], json!(true));
        assert!(
            created.get("body").is_none(),
            "locked capsule MUST omit body"
        );

        let cid = created["id"].as_str().unwrap().to_owned();
        let early = playerlog::open_capsule(&mut state, &cid, Some(today), None);
        assert!(early.is_err());

        let opened =
            playerlog::open_capsule(&mut state, &cid, Some(Date::constant(2026, 12, 25)), None)
                .unwrap();
        assert_eq!(opened["locked"], json!(false));
        assert_eq!(opened["body"], json!("Secret future note"));

        let ms = playerlog::compute_milestones(&state, None, Some(today), Some(50));
        assert!(ms["counts"]["unlocked"].as_u64().unwrap() >= 3);
    }

    #[test]
    fn itinerary_build_live_projection_and_replan() {
        let mut state = json!({
            "games": [
                {"game_id": "g1", "name": "Portal", "platform": "PC", "time_to_beat_hours": 3.0, "playtime_seconds": 0},
                {"game_id": "g2", "name": "Hades", "platform": "PC", "time_to_beat_hours": 20.0, "playtime_seconds": 3600},
            ],
            "history": [],
            "settings": {},
        });
        let plan = itinerary::build_itinerary(&state, 30, 60, "quick-wins", None, None, None, None)
            .unwrap();
        assert_eq!(plan["entries"][0]["game_id"], json!("g1"));
        state["itinerary"] = plan;
        let live = itinerary::project_live_itinerary(&state, None);
        assert_eq!(live["plan"]["entries"][0]["live_status"], json!("on_track"));

        // Complete g1, replan should pin g1 as done
        state["games"][0]["progress"] = json!("Beaten");
        let replanned = itinerary::replan_itinerary(&mut state, &Map::new(), None, None).unwrap();
        assert_eq!(replanned["plan"]["done_count"], json!(1));
    }

    #[test]
    fn insights_constellation_picker_radio_party_story_trophies() {
        let state = json!({
            "games": [
                {"game_id": "g1", "id": 0, "name": "Super Metroid", "platform": "SNES", "genre": "Action, Adventure", "year": "1994", "rating": 5.0, "playtime_seconds": 7200, "play_count": 3, "favorite": true, "max_players": 2, "progress": "Beaten", "has_cover": true, "added_at": "2025-01-01T00:00:00Z"},
                {"game_id": "g2", "id": 1, "name": "Chrono Trigger", "platform": "SNES", "genre": "RPG", "year": "1995", "rating": 4.8, "playtime_seconds": 1800, "play_count": 1, "max_players": 2, "added_at": "2025-01-02T00:00:00Z"},
            ],
            "history": [
                {"game_id": "g1", "started": "2026-01-01T02:00:00", "seconds": 3600},
                {"game_id": "g2", "started": "2026-01-02T14:00:00", "seconds": 1800},
            ],
        });
        let sum = insights::summarize(&state, Some(Date::constant(2026, 1, 10)), 30);
        assert_eq!(sum["totals"]["games"], json!(2));
        assert_eq!(sum["streak"]["longest"], json!(2));

        let g = constellation::build_graph(
            state["games"].as_array().unwrap(),
            state["history"].as_array().unwrap(),
            None,
            50,
        );
        assert_eq!(g["nodes"].as_array().unwrap().len(), 2);
        assert!(!g["edges"].as_array().unwrap().is_empty());

        let picks = picker::pick_games(
            state["games"].as_array().unwrap(),
            state["history"].as_array().unwrap(),
            &picker::PickerCriteria::default(),
        );
        assert!(!picks.is_empty());

        let pq = party::build_party_queue(state["games"].as_array().unwrap(), 2, 0, 10, Some(42));
        assert_eq!(pq.len(), 2);

        let st = story::game_story(&state, &state["games"][0]);
        assert!(!st["events"].as_array().unwrap().is_empty());

        let tc = trophies::trophy_case(&state);
        assert_eq!(tc["total"], json!(12));
        assert!(tc["earned"].as_u64().unwrap() >= 2); // first_launch + night_owl
    }

    #[test]
    fn utf8_multibyte_dates_do_not_panic_discovery_parsers() {
        let state = json!({
            "games": [
                {"game_id": "g1", "name": "Test", "date_added": "2026–01–01", "last_played": "неизвестная дата"},
            ],
            "history": [
                {"game_id": "g1", "started": "2026年01月01日", "seconds": 60},
            ],
        });
        let sum = insights::summarize(&state, Some(Date::constant(2026, 1, 10)), 30);
        assert_eq!(sum["totals"]["games"], json!(1));
        let tc = trophies::trophy_case(&state);
        assert_eq!(tc["total"], json!(12));
    }

    // ── RH-159: hyphenated CONCEPTS keys must be reachable ──────────────────
    #[test]
    fn dna_concept_expansion_reaches_hyphenated_keys() {
        // `tokenize` splits on `-`, so "open-world" arrives as ["open", "world"].
        let terms = dna::tokenize("open world", "en");
        assert_eq!(terms, vec!["open".to_owned(), "world".to_owned()]);
        let (extra, chips) = dna::expand_concepts(&terms, "en");
        assert!(
            chips.iter().any(|c| c.starts_with("open-world")),
            "hyphenated concept key must be looked up as a bigram: {chips:?}"
        );
        // Expansion targets are hyphenated too; they must land on index tokens.
        assert!(
            extra.keys().all(|k| !k.contains('-')),
            "expansion weights must be tokenised: {:?}",
            extra.keys()
        );
        assert!(!extra.is_empty());
    }

    // ── RH-158: taste boost applies before truncation, ttb stays finite ─────
    #[test]
    fn dna_taste_boost_precedes_limit_and_ttb_rejects_non_finite() {
        let mut games = Vec::new();
        for i in 0..6 {
            games.push(json!({
                "game_id": format!("g{i}"),
                "name": format!("Cozy Farm {i}"),
                "description": "cozy farming valley",
                "user_rating": 0,
            }));
        }
        // The lowest-ranked document is the only one the user rated, so it must
        // be boosted *before* `limit` drops it.
        games.push(json!({
            "game_id": "loved",
            "name": "Cozy Farm Loved",
            "description": "cozy farming valley",
            "user_rating": 5,
            "progress": "Unplayed",
            "time_to_beat_hours": "NaN",
        }));
        let idx = dna::rebuild_index(&games, "en", None);
        let res = dna::parse_dna_query("cozy farming", &games, &idx, "en", 1);
        let results = res["results"].as_array().unwrap();
        assert_eq!(results.len(), 1);
        assert_eq!(results[0]["game_id"], json!("loved"));
        let why = results[0]["why"].as_array().unwrap();
        assert!(
            !why.iter().any(|c| c.as_str().unwrap_or("").contains("NaN")),
            "NaN time-to-beat must not render a chip: {why:?}"
        );

        // Results must be returned in non-increasing score order.
        let res = dna::parse_dna_query("cozy farming", &games, &idx, "en", 10);
        let scores: Vec<f64> = res["results"]
            .as_array()
            .unwrap()
            .iter()
            .map(|r| r["score"].as_f64().unwrap())
            .collect();
        assert!(
            scores.windows(2).all(|w| w[0] >= w[1]),
            "results must be sorted by boosted score: {scores:?}"
        );
    }

    // ── RH-161: non-finite floats must not poison ranking ───────────────────
    #[test]
    fn discovery_and_radio_ignore_non_finite_float_strings() {
        let games = vec![
            json!({"game_id": "g1", "name": "A", "rating": "NaN", "ra_progress_pct": "NaN",
                   "has_achievements": true}),
            json!({"game_id": "g2", "name": "B", "rating": "inf", "ra_progress_pct": "inf",
                   "has_achievements": true}),
            json!({"game_id": "g3", "name": "C", "rating": 4, "ra_progress_pct": 50,
                   "has_achievements": true}),
        ];
        // A non-finite rating must read as 0, not as ">= 4.0 rated".
        assert_eq!(discovery::item_rating(&games[0]), 0.0);
        assert_eq!(discovery::item_rating(&games[1]), 0.0);

        let lists = discovery::discovery_lists(&games, 8);
        assert!(lists.is_object());

        let mut radio_state = json!({
            "games": games.clone(),
            "history": [{"game_id": "g3", "started": "2026-02-01T20:00:00", "seconds": "inf"}],
        });
        let payload = radio::radio_payload(&mut radio_state, None, true);
        assert!(
            payload.is_object(),
            "radio must survive a non-finite session"
        );
    }

    // ── RH-162: rating filters reject nan/inf ───────────────────────────────
    #[test]
    fn query_grammar_rejects_non_finite_rating_filters() {
        for q in ["rating:nan", "rating:inf", "myrating:nan", "myrating:inf"] {
            let parsed = query::parse_query(q, None);
            let clauses = parsed["clauses"].as_array().cloned().unwrap_or_default();
            let leaked = clauses.iter().any(|c| {
                matches!(
                    c.get("kind").and_then(Value::as_str),
                    Some("rating_min" | "user_rating_min")
                )
            });
            assert!(!leaked, "{q} must not produce a rating clause: {parsed}");
        }
    }

    // ── RH-171: wrapped summary ranks by in-year playtime, counts games ─────
    #[test]
    fn wrapped_summary_counts_new_games_once_and_ranks_by_year_playtime() {
        let state = json!({
            "games": [
                {"game_id": "legacy", "name": "Legacy Epic", "playtime_seconds": 1_800_000,
                 "added_at": "2020-01-01T00:00:00", "platform": "PC", "genre": "RPG"},
                {"game_id": "fresh", "name": "Fresh Indie", "playtime_seconds": 600,
                 "added_at": "2026-03-01T00:00:00", "platform": "Switch", "genre": "Puzzle"},
            ],
            "history": [
                {"game_id": "legacy", "started": "2026-01-02T20:00:00", "seconds": 60},
                {"game_id": "fresh", "started": "2026-03-02T20:00:00", "seconds": 3600},
                {"game_id": "fresh", "started": "2026-03-03T20:00:00", "seconds": 3600},
            ],
        });
        let summary = insights::wrapped_summary(&state, 2026);
        // Two sessions, one newly added game.
        assert_eq!(summary["totals"]["new_games"], json!(1));
        assert_eq!(summary["totals"]["games_played"], json!(2));
        // The legacy game has 500h all-time but only 60s in 2026.
        assert_eq!(summary["top"]["game"]["game_id"], json!("fresh"));
        assert_eq!(summary["top"]["game"]["playtime_seconds"], json!(7200));
        assert_eq!(summary["top"]["platform"]["platform"], json!("Switch"));
    }

    #[test]
    fn wrapped_summary_breaks_month_ties_to_the_earliest_month() {
        let state = json!({
            "games": [{"game_id": "g1", "name": "A", "playtime_seconds": 10,
                       "added_at": "2026-01-01T00:00:00"}],
            "history": [
                {"game_id": "g1", "started": "2026-01-05T20:00:00", "seconds": 600},
                {"game_id": "g1", "started": "2026-02-05T20:00:00", "seconds": 600},
            ],
        });
        let summary = insights::wrapped_summary(&state, 2026);
        assert_eq!(summary["busiest_month"]["month"], json!(1));
    }

    // ── RH-172: unlaunchable paths and undated "retro" games ────────────────
    #[test]
    fn picker_excludes_missing_roms_and_non_retro_years() {
        let games = vec![
            json!({"game_id": "missing", "name": "Missing ROM", "path_exists": false,
                   "play_count": 0, "year": 1994, "genre": "Platformer"}),
            json!({"game_id": "modern", "name": "Modern", "path_exists": true,
                   "play_count": 0, "year": "2024-05-01", "genre": "Platformer"}),
            json!({"game_id": "undated", "name": "Undated", "path_exists": true,
                   "play_count": 0, "genre": "Platformer"}),
            json!({"game_id": "retro", "name": "Retro", "path_exists": true,
                   "play_count": 0, "year": 1994, "genre": "Platformer"}),
        ];
        let criteria = picker::PickerCriteria {
            mood: "retro".to_owned(),
            ..Default::default()
        };
        let picked = picker::pick_games(&games, &[], &criteria);
        let ids: Vec<&str> = picked
            .iter()
            .filter_map(|g| g.get("game_id").and_then(Value::as_str))
            .collect();
        assert!(
            ids.contains(&"retro"),
            "the 1994 game must qualify: {ids:?}"
        );
        assert!(
            !ids.contains(&"missing"),
            "missing ROMs are unlaunchable: {ids:?}"
        );
        assert!(
            !ids.contains(&"modern"),
            "ISO release dates are not retro: {ids:?}"
        );
        assert!(
            !ids.contains(&"undated"),
            "an unknown year is not retro: {ids:?}"
        );
    }

    #[test]
    fn milestones_use_python_half_to_even_rounding() {
        let state = json!({
            "games": [
                {"game_id": "g1", "name": "Quake", "playtime_seconds": 5400},
                {"game_id": "g2", "name": "Chrono Trigger", "playtime_seconds": 18000},
                {"game_id": "g3", "name": "Hollow Knight", "playtime_seconds": 7200}
            ],
            "history": [],
        });
        let ms = playerlog::compute_milestones(
            &state,
            None,
            Some(Date::constant(2026, 11, 1)),
            Some(100),
        );
        let total = ms["upcoming"]
            .as_array()
            .unwrap()
            .iter()
            .find(|u| u["kind"] == "playtime_total")
            .expect("playtime_total upcoming item");
        // 8.5h / 100h * 100 = 8.5 -> Python round(8.5) == 8 (half-to-even)
        assert_eq!(total["progress_pct"], json!(8));
    }
}
