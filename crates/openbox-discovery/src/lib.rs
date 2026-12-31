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

    // ── RH-199: a numeric string rating still ranks the party queue ─────────
    #[test]
    fn party_queue_parses_string_ratings_like_python_float() {
        let games = json!([
            {"game_id": "string_rated", "name": "String Rated", "platform": "SNES",
             "max_players": 4, "path_exists": true, "rating": "4.5"},
            {"game_id": "unrated", "name": "Unrated", "platform": "SNES",
             "max_players": 4, "path_exists": true},
        ]);
        // `"4.5"` must outrank an unrated game; `as_f64` scored both 0.0.
        assert_eq!(
            party::build_party_queue(games.as_array().unwrap(), 2, 0, 10, Some(7)),
            vec!["string_rated".to_owned(), "unrated".to_owned()]
        );
        // Non-finite and unparseable strings still score 0.0 instead of NaN.
        let junk = json!([
            {"game_id": "nan", "name": "NaN", "platform": "SNES",
             "max_players": 4, "path_exists": true, "rating": "NaN"},
            {"game_id": "good", "name": "Good", "platform": "SNES",
             "max_players": 4, "path_exists": true, "rating": "3"},
        ]);
        assert_eq!(
            party::build_party_queue(junk.as_array().unwrap(), 2, 0, 10, Some(7)),
            vec!["good".to_owned(), "nan".to_owned()]
        );
    }

    // ── PP-196: deck delete matches save's dedupe; id 0 / boolean controller ─
    #[test]
    fn party_decks_delete_case_insensitively_and_ids_survive() {
        let mut state = json!({"party_decks": []});
        party::save_deck(&mut state, Some(&json!("Friday Night")), None, None, None).unwrap();
        assert!(party::delete_deck(&mut state, "friday night"));
        assert!(party::list_decks(&state).is_empty());
        assert!(!party::delete_deck(&mut state, "friday night"));

        party::save_deck(
            &mut state,
            Some(&json!("  Friday Night  ")),
            None,
            None,
            None,
        )
        .unwrap();
        assert!(party::delete_deck(&mut state, " Friday Night "));
        assert!(party::list_decks(&state).is_empty());

        // A numeric id of 0 is a real identity, not a missing one.
        let zero_id = json!([{"id": 0, "name": "Smash", "platform": "SNES",
                             "max_players": 4, "path_exists": true}]);
        assert_eq!(
            party::build_party_queue(zero_id.as_array().unwrap(), 2, 0, 10, Some(42)),
            vec!["0".to_owned()]
        );

        // Boolean controller_support must read the same as Python's helper.
        let base = |value: Value| {
            json!({"game_id": "g", "name": "X", "platform": "PC",
                   "max_players": 4, "path_exists": true, "controller_support": value})
        };
        for (value, want) in [
            (json!(true), true),
            (json!(false), false),
            (json!("full"), true),
            (json!(""), false),
            (json!(null), false),
            (json!(1), true),
            (json!(0), false),
        ] {
            let games = vec![base(value.clone())];
            assert_eq!(
                party::eligible_party_games(&games, 2).len(),
                usize::from(want),
                "controller_support {value}"
            );
            assert_eq!(
                party::queue_exclusion_breakdown(&games, 2, 0)["no_controller_or_platform"],
                json!(u64::from(!want)),
                "controller_support {value}"
            );
        }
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

    // ── RH-197: `entry_payload` scores staleness against the caller's clock ──
    #[test]
    fn radio_entry_payload_reports_staleness_against_the_given_now() {
        let state = json!({
            "games": [{"game_id": "g1", "name": "A", "platform": "SNES", "path_exists": true}],
            "history": [],
        });
        let entry = json!({
            "name": "Backlog Radio",
            "managed": "radio",
            "generated_at": "2026-02-01T20:00:00Z",
            "picks": [{"game_id": "g1", "score": 1.0, "reasons": []}],
            "rules": {},
        });
        // Just after materialization the entry is fresh; a year later it is not.
        let just_after: jiff::Timestamp = "2026-02-01T20:00:01Z".parse().unwrap();
        let much_later: jiff::Timestamp = "2027-02-01T20:00:01Z".parse().unwrap();
        assert_eq!(
            radio::entry_payload(&entry, &state, Some(just_after))["stale"],
            json!(false)
        );
        assert_eq!(
            radio::entry_payload(&entry, &state, Some(much_later))["stale"],
            json!(true)
        );

        // The payload `radio_payload` returns must agree with the decision it
        // made: a historical clock that materialized the playlist reports it as
        // fresh, not stale.
        let mut live = json!({
            "games": [{"game_id": "g1", "name": "A", "platform": "SNES", "path_exists": true}],
            "history": [],
        });
        let historical: jiff::Timestamp = "2026-02-01T20:00:00Z".parse().unwrap();
        let payload = radio::radio_payload(&mut live, Some(historical), true);
        assert_eq!(payload["stale"], json!(false));
        assert_eq!(payload["generated_at"], json!("2026-02-01T20:00:00+00:00"));
    }

    // ── PP-209: a cached pick must not outlive its eligibility ─────────────
    #[test]
    fn radio_entry_payload_drops_newly_ineligible_games() {
        let mut state = json!({
            "games": [
                {"game_id": "g1", "name": "A", "platform": "SNES", "path_exists": true},
                {"game_id": "g2", "name": "B", "platform": "SNES", "path_exists": true},
                {"game_id": "g3", "name": "C", "platform": "SNES", "path_exists": true},
            ],
            "history": [],
        });
        let entry = json!({
            "name": "Backlog Radio",
            "managed": "radio",
            "generated_at": "2026-02-01T20:00:00Z",
            "picks": [
                {"game_id": "g1", "score": 1.0, "reasons": []},
                {"game_id": "g2", "score": 0.9, "reasons": []},
                {"game_id": "g3", "score": 0.8, "reasons": []},
            ],
            "rules": {},
        });
        let served: Vec<String> = radio::entry_payload(&entry, &state, None)["picks"]
            .as_array()
            .unwrap()
            .iter()
            .map(|p| p["game_id"].as_str().unwrap_or("").to_owned())
            .collect();
        assert_eq!(served, vec!["g1", "g2", "g3"]);

        // Hidden, completed, and uninstalled after the pick was stored.
        state["games"][0]["hidden"] = json!(true);
        state["games"][1]["progress"] = json!("Beaten");
        state["games"][2]["path_exists"] = json!(false);
        let served: Vec<String> = radio::entry_payload(&entry, &state, None)["picks"]
            .as_array()
            .unwrap()
            .iter()
            .map(|p| p["game_id"].as_str().unwrap_or("").to_owned())
            .collect();
        assert!(served.is_empty(), "{served:?}");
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

    // ── PP-191: deduped clauses/rules emit exactly one chip, correctly indexed
    #[test]
    fn query_grammar_deduped_clauses_and_rules_emit_one_chip_each() {
        let chip_refs = |parsed: &Value| {
            parsed["chips"]
                .as_array()
                .cloned()
                .unwrap_or_default()
                .iter()
                .map(|c| {
                    (
                        c.get("label")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_owned(),
                        c.get("display")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_owned(),
                    )
                })
                .collect::<Vec<_>>()
        };

        // "mature" builds an esrb_any clause node; the trailing grouped
        // "rated m rated adults" folds into that same clause.  The old code
        // still pushed an order entry pointing at ``clauses.len() - 1`` -- the
        // unrelated ttb_max clause -- so the length chip rendered twice.
        let parsed = query::parse_query("mature short rated m rated adults", None);
        assert_eq!(
            chip_refs(&parsed),
            vec![
                ("ESRB".to_owned(), "M / AO".to_owned()),
                ("Length".to_owned(), "\u{2264} 5 h".to_owned()),
            ],
            "{parsed}"
        );

        let parsed = query::parse_query("favorite favorites", None);
        assert_eq!(chip_refs(&parsed).len(), 1, "{parsed}");

        for q in [
            "short short games",
            "rpg rpg games",
            "beaten beaten",
            "mature rpg",
            "unplayed 1990s rpg",
        ] {
            let parsed = query::parse_query(q, None);
            let chips = parsed["chips"].as_array().cloned().unwrap_or_default();
            let clauses = parsed["clauses"].as_array().cloned().unwrap_or_default();
            let rules = parsed["rules"].as_object().cloned().unwrap_or_default();
            assert_eq!(chips.len(), clauses.len() + rules.len(), "{q}: {parsed}");
            let mut keys = std::collections::HashSet::new();
            for chip in &chips {
                let key = chip.get("key").and_then(Value::as_str).unwrap_or("");
                assert!(keys.insert(key.to_owned()), "{q} duplicate chip {key}");
            }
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

    // ── RH-202: a direct caller cannot panic `wrapped_summary` ──────────────
    #[test]
    fn wrapped_summary_clamps_an_out_of_range_year_instead_of_panicking() {
        // `Date::constant` panics past year 9999; the HTTP route clamps to
        // 1970..=2100 but the `pub fn` must survive a direct caller.
        let state = json!({
            "games": [{"game_id": "g1", "name": "A", "playtime_seconds": 10,
                       "added_at": "2026-01-01T00:00:00"}],
            "history": [{"game_id": "g1", "started": "2026-01-05T20:00:00", "seconds": 600}],
        });
        assert_eq!(
            insights::wrapped_summary(&state, 12_000)["year"],
            json!(9999)
        );
        assert_eq!(insights::wrapped_summary(&state, -3)["year"], json!(1970));
        assert_eq!(insights::wrapped_summary(&state, 2026)["year"], json!(2026));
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

    /// PP-258: 30 minutes rounds to 0 with `round()`, so the picker advertised
    /// "~0h to beat" for a half-hour puzzle game.
    #[test]
    fn a_thirty_minute_game_never_advertises_zero_hours() {
        let games = vec![json!({
            "game_id": "puzzle", "name": "Puzzle", "path_exists": true,
            "play_count": 0, "genre": "Puzzle", "user_rating": 5, "id": 1,
        })];
        let criteria = picker::PickerCriteria::default();
        let picked = picker::pick_games(&games, &[], &criteria);
        let params = picked
            .first()
            .and_then(|p| p.get("reason_params"))
            .and_then(|p| p.get("ttb"))
            .and_then(Value::as_i64);
        assert_eq!(params, Some(1), "{picked:?}");
    }

    /// PP-261: the stopword test compared the raw token, so "Life, is. Strange"
    /// lost its punctuation-only stopwords and never produced a plain query.
    #[test]
    fn punctuated_stopwords_still_produce_a_plain_query() {
        let parsed = query::parse_query("Life, is. Strange", None);
        assert_eq!(
            parsed.get("plain_query").and_then(Value::as_str),
            Some("life is strange"),
            "{parsed}"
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
