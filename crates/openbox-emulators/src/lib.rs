//! Emulator registry (all 44 YAML definitions), launch tokens, signed Ed25519 definition pack
//! updates, emulator settings, Launch Doctor, Launch Audit, Flatpak grants, Gamescope, Perf,
//! Wine, Faugus, Tracking, Netplay, Highscores, Arcade kiosk PIN, and Launch Supervision engine.

pub mod arcade;
pub mod audit;
pub mod defs;
pub mod defs_update;
pub mod doctor;
pub mod emulators;
pub mod faugus;
pub mod flatpak_grant;
pub mod gamescope;
pub mod highscores;
pub mod launch_engine;
pub mod netplay;
pub mod perf;
pub mod resume;
pub mod settings;
pub mod tokens;
pub mod tracking;
pub mod wine;

pub use defs::{
    AMBIGUOUS_DISC_EXTENSIONS, Adapter, LaunchPlan, RETROARCH_CORE_CHOICE_KEY,
    RETROARCH_CORE_TOKEN, RETROARCH_FLATPAK_APP_ID, StateConfig, adapter_executable,
    apply_core_override, build_adapter_argv, build_emulators_map, build_platform_by_extension,
    build_platform_emulators, core_path_from_startup_args, definition_search_dirs,
    detect_adapter_for_platform, detect_adapter_prefix, find_adapter, flatpak_core_path,
    installed_retroarch_cores, list_scan_configs, load_adapters, load_adapters_from_dirs,
    load_definitions, load_registry, match_extension, merge_profiles_from_definitions,
    normalize_adapter, parse_yaml_def, platform_options_for_extension, resolve_launch,
    resolved_startup_args, save_scan_config, scan_folder, stem_for_extension, valid_core_name,
};
pub use launch_engine::{
    LaunchOptions, cmd_fingerprint, control_game_session, reap_sessions_for_shutdown,
    reconcile_sessions_on_startup, resolve_game_from_payload, spawn_reattached_session_watcher,
    start_game, start_game_with_extra_args, start_game_with_options, start_game_with_resume,
    verify_persisted_session_identity,
};

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::path::Path;

    #[test]
    fn loads_all_44_bundled_emulator_defs_cleanly() {
        let repo_root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap();
        let adapters = load_adapters(repo_root, None);
        assert_eq!(adapters.len(), 44, "all 44 YAML defs must parse cleanly");
        let reg = load_registry(repo_root, None, false);
        assert_eq!(reg["adapters"].as_array().unwrap().len(), 44);

        // Verify MAME -rompath rewriting on a .zip ROM
        let mame = adapters
            .iter()
            .find(|a| a.adapter_id.to_ascii_lowercase().contains("mame"))
            .expect("mame adapter present");
        let argv = build_adapter_argv(
            mame,
            &json!({"name": "Pac-Man", "platform": "Arcade"}),
            "/roms/arcade/pacman.zip",
            Some(vec!["/usr/bin/mame".to_owned()]),
            "/tmp",
        )
        .unwrap();
        assert!(argv.contains(&"-rompath".to_owned()));
        assert!(argv.contains(&"/roms/arcade".to_owned()));
        assert_eq!(argv.last().unwrap(), "pacman");
    }

    // PP-26: definitions spell their core as `{retroarch_core}`, so the core
    // path has to be derived from the token or health reports every adapter green.
    #[test]
    fn retroarch_core_token_resolves_to_a_real_core_path() {
        let expected = format!(
            "{}{}",
            openbox_platform::libretro_system_core_dir(),
            openbox_platform::libretro_core_filename("snes9x_libretro.so")
        );
        assert_eq!(
            core_path_from_startup_args(
                &[
                    "-L".to_owned(),
                    RETROARCH_CORE_TOKEN.to_owned(),
                    "{path}".to_owned()
                ],
                "snes9x_libretro.so"
            )
            .as_deref(),
            Some(expected.as_str())
        );
        assert_eq!(
            core_path_from_startup_args(
                &["-L".to_owned(), "/opt/cores/x_libretro.so".to_owned()],
                ""
            )
            .as_deref(),
            Some("/opt/cores/x_libretro.so")
        );
        assert!(core_path_from_startup_args(&["{path}".to_owned()], "").is_none());
        assert!(
            core_path_from_startup_args(
                &["-L".to_owned(), RETROARCH_CORE_TOKEN.to_owned()],
                "../evil.so"
            )
            .is_none()
        );
    }

    #[test]
    fn every_bundled_retroarch_adapter_has_a_core_path() {
        let repo_root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap();
        let adapters = load_adapters(repo_root, None);
        let retroarch: Vec<_> = adapters
            .iter()
            .filter(|a| a.adapter_id.starts_with("retroarch-"))
            .collect();
        assert!(!retroarch.is_empty());
        for adapter in retroarch {
            let core = adapter
                .core_path
                .as_deref()
                .unwrap_or_else(|| panic!("{} has no core_path", adapter.adapter_id));
            assert!(
                core.ends_with(".so") || core.ends_with(".dylib") || core.ends_with(".dll"),
                "{core}"
            );
        }

        // Health follows the file system: a missing core is never reported green.
        let reg = load_registry(repo_root, None, true);
        for row in reg["adapters"].as_array().unwrap() {
            if !row["adapter_id"]
                .as_str()
                .unwrap_or("")
                .starts_with("retroarch-")
            {
                continue;
            }
            let core = row["core_path"].as_str().unwrap_or_else(|| {
                panic!("{} reported health without core_path", row["adapter_id"])
            });
            assert_eq!(
                row["core_ok"].as_bool().unwrap(),
                Path::new(core).is_file(),
                "{}",
                row["adapter_id"]
            );
        }
    }

    #[test]
    fn single_pass_launch_token_substitution_does_not_reexpand() {
        let game = json!({
            "name": "{path}",
            "platform": "SNES",
            "path": "/roms/{name}.sfc"
        });
        let out = tokens::apply_tokens("{path} --title {name}", &game, None, "", "");
        assert_eq!(out, "/roms/{name}.sfc --title {path}");
        assert_eq!(
            tokens::find_invalid_tokens("{path} {unknown_tok}"),
            vec!["{unknown_tok}".to_owned()]
        );
    }

    #[test]
    fn kiosk_pin_pbkdf2_matches_python_byte_for_byte() {
        let salt = b"0123456789abcdef";
        let rust_hash = arcade::hash_kiosk_pin("4242", Some(salt), 120_000).unwrap();
        assert!(arcade::verify_kiosk_pin(&rust_hash, "4242"));
        assert!(!arcade::verify_kiosk_pin(&rust_hash, "1234"));

        // Verify exact compatibility with Python handlers/arcade.py!
        let repo_root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap();
        let py = format!(
            "import sys; sys.path.insert(0, {repo:?}); sys.path.insert(0, {app:?}); \
             from handlers.arcade import hash_kiosk_pin, verify_kiosk_pin; \
             h = hash_kiosk_pin('4242', salt=b'0123456789abcdef', iterations=120000); \
             assert h == {rh:?}, (h, {rh:?}); \
             assert verify_kiosk_pin({rh:?}, '4242'); \
             print('OK')",
            repo = repo_root.to_string_lossy(),
            app = repo_root.join("app").to_string_lossy(),
            rh = rust_hash,
        );
        let python = if cfg!(windows) {
            ["python", "python3"]
        } else {
            ["python3", "python"]
        }
        .into_iter()
        .find(|cand| {
            std::process::Command::new(cand)
                .arg("--version")
                .output()
                .map(|o| {
                    o.status.success()
                        && String::from_utf8_lossy(&o.stdout).starts_with("Python 3.")
                })
                .unwrap_or(false)
        })
        .expect("python 3 must be available on PATH");
        let out = std::process::Command::new(python)
            .env("PYTHONUTF8", "1")
            .args(["-B", "-c", &py])
            .output()
            .unwrap();
        assert!(
            out.status.success(),
            "Python kiosk PIN mismatch: {}",
            String::from_utf8_lossy(&out.stderr)
        );
    }

    #[test]
    fn launch_doctor_and_audit_group_missing_paths() {
        let repo_root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap();
        let dir = tempfile::tempdir().unwrap();
        let adapters = load_adapters(repo_root, None);
        let state = json!({
            "games": [
                {"game_id": "g1", "name": "Missing ROM", "platform": "SNES", "path": "/nonexistent/missing.sfc"},
            ],
            "profiles": {},
        });
        let report = audit::audit_library(
            state["games"].as_array().unwrap(),
            state["profiles"].as_object().unwrap(),
            &adapters,
            dir.path(),
            false,
        );
        assert_eq!(report["totals"]["blocked"], json!(1));
        audit::store_audit(dir.path(), &report).unwrap();
        let loaded = audit::load_audit(dir.path()).unwrap();
        assert_eq!(loaded["game_count"], json!(1));
    }

    #[test]
    fn audit_group_drops_the_fix_action_when_members_need_different_fixes() {
        // RH-125: two games in one group (same code + fix kind) with different
        // payloads must not offer the first game's button for both.
        let repo_root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap();
        let dir = tempfile::tempdir().unwrap();
        let adapters = load_adapters(repo_root, None);
        let rom_a = dir.path().join("a.nes");
        let rom_b = dir.path().join("b.nes");
        std::fs::write(&rom_a, b"NES").unwrap();
        std::fs::write(&rom_b, b"NES").unwrap();
        let games = json!([
            {
                "game_id": "ga",
                "name": "A",
                "platform": "NES",
                "path": rom_a.to_string_lossy(),
                "launch": format!("{} {{alpha_core}}", rom_a.to_string_lossy()),
            },
            {
                "game_id": "gb",
                "name": "B",
                "platform": "NES",
                "path": rom_b.to_string_lossy(),
                "launch": format!("{} {{beta_core}}", rom_b.to_string_lossy()),
            },
        ]);
        let report = audit::audit_library(
            games.as_array().unwrap(),
            &serde_json::Map::new(),
            &adapters,
            dir.path(),
            false,
        );
        let groups = report["groups"].as_array().unwrap();
        let token_group = groups
            .iter()
            .find(|g| g["code"] == json!("INVALID_TOKEN"))
            .expect("both games report the same INVALID_TOKEN group");
        assert_eq!(token_group["count"], json!(2));
        assert!(
            token_group["fix_action"].is_null(),
            "a heterogeneous group must not offer one member's fix: {token_group}"
        );

        // A group whose members share one cause keeps its single button.
        let same = audit::audit_library(
            &[games[0].clone()],
            &serde_json::Map::new(),
            &adapters,
            dir.path(),
            false,
        );
        let group = same["groups"]
            .as_array()
            .unwrap()
            .iter()
            .find(|g| g["code"] == json!("INVALID_TOKEN"))
            .unwrap();
        assert_eq!(group["fix_action"]["kind"], json!("explain_token"));
        assert_eq!(
            group["fix_action"]["payload"]["invalid_tokens"],
            json!(["{alpha_core}"])
        );
    }

    #[test]
    fn launch_engine_starts_tracks_and_stops_real_process() {
        let dir = tempfile::tempdir().unwrap();
        let ready = dir.path().join("ready.sig");
        let go = dir.path().join("go.sig");
        let argv_file = dir.path().join("argv.txt");
        let save_file = dir.path().join("save.dat");
        let state_file = dir.path().join("state.sav");
        #[cfg(windows)]
        let script = {
            let p = dir.path().join("fake_game.cmd");
            std::fs::write(
                &p,
                format!(
                    "@echo off\r\necho %* > \"{}\"\r\necho ready > \"{}\"\r\n:loop\r\nif exist \"{}\" goto done\r\nping -n 1 127.0.0.1 >nul\r\ngoto loop\r\n:done\r\necho SAVE_OK > \"{}\"\r\n",
                    argv_file.display(),
                    ready.display(),
                    go.display(),
                    save_file.display(),
                ),
            )
            .unwrap();
            p
        };
        #[cfg(not(windows))]
        let script = {
            let p = dir.path().join("fake_game.sh");
            std::fs::write(
                &p,
                format!(
                    "#!/bin/sh\nprintf '%s\\n' \"$@\" > \"{}\"\nprintf ready > \"{}\"\nwhile [ ! -f \"{}\" ]; do sleep 0.02; done\nprintf SAVE_OK > \"{}\"\nfor arg in \"$@\"; do\n  if [ \"$arg\" = \"--arm-state\" ]; then\n    printf STATE_OK > \"{}\"\n  fi\ndone\n",
                    argv_file.display(),
                    ready.display(),
                    go.display(),
                    save_file.display(),
                    state_file.display(),
                ),
            )
            .unwrap();
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o755)).unwrap();
            }
            p
        };
        let app = openbox_runtime::AppState::new(
            Some(dir.path().join("data")),
            dir.path().to_path_buf(),
            Some("tok".to_owned()),
        );
        let mut st = openbox_core::default_state();
        st["games"].as_array_mut().unwrap().push(json!({
            "name": "Fake Game",
            "platform": "PC",
            "path": script.to_string_lossy(),
        }));
        app.store.save(&st).unwrap();
        let loaded = app.load_state().unwrap();
        let gid = loaded["games"][0]["game_id"].as_str().unwrap().to_owned();

        // 1. Signal-killed session MUST NOT map missing exit code to 0.
        let launched = start_game(&app, 0, &gid).unwrap();
        let lid = launched["launch_id"].as_str().unwrap().to_owned();
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        while !ready.exists() && std::time::Instant::now() < deadline {
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
        assert!(
            ready.exists(),
            "controlled child did not reach ready barrier"
        );
        assert!(!app.registry.is_empty());

        let ctrl = control_game_session(&app, &lid, "kill").unwrap();
        assert_eq!(ctrl["ok"], json!(true));
        for _ in 0..400 {
            if app.registry.is_empty() && app.is_session_finalized(&lid) {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(25));
        }
        assert!(app.registry.is_empty());
        let after = app.load_state().unwrap();
        assert_eq!(after["history"].as_array().unwrap().len(), 1);
        assert_ne!(
            after["history"][0]["exit_code"],
            json!(0),
            "killed session must never record clean exit 0"
        );
        assert!(
            !state_file.exists(),
            "unarmed launch must not produce state"
        );

        // 2. Clean armed launch synchronized via barrier produces save + state only when armed.
        let _ = std::fs::remove_file(&ready);
        let launched2 =
            start_game_with_extra_args(&app, 0, &gid, &["--arm-state".to_owned()]).unwrap();
        let lid2 = launched2["launch_id"].as_str().unwrap().to_owned();
        let deadline2 = std::time::Instant::now() + std::time::Duration::from_secs(5);
        while !ready.exists() && std::time::Instant::now() < deadline2 {
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
        std::fs::write(&go, b"go").unwrap();
        for _ in 0..400 {
            if app.registry.is_empty() && app.is_session_finalized(&lid2) {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(25));
        }
        assert!(app.registry.is_empty());
        assert!(
            save_file.is_file(),
            "controlled child must write known save"
        );
        #[cfg(not(windows))]
        assert!(state_file.is_file(), "armed launch must produce state file");
        let after2 = app.load_state().unwrap();
        assert_eq!(after2["history"].as_array().unwrap().len(), 2);
        assert_eq!(after2["history"][1]["exit_code"], json!(0));
    }

    #[test]
    fn wrapper_peeling_reaches_the_real_command_under_mangohud() {
        // RH-132: `wrap_launch_command` puts MangoHud inside Gamescope, so the
        // executable is `mangohud` until the wrappers are peeled. Opener detection
        // must still see the store client underneath.
        let mangohud_steam: Vec<String> = vec![
            "gamescope".into(),
            "-W".into(),
            "1920".into(),
            "-H".into(),
            "1080".into(),
            "--".into(),
            "mangohud".into(),
            "steam".into(),
            "steam://rungameid/440".into(),
        ];
        assert_eq!(
            tracking::effective_command(&mangohud_steam),
            &mangohud_steam[7..]
        );
        assert!(tracking::is_opener_or_detached_launch(&mangohud_steam));

        // A wrapper flag before the command (`mangohud --dlsym`) is skipped too.
        let with_flag: Vec<String> = vec![
            "mangohud".into(),
            "--dlsym".into(),
            "xdg-open".into(),
            "heroic://launch/gog/1".into(),
        ];
        assert_eq!(tracking::effective_command(&with_flag), &with_flag[2..]);
        assert!(tracking::is_opener_or_detached_launch(&with_flag));

        // `gamemoderun` is peeled the same way.
        let gamemode: Vec<String> = vec!["gamemoderun".into(), "lutris".into(), "lutris:x".into()];
        assert_eq!(tracking::effective_command(&gamemode), &gamemode[1..]);
        assert!(tracking::is_opener_or_detached_launch(&gamemode));

        // A wrapper with nothing after it keeps its own argv instead of emptying it.
        let bare: Vec<String> = vec!["mangohud".into()];
        assert_eq!(tracking::effective_command(&bare), &bare[..]);
        // A plain command is returned unchanged.
        let direct: Vec<String> = vec!["/games/celeste/Celeste".into(), "-f".into()];
        assert_eq!(tracking::effective_command(&direct), &direct[..]);
    }

    #[test]
    fn tracking_opener_detection_and_mode_resolution() {
        // Known URI openers and detached clients
        assert!(tracking::is_opener_or_detached_launch(&[
            "/usr/bin/xdg-open".into(),
            "heroic://launch/legendary/123".into(),
        ]));
        assert!(tracking::is_opener_or_detached_launch(&[
            "open".into(),
            "steam://rungameid/440".into(),
        ]));
        assert!(tracking::is_opener_or_detached_launch(&[
            "cmd.exe".into(),
            "/c".into(),
            "start".into(),
            "".into(),
            "steam://rungameid/440".into(),
        ]));
        assert!(tracking::is_opener_or_detached_launch(&[
            "gamescope".into(),
            "-W".into(),
            "1280".into(),
            "--".into(),
            "xdg-open".into(),
            "heroic://launch/gog/1".into(),
        ]));
        assert!(tracking::is_opener_or_detached_launch(&[
            "/usr/bin/flatpak".into(),
            "run".into(),
            "com.valvesoftware.Steam".into(),
            "steam://rungameid/10".into(),
        ]));
        // Ordinary direct executables stay direct child wait
        assert!(!tracking::is_opener_or_detached_launch(&[
            "/games/celeste/Celeste".into(),
            "--fullscreen".into(),
        ]));
        assert!(!tracking::is_opener_or_detached_launch(&[
            "/usr/bin/retroarch".into(),
            "-L".into(),
            "snes9x_libretro.so".into(),
            "/roms/smw.sfc".into(),
        ]));

        // Mode, delay, frequency, process_name clamping & game override
        let cfg = tracking::resolve_mode(
            &json!({
                "tracking_mode": "process_name",
                "tracking_delay": 999,
                "tracking_frequency": 0.1,
                "tracking_process_name": "  Celeste.bin  "
            }),
            &json!({"tracking_mode": "folder", "tracking_delay": 5}),
        );
        assert_eq!(cfg.mode, "process_name");
        assert_eq!(cfg.delay, 600);
        assert_eq!(cfg.frequency, 0.5);
        assert_eq!(cfg.process_name, "Celeste.bin");

        // PP-194: a blank per-game field must not shadow the global setting.
        for game in [
            json!({"tracking_delay": null, "tracking_frequency": null}),
            json!({"tracking_delay": "", "tracking_frequency": ""}),
            json!({"tracking_delay": "   ", "tracking_frequency": "  "}),
            json!({"tracking_delay": null, "tracking_frequency": ""}),
        ] {
            let cfg = tracking::resolve_mode(
                &game,
                &json!({
                    "tracking_delay": 15, "tracking_frequency": 5
                }),
            );
            assert_eq!(cfg.delay, 15, "{game}");
            assert_eq!(cfg.frequency, 5.0, "{game}");
        }
        // An explicit 0 is an override, not an absence.
        let cfg = tracking::resolve_mode(
            &json!({"tracking_delay": 0, "tracking_frequency": 0}),
            &json!({"tracking_delay": 15, "tracking_frequency": 5}),
        );
        assert_eq!(cfg.delay, 0);
        assert_eq!(cfg.frequency, 0.5); // clamped to the floor
        // Unset everywhere keeps the hard defaults.
        let cfg = tracking::resolve_mode(&json!({}), &json!({}));
        assert_eq!(cfg.delay, 0);
        assert_eq!(cfg.frequency, 2.0);

        // Opener folder resolution never falls back to opener's own directory (/usr/bin)
        let folders = tracking::resolve_tracking_folders(
            &json!({"path": "/usr/bin/xdg-open", "install_dir": ""}),
            true,
        );
        assert!(folders.is_empty());

        // Even in explicit `folder` mode, a known opener/detached client with empty install_dir
        // MUST NOT fall back to watching the opener's own non-system directory.
        let opener_dir = tempfile::tempdir().unwrap();
        let fake_heroic = opener_dir.path().join("heroic");
        std::fs::write(&fake_heroic, b"").unwrap();
        let baseline = tracking::prepare_tracking(
            &json!({
                "path": fake_heroic.to_string_lossy(),
                "install_dir": "",
                "tracking_mode": "folder",
            }),
            &json!({}),
            &[fake_heroic.to_string_lossy().into_owned()],
            &opener_dir.path().to_string_lossy(),
            None,
        );
        assert!(baseline.is_opener_launch());
        match baseline.effective_mode {
            tracking::EffectiveTrackingMode::Folder {
                folders,
                opener_launch,
            } => {
                assert!(opener_launch);
                assert!(
                    folders.is_empty(),
                    "explicit folder mode on an opener must never watch the opener's directory: {folders:?}"
                );
            }
            other => panic!("expected Folder mode, got {other:?}"),
        }
    }

    #[test]
    fn dll_core_validation_yaml_inline_map_and_audit_unscanned() {
        assert!(valid_core_name("snes9x_libretro.dll"));
        assert!(valid_core_name("mame2003_plus_libretro.so"));
        assert!(!valid_core_name("../evil_libretro.dll"));

        let parsed =
            parse_yaml_def("adapter_id: test\nmeta: {title: \"Foo, Bar: Baz\", flag: true}\n")
                .unwrap();
        assert_eq!(parsed["meta"]["title"], json!("Foo, Bar: Baz"));
        assert_eq!(parsed["meta"]["flag"], json!(true));

        assert_eq!(audit::public_summary(None, 42), json!({"scanned": false}));
    }

    #[test]
    fn start_game_rejects_same_game_during_save_finalization_but_allows_other_games() {
        let dir = tempfile::tempdir().unwrap();
        #[cfg(windows)]
        let noop_exe = {
            let p = dir.path().join("noop.cmd");
            std::fs::write(&p, "@echo off\r\nexit /b 0\r\n").unwrap();
            p
        };
        #[cfg(not(windows))]
        let noop_exe = {
            let p = dir.path().join("noop.sh");
            std::fs::write(&p, "#!/bin/sh\nexit 0\n").unwrap();
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o755)).unwrap();
            }
            p
        };
        let app = openbox_runtime::AppState::new(
            Some(dir.path().join("data")),
            dir.path().to_path_buf(),
            Some("tok-excl".to_owned()),
        );
        let mut st = openbox_core::default_state();
        st["games"] = json!([
            {"game_id": "g-1", "name": "Game One", "platform": "PC", "path": noop_exe.to_string_lossy()},
            {"game_id": "g-2", "name": "Game Two", "platform": "PC", "path": "/nonexistent-bin"}
        ]);
        app.store.save(&st).unwrap();

        let guard = app
            .registry
            .try_reserve_save_op(
                "g-1",
                "finalizing_backup",
                "lid-prev",
                "Finishing backup",
                true,
                None,
            )
            .unwrap();
        guard.attach_job("job-fin-1");

        // Same game is blocked with 409 SAVE_OPERATION_IN_PROGRESS + job_ids
        let err = start_game(&app, 0, "g-1").unwrap_err();
        assert_eq!(err.status, 409);
        assert_eq!(err.code, "SAVE_OPERATION_IN_PROGRESS");
        let detail = err.detail.unwrap();
        assert_eq!(detail["kind"], json!("finalizing_backup"));
        assert_eq!(detail["job_ids"], json!(["job-fin-1"]));

        // A different game is NOT blocked by g-1's per-game reservation
        let err_other = start_game(&app, 1, "g-2").unwrap_err();
        assert_ne!(err_other.code, "SAVE_OPERATION_IN_PROGRESS");

        drop(guard);

        // Verify start_game captures launch-time save_paths_fingerprint onto PostSessionEvent
        let save_dir = dir.path().join("saves_orig");
        std::fs::create_dir_all(&save_dir).unwrap();
        st["games"][0]["save_paths"] = json!([save_dir.to_string_lossy()]);
        app.store.save(&st).unwrap();
        let expected_fp = openbox_runtime::save_paths_fingerprint(&st["games"][0]);
        let seen_fp = std::sync::Arc::new(parking_lot::Mutex::new(None::<Option<String>>));
        let seen_fp_w = std::sync::Arc::clone(&seen_fp);
        app.set_post_session_hook(std::sync::Arc::new(move |_app, ev| {
            *seen_fp_w.lock() = Some(ev.save_paths_fingerprint.clone());
            None
        }));
        let _started = start_game(&app, 0, "g-1").expect("launch noop_exe");
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        let captured = loop {
            if let Some(fp) = seen_fp.lock().clone() {
                break fp;
            }
            assert!(std::time::Instant::now() < deadline);
            std::thread::sleep(std::time::Duration::from_millis(10));
        };
        assert_eq!(captured.as_deref(), Some(expected_fp.as_str()));
    }
}
