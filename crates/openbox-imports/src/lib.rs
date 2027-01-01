//! OpenBox catalog, storefront/folder/XML importers, bulk edit, platform admin, and Setup Center.

pub mod arcade_import;
pub mod bulk_edit;
pub mod catalog;
pub mod esde_import;
pub mod exclusions;
pub mod folder_import;
pub mod identity;
pub mod importers;
pub mod launchbox_import;
pub mod legacy_import;
pub mod platform_admin;
pub mod rom_detect;
pub mod setup_preview;
pub mod state_imports;
pub mod storefront;
pub mod storefront_windows;

pub use arcade_import::{import_arcade, load_catalog, parse_catalog_bytes};
pub use bulk_edit::{
    BULK_EDIT_FIELDS, BULK_WIZARD_FIELDS, DEFAULT_PLATFORM_CATEGORIES, LIST_COLUMNS_DEFAULT,
    bulk_wizard_changes, custom_field_defs, find_replace, import_loose_arcade,
    import_xbox360_folder, normalize_custom_fields, pick_best_rom, platform_categories,
    rank_rom_group, resolve_vita_title,
};
pub use catalog::{
    MAX_PRICE_CENTS, MAX_TAG_LENGTH, MAX_TAGS, MEDIA_FIELDS, PROGRESS, apply_progress_automation,
    apply_tag_changes, bulk_update, canon_progress, clean_currency, clean_price_cents,
    clean_user_rating, display_progress, game_media_paths, is_valid_progress,
    normalize_manual_sessions, normalize_notes, normalize_tags, parse_timestamp,
    progress_suggest_due, related_game_ids, tag_counts, total_playtime_seconds, value_to_str,
};
pub use exclusions::{
    add_exclusion, exclusion_key, exclusion_set, filter_imported, list_exclusions, remove_exclusion,
};
pub use folder_import::{
    detect_dependencies, discover_profiles, extensions_set, generate_m3u, group_multi_disc,
    import_multi_platform, import_rpcs3_hdd, import_scummvm, import_vita3k,
    import_with_emulator_choice, parse_cue, parse_m3u, platform_by_extension, recommend_emulators,
};
pub use identity::{
    PC_PLATFORMS, PC_STORE_SOURCES, backfill_source_identity, cross_source_identity,
    detect_duplicate_identities, game_identity_key, normalize_identity, normalize_path_identity,
    normalize_rom_name, normalize_title_identity, source_family, source_identities,
};
pub use importers::{
    heroic_bases, import_epic, import_heroic, import_lutris, import_steam, steam_command,
    steam_libraries, steam_roots, url_open_command, url_opener_command, vdf_values,
};
pub use legacy_import::{import_msu1, import_pico8, import_whdload};
pub use platform_admin::{
    bulk_update_with_media, delete_platform, migrate_game_media, rename_platform, trash_entry_for,
};
pub use setup_preview::{
    DEFAULT_ITEMS_LIMIT, MAX_ITEMS_LIMIT, apply_decisions, attach_preview_job_id, commit_preview,
    compat_build_report, compute_summary, create_preview_record, list_preview_items, load_preview,
    preview_document, readiness_checks, revalidate_preview_record, run_scan_job, save_preview,
};
pub use state_imports::{
    INTEGRATION_PROVIDERS, STOREFRONT_SOURCES, clean_tokens, consolidate_existing_games,
    explorer_facets, import_folder_path, launcher_menu_items, masked_tokens, merge_imported_game,
    merge_imported_games, normalize_filter_rules, public_tokens, read_storefront_status,
    storefront_scan_worker, validate_provider, validate_token,
};
pub use storefront::{
    catalog_entries_to_games, catalog_heroic, catalog_lutris, catalog_steam, storefront_catalog,
};
pub use storefront_windows::{import_ea, import_gog, import_ubisoft};

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use tempfile::tempdir;

    #[test]
    fn catalog_tags_progress_and_bulk_update_parity() {
        assert_eq!(canon_progress(Some(&json!("Unplayed"))), "");
        assert_eq!(canon_progress(Some(&json!("Playing"))), "Playing");
        assert_eq!(display_progress(Some(&json!(""))), "Unplayed");
        assert_eq!(clean_currency(Some(&json!("usd"))).unwrap(), "USD");
        assert!(clean_currency(Some(&json!("US"))).is_err());

        let mut games = vec![
            json!({"game_id": "g1", "name": "Quake", "platform": "PC", "genre": "FPS", "tags": ["Retro"]}),
            json!({"game_id": "g2", "name": "Doom", "platform": "PC", "genre": "FPS"}),
        ];
        let changed = bulk_update(
            &mut games,
            Some(&json!(["g1", "g2"])),
            Some(&json!({"tags_add": ["Classic", "retro"], "user_rating": 5})),
        )
        .unwrap();
        assert_eq!(changed, 2);
        assert_eq!(games[0]["tags"], json!(["Retro", "Classic"]));
        assert_eq!(games[1]["user_rating"], json!(5));
        let counts = tag_counts(&games);
        assert_eq!(counts[0]["count"], json!(2));
    }

    #[test]
    fn launchbox_and_esde_xml_plan_and_apply_roundtrip() {
        let lb_xml = br#"<LaunchBox>
          <Game>
            <ID>lb-100</ID>
            <DatabaseID>42</DatabaseID>
            <Title>Chrono Trigger</Title>
            <ApplicationPath>D:\Roms\SNES\Chrono.sfc</ApplicationPath>
            <Platform>SNES</Platform>
            <ReleaseDate>1995-03-11</ReleaseDate>
          </Game>
        </LaunchBox>"#;
        let parsed = launchbox_import::parse_launchbox_xml_bytes(lb_xml, "<mem>").unwrap();
        assert_eq!(parsed["games"].as_array().unwrap().len(), 1);
        assert_eq!(parsed["games"][0]["year"], json!("1995"));
        let mut state = json!({"games": [], "settings": {}});
        let opts = json!({"path_mappings": {"D:/Roms": "/games"}});
        let plan = launchbox_import::build_import_plan(&parsed, &state, &opts);
        assert_eq!(plan["counts"]["added"], json!(1));
        assert_eq!(
            plan["normalized_games"][0]["path"],
            json!("/games/SNES/Chrono.sfc")
        );
        let res = launchbox_import::apply_import_plan(
            &plan,
            &mut state,
            plan["preview_token"].as_str(),
            parsed["source_digest"].as_str(),
            Some(&parsed),
            &opts,
        )
        .unwrap();
        assert_eq!(res["added"], json!(1));
        assert_eq!(state["games"].as_array().unwrap().len(), 1);

        let esde_xml = br#"<gameList>
          <game>
            <id>9</id>
            <path>/roms/metroid.sfc</path>
            <name>Super Metroid</name>
            <system>SNES</system>
            <rating>0.9</rating>
            <releasedate>19940319T000000</releasedate>
          </game>
        </gameList>"#;
        let eparsed = esde_import::parse_gamelist_bytes(esde_xml, "<mem>", None).unwrap();
        assert_eq!(eparsed["games"][0]["year"], json!("1994"));
        assert_eq!(eparsed["games"][0]["rating"], json!(4.5));
        let eplan = esde_import::build_import_plan(&eparsed, &state, &json!({}));
        let eres = esde_import::apply_import_plan(
            &eplan,
            &mut state,
            eplan["preview_token"].as_str(),
            eparsed["source_digest"].as_str(),
            Some(&eparsed),
            &json!({}),
        )
        .unwrap();
        assert_eq!(eres["added"], json!(1));
        assert_eq!(state["games"].as_array().unwrap().len(), 2);
    }

    #[test]
    fn multi_disc_grouping_and_legacy_importers_work() {
        let dir = tempdir().unwrap();
        let d1 = dir.path().join("Final Fantasy VII (Disc 1).chd");
        let d2 = dir.path().join("Final Fantasy VII (Disc 2).chd");
        let cart = dir.path().join("celeste.p8.png");
        let rom = dir.path().join("Zelda.sfc");
        let msu = dir.path().join("Zelda.msu");
        std::fs::write(&d1, b"1").unwrap();
        std::fs::write(&d2, b"2").unwrap();
        std::fs::write(&cart, b"png").unwrap();
        std::fs::write(&rom, b"rom").unwrap();
        std::fs::create_dir(&msu).unwrap();

        let groups = group_multi_disc(&[d1.clone(), d2.clone()]);
        assert_eq!(groups.len(), 1);
        assert_eq!(groups[0].len(), 2);

        let mut errs = Vec::new();
        let pico = import_pico8(&dir.path().to_string_lossy(), &mut errs).unwrap();
        assert_eq!(pico.len(), 1);
        assert_eq!(pico[0]["name"], json!("celeste"));

        let msu1 = import_msu1(&dir.path().to_string_lossy(), &mut errs).unwrap();
        assert_eq!(msu1.len(), 1);
        assert_eq!(msu1[0]["msu1"], json!(true));
    }

    #[test]
    fn find_replace_accepts_ui_array_indexes_and_numeric_zero() {
        let mut games = vec![
            json!({"game_id": "g1", "name": "Super Mario World"}),
            json!({"game_id": "g2", "name": "Chrono Trigger"}),
            json!({"name": "Zelda", "platform": "SNES"}),
        ];
        // The library UI sends numeric array positions, not game_ids.
        let fr = find_replace(
            &mut games,
            &[json!(0), json!(2)],
            "name",
            "Super ",
            "",
            true,
        )
        .unwrap();
        assert_eq!(fr["matched"], json!(1));
        assert_eq!(fr["games"][0]["game_id"], json!("g1"));
        assert_eq!(fr["games"][0]["after"], json!("Mario World"));

        // Index 0 is a real selection, and a numeric replacement is text "0".
        let fr = find_replace(&mut games, &[json!(0)], "name", "Super ", "0", false).unwrap();
        assert_eq!(fr["matched"], json!(1));
        assert_eq!(games[0]["name"], json!("0Mario World"));
        assert_eq!(games[1]["name"], json!("Chrono Trigger"));
        assert_eq!(games[2]["name"], json!("Zelda"));

        // A game with no stable id is reported by its position.
        let fr = find_replace(
            &mut games,
            &[json!(2)],
            "platform",
            "SNES",
            "Super NES",
            false,
        )
        .unwrap();
        assert_eq!(fr["games"][0]["game_id"], json!("2"));
        assert_eq!(games[2]["platform"], json!("Super NES"));

        // Unknown selections match nothing instead of failing.
        let fr = find_replace(
            &mut games,
            &[json!(99), json!("gone")],
            "name",
            "a",
            "b",
            true,
        )
        .unwrap();
        assert_eq!(fr["matched"], json!(0));
    }

    #[test]
    fn find_replace_prefers_a_stable_id_over_a_lookalike_index() {
        let mut games = vec![
            json!({"game_id": "g1", "name": "Alpha Game"}),
            json!({"game_id": "0", "name": "Zero Game"}),
        ];
        let fr = find_replace(&mut games, &[json!(0)], "name", "Game", "Entry", false).unwrap();
        assert_eq!(fr["games"][0]["game_id"], json!("0"));
        assert_eq!(games[0]["name"], json!("Alpha Game"));
        assert_eq!(games[1]["name"], json!("Zero Entry"));
    }

    #[test]
    fn find_replace_rejects_unknown_fields_and_invalid_results() {
        let mut games = vec![json!({
            "game_id": "g1",
            "name": "Zelda",
            "progress": "Playing",
        })];
        for field in ["path", "game_id", "favorite", "__proto__"] {
            let err = find_replace(&mut games, &[json!(0)], field, "a", "b", true).unwrap_err();
            assert_eq!(err.status, 400, "{field} must not be writable in bulk");
        }
        let blank = find_replace(&mut games, &[json!(0)], "name", "Zelda", "", true).unwrap_err();
        assert_eq!(blank.message, "Name is required.");
        let progress =
            find_replace(&mut games, &[json!(0)], "progress", "ing", "", true).unwrap_err();
        assert_eq!(progress.message, "Unknown progress value.");
        let long = find_replace(&mut games, &[json!(0)], "name", "a", &"b".repeat(500), true);
        assert!(long.is_err());
        assert_eq!(games[0]["name"], json!("Zelda"));
    }

    #[test]
    fn platform_rename_delete_and_find_replace_work() {
        let dir = tempdir().unwrap();
        let mut state = json!({
            "games": [
                {"game_id": "g1", "name": "Super Mario World", "platform": "SNES", "genre": "Platformer"},
                {"game_id": "g2", "name": "Chrono Trigger", "platform": "SNES", "genre": "RPG"},
            ],
            "profiles": {"SNES": "retroarch {path}"},
            "playlists": [],
            "settings": {},
        });
        let fr = find_replace(
            state["games"].as_array_mut().unwrap(),
            &[json!("g1"), json!("g2")],
            "name",
            "Super ",
            "",
            false,
        )
        .unwrap();
        assert_eq!(fr["matched"], json!(1));
        assert_eq!(state["games"][0]["name"], json!("Mario World"));

        let ren = rename_platform(&mut state, "SNES", "Super Nintendo", false, dir.path()).unwrap();
        assert_eq!(ren["games"], json!(2));
        assert_eq!(
            state["profiles"]["Super Nintendo"],
            json!("retroarch {path}")
        );

        let del = delete_platform(&mut state, "Super Nintendo", false, dir.path()).unwrap();
        assert_eq!(del["games"], json!(2));
        assert_eq!(state["games"].as_array().unwrap().len(), 0);
        assert_eq!(state["trash"].as_array().unwrap().len(), 2);
    }

    #[test]
    fn launchbox_and_esde_compact_stale_duplicates_exclusions_and_no_launch_cmd() {
        // LaunchBox: malformed rows, duplicates (no double count), exclusions, explicit mappings,
        // user field preservation, launch command ignored, unchanged reimport, and compact stale checks.
        let lb_xml = br#"<LaunchBox>
          <Game>
            <ID>lb-1</ID>
            <Title>Chrono Trigger</Title>
            <ApplicationPath>C:\Games\SNES\Chrono.sfc</ApplicationPath>
            <Platform>SNES</Platform>
            <EmulatorId>lb-snes</EmulatorId>
            <CommandLine>evil --rm-rf</CommandLine>
            <Notes>Original LB note</Notes>
          </Game>
          <Game>
            <ID>lb-1</ID>
            <Title>Chrono Trigger Duplicate</Title>
            <ApplicationPath>C:\Games\SNES\Chrono.sfc</ApplicationPath>
          </Game>
          <Game>
            <ID>lb-excluded</ID>
            <Title>Excluded Title</Title>
          </Game>
          <Game>
            <ID></ID>
            <Title>Missing ID Row</Title>
          </Game>
        </LaunchBox>"#;
        let parsed = launchbox_import::parse_launchbox_xml_bytes(lb_xml, "<mem>").unwrap();
        assert_eq!(parsed["skipped"], json!(1));
        let mut state = json!({
            "games": [],
            "settings": {
                "import_exclusions": [{"source": "launchbox", "external_id": "lb-excluded"}]
            }
        });
        let opts = json!({
            "path_mappings": [{"source": "C:\\Games", "destination": "/roms"}],
            "emulator_profile_map": {"lb-snes": "retroarch-snes"}
        });
        let plan = launchbox_import::build_import_plan(&parsed, &state, &opts);
        // Duplicate is counted in skipped ONCE (skipped == 1, duplicates == 1, excluded == 1, malformed == 1).
        assert_eq!(plan["counts"]["added"], json!(1));
        assert_eq!(plan["counts"]["duplicates"], json!(1));
        assert_eq!(plan["counts"]["skipped"], json!(1));
        assert_eq!(plan["counts"]["excluded"], json!(1));
        assert_eq!(plan["counts"]["skipped_malformed"], json!(1));
        assert!(
            plan["unsupported_fields"]
                .as_array()
                .unwrap()
                .contains(&json!("CommandLine"))
        );

        let token = plan["preview_token"].as_str().unwrap().to_owned();
        let digest = plan["source_digest"].as_str().unwrap().to_owned();
        let state_rev = plan["state_revision"].as_str().unwrap().to_owned();

        // Stale options -> 409
        let err_opts = launchbox_import::apply_compact_import_plan(
            &parsed,
            &mut state,
            &token,
            &digest,
            Some(&state_rev),
            &json!({"overwrite_fields": true}),
        )
        .unwrap_err();
        assert_eq!(err_opts.status, 409);
        assert_eq!(err_opts.code, "LAUNCHBOX_STALE_PLAN");

        // Stale exclusions in state.settings -> 409 (even with identical games & options!)
        let mut state_excl = state.clone();
        state_excl["settings"]["import_exclusions"] = json!([]);
        let err_excl = launchbox_import::apply_compact_import_plan(
            &parsed,
            &mut state_excl,
            &token,
            &digest,
            Some(&state_rev),
            &opts,
        )
        .unwrap_err();
        assert_eq!(err_excl.status, 409);
        assert_eq!(err_excl.code, "LAUNCHBOX_STALE_PLAN");

        // Stale source file digest -> 409
        let err_digest = launchbox_import::apply_compact_import_plan(
            &parsed,
            &mut state,
            &token,
            "deadbeef",
            Some(&state_rev),
            &opts,
        )
        .unwrap_err();
        assert_eq!(err_digest.status, 409);

        // Malformed empty token -> 400
        let err_malformed = launchbox_import::apply_compact_import_plan(
            &parsed, &mut state, "", &digest, None, &opts,
        )
        .unwrap_err();
        assert_eq!(err_malformed.status, 400);

        // Valid compact apply succeeds, maps path & emulator, and NEVER sets launch from XML.
        let res = launchbox_import::apply_compact_import_plan(
            &parsed,
            &mut state,
            &token,
            &digest,
            Some(&state_rev),
            &opts,
        )
        .unwrap();
        assert_eq!(res["added"], json!(1));
        assert_eq!(res["skipped"], json!(1));
        assert_eq!(res["excluded"], json!(1));
        let added_game = &state["games"][0];
        assert_eq!(added_game["path"], json!("/roms/SNES/Chrono.sfc"));
        assert_eq!(added_game["emulator_adapter_id"], json!("retroarch-snes"));
        assert!(added_game.get("launch").is_none());

        // Unchanged reimport preserves user fields and produces empty changes.
        state["games"][0]["notes"] = json!("My personal note");
        state["games"][0]["favorite"] = json!(true);
        let plan2 = launchbox_import::build_import_plan(&parsed, &state, &opts);
        assert_eq!(plan2["counts"]["added"], json!(0));
        assert_eq!(plan2["counts"]["merged"], json!(1));
        assert_eq!(plan2["operations"][0]["changes"], json!({}));
        let res2 = launchbox_import::apply_compact_import_plan(
            &parsed,
            &mut state,
            plan2["preview_token"].as_str().unwrap(),
            plan2["source_digest"].as_str().unwrap(),
            plan2["state_revision"].as_str(),
            &opts,
        )
        .unwrap();
        assert_eq!(res2["added"], json!(0));
        assert_eq!(res2["merged"], json!(1));
        assert_eq!(state["games"][0]["notes"], json!("My personal note"));
        assert_eq!(state["games"][0]["favorite"], json!(true));

        // ES-DE: duplicates, exclusions, malformed rows, no launch command, compact stale checks.
        let esde_xml = br#"<gameList>
          <game><id>e1</id><path>/roms/metroid.sfc</path><name>Super Metroid</name><command>evil</command></game>
          <game><id>e1</id><path>/roms/metroid.sfc</path><name>Super Metroid Dup</name></game>
          <game><id>e-excl</id><path>/roms/excl.sfc</path><name>Excluded ESDE</name></game>
          <game><path>/roms/noname.sfc</path></game>
        </gameList>"#;
        let eparsed = esde_import::parse_gamelist_bytes(esde_xml, "<mem>", None).unwrap();
        assert_eq!(eparsed["skipped"], json!(1));
        let mut estate = json!({
            "games": [],
            "settings": {
                "import_exclusions": [{"source": "esde", "external_id": "e-excl"}]
            }
        });
        let eplan = esde_import::build_import_plan(&eparsed, &estate, &json!({}));
        assert_eq!(eplan["counts"]["added"], json!(1));
        assert_eq!(eplan["counts"]["duplicates"], json!(1));
        assert_eq!(eplan["counts"]["skipped"], json!(1));
        assert_eq!(eplan["counts"]["excluded"], json!(1));
        assert_eq!(eplan["counts"]["skipped_malformed"], json!(1));
        let etoken = eplan["preview_token"].as_str().unwrap().to_owned();
        let edigest = eplan["source_digest"].as_str().unwrap().to_owned();
        let erev = eplan["state_revision"].as_str().unwrap().to_owned();

        // Stale ES-DE exclusions -> 409 ESDE_STALE_PLAN
        let mut estate_changed = estate.clone();
        estate_changed["settings"]["import_exclusions"] = json!([]);
        let eerr = esde_import::apply_compact_import_plan(
            &eparsed,
            &mut estate_changed,
            &etoken,
            &edigest,
            Some(&erev),
            &json!({}),
        )
        .unwrap_err();
        assert_eq!(eerr.status, 409);
        assert_eq!(eerr.code, "ESDE_STALE_PLAN");

        // Valid ES-DE compact apply
        let eres = esde_import::apply_compact_import_plan(
            &eparsed,
            &mut estate,
            &etoken,
            &edigest,
            Some(&erev),
            &json!({}),
        )
        .unwrap();
        assert_eq!(eres["added"], json!(1));
        assert_eq!(eres["skipped"], json!(1));
        assert_eq!(eres["excluded"], json!(1));
        assert!(estate["games"][0].get("launch").is_none());
        assert!(estate["games"][0].get("command").is_none());
    }
}
