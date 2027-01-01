//! `openbox-server` entrypoint: headless library CLI, contract dumper, and loopback HTTP server.

mod library_cmd;

use std::fmt;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use openbox_emulators::gamescope::{
    OPENBOX_STEAM_GAME_ID, bigbox_launch_url, is_gamescope_guest, mark_process_windows, open_ui,
};
use openbox_http::handlers::launch::AUDIT_JOB_NAME;
use openbox_http::handlers::library_health::{SCAN_JOB_NAME, run_health_scan_for};
use openbox_http::{StranglerProxy, bind_loopback, dump_contracts_json, serve};
use openbox_integrations::deeplinks::{dispatch_uri, run_keyboard_launcher};
use openbox_integrations::themes::{ensure_stock_themes, write_native_background};
use openbox_integrations::tray_recent::{RECENT_LIMIT, write_recent_games};
use openbox_io::{append_diagnostic_line, bootstrap_env};
use openbox_metadata::deals::{deals_due, refresh_deals_pass};
use openbox_metadata::http::quote_path;
use openbox_metadata::media::{cancel_media_queue_worker, start_media_queue_worker};
use openbox_platform::{IS_LINUX, apply_macos_tool_path, resolved_data_dir};
use openbox_plugins::host::emit_plugin_event;
use openbox_runtime::AppState;
use openbox_runtime::commands::run_configured_commands;
use openbox_sync::backup::{
    AUTO_BACKUP_ITEMS, auto_backup_due, auto_backup_keep, create_backup, restore_backup,
};
use openbox_sync::library_health::{normalize_rescan_setting, rescan_due};
use openbox_sync::save_vault::{auto_vault_due, run_auto_vault_pass_with_registry};
use serde_json::json;
use tracing::field::{Field, Visit};
use tracing_subscriber::EnvFilter;
use tracing_subscriber::layer::{Context, SubscriberExt};
use tracing_subscriber::util::SubscriberInitExt;

struct MsgVisitor(String);

impl Visit for MsgVisitor {
    fn record_debug(&mut self, field: &Field, value: &dyn fmt::Debug) {
        if field.name() == "message" {
            self.0 = format!("{value:?}");
        } else {
            if !self.0.is_empty() {
                self.0.push(' ');
            }
            self.0.push_str(&format!("{}={value:?}", field.name()));
        }
    }

    fn record_str(&mut self, field: &Field, value: &str) {
        if field.name() == "message" {
            self.0 = value.to_owned();
        } else {
            if !self.0.is_empty() {
                self.0.push(' ');
            }
            self.0.push_str(&format!("{}={value}", field.name()));
        }
    }
}

struct OpenBoxLogLayer {
    data_dir: PathBuf,
}

impl<S: tracing::Subscriber> tracing_subscriber::Layer<S> for OpenBoxLogLayer {
    fn on_event(&self, event: &tracing::Event<'_>, _ctx: Context<'_, S>) {
        let mut visitor = MsgVisitor(String::new());
        event.record(&mut visitor);
        if visitor.0.is_empty() {
            return;
        }
        let level = event.metadata().level().as_str();
        let target = event.metadata().target();
        let line = if target == "openbox_server" {
            visitor.0
        } else {
            format!("[{target}] {}", visitor.0)
        };
        append_diagnostic_line(&self.data_dir, level, &line);
    }
}

fn init_logging(data_dir: &Path) {
    let default_level = if std::env::var("OPENBOX_DEBUG").is_ok_and(|v| !v.trim().is_empty()) {
        "debug"
    } else {
        "info"
    };
    let file_filter =
        EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new(default_level));
    let file_layer = tracing_subscriber::Layer::with_filter(
        OpenBoxLogLayer {
            data_dir: data_dir.to_path_buf(),
        },
        file_filter,
    );
    let stderr_opt = std::env::var("RUST_LOG").ok().and_then(|v| {
        if v.trim().is_empty() {
            None
        } else {
            EnvFilter::try_from_default_env().ok().map(|f| {
                tracing_subscriber::Layer::with_filter(
                    tracing_subscriber::fmt::layer()
                        .with_writer(std::io::stderr)
                        .with_target(true),
                    f,
                )
            })
        }
    });
    let _ = tracing_subscriber::registry()
        .with(file_layer)
        .with(stderr_opt)
        .try_init();
}

fn resolve_root_dir() -> PathBuf {
    if let Ok(env_root) = std::env::var("OPENBOX_ROOT")
        && !env_root.trim().is_empty()
    {
        return PathBuf::from(env_root);
    }
    if let Ok(cwd) = std::env::current_dir()
        && cwd.join("index.html").is_file()
    {
        return cwd;
    }
    if let Ok(exe) = std::env::current_exe() {
        for ancestor in exe.ancestors().skip(1) {
            if ancestor.join("index.html").is_file() {
                return ancestor.to_path_buf();
            }
        }
    }
    std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
}

fn main() {
    let argv: Vec<String> = std::env::args().skip(1).collect();

    if argv.iter().any(|a| a == "--dump-contracts") {
        let payload = dump_contracts_json();
        println!(
            "{}",
            serde_json::to_string_pretty(&payload).unwrap_or_else(|_| "{}".to_owned())
        );
        return;
    }

    if library_cmd::is_library_command(&argv) {
        std::process::exit(library_cmd::run(&argv, None));
    }

    let data_dir = resolved_data_dir();
    let root_dir = resolve_root_dir();

    if let Some(code) = handle_cli_flags(&argv, &data_dir, &root_dir) {
        std::process::exit(code);
    }

    if argv.iter().any(|a| a == "--game-mode") && !IS_LINUX {
        eprintln!("Game Mode needs gamescope and is only available on Linux.");
        std::process::exit(2);
    }

    let _ = std::fs::create_dir_all(&data_dir);
    ensure_stock_themes(&data_dir.join("themes"), &root_dir);
    bootstrap_env(Some(&data_dir));
    apply_macos_tool_path();
    init_logging(&data_dir);
    tracing::info!("OpenBox Rust server starting");
    if std::env::var("OPENBOX_ENABLE_V1_API").is_ok_and(|v| !v.trim().is_empty()) {
        tracing::warn!(
            "OPENBOX_ENABLE_V1_API is deprecated and retired in 3.0 (ADR 0091/0099); v1 routes are disabled."
        );
    }

    for rel in [
        "plugins/data",
        "plugins/credentials",
        "plugin-stats",
        "emulator-configs",
        "cache/steam",
    ] {
        let dir = data_dir.join(rel);
        let _ = std::fs::create_dir_all(&dir);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700));
        }
    }

    let requested_port: u16 = std::env::var("OPENBOX_PORT")
        .ok()
        .and_then(|s| s.trim().parse().ok())
        .unwrap_or(0);

    // Optional Strangler-Fig reverse proxy starts BEFORE Rust writes server.port/server.token
    // so Rust owns the published discovery files while sharing the exact same data_dir.
    let strangler = match StranglerProxy::spawn_if_enabled(&root_dir, &data_dir) {
        Ok(opt) => opt.map(Arc::new),
        Err(err) => {
            eprintln!("{err}");
            std::process::exit(1);
        }
    };

    let rt = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
        .expect("failed to start tokio runtime");

    rt.block_on(async move {
        let app = AppState::new(Some(data_dir.clone()), root_dir, None);
        // Webhook events are also published from OS threads (session
        // finalization), so the runtime handle is pinned at startup (RC-09).
        app.set_runtime_handle(tokio::runtime::Handle::current());
        app.register_cache_invalidate_hook(
            "discovery",
            Arc::new(openbox_discovery::discovery::clear_discovery_cache),
        );
        app.set_sync_hooks(
            Arc::new(openbox_sync::time_machine::capture_transaction_snapshot),
            Arc::new(openbox_sync::time_machine::record_transaction_hook),
        );
        // Register plugin metadata providers with the provider registry so
        // `plugin:<id>` keys reach `search_all` instead of being skipped (RH-168).
        openbox_plugins::providers::install_metadata_provider_bridge(
            app.data_dir.join("plugins"),
            app.root_dir.clone(),
            app.data_dir.join("metadata").join("launchbox.db"),
        );

        // Bootstrap canonical state (purge dev fixtures + merge emulator profiles from defs)
        let defs_root = app.root_dir.clone();
        let defs_data = app.data_dir.clone();
        let bootstrap = |st: &mut serde_json::Value| -> Result<(), openbox_store::StateError> {
            if let Some(games) = st
                .get_mut("games")
                .and_then(serde_json::Value::as_array_mut)
            {
                games.retain(|g| {
                    let demo = g
                        .get("demo")
                        .and_then(serde_json::Value::as_bool)
                        .unwrap_or(false);
                    let path = g
                        .get("path")
                        .and_then(serde_json::Value::as_str)
                        .unwrap_or("");
                    !demo && !path.contains("/tmp/openbox-screenshots/")
                });
            }
            let adapters = openbox_emulators::load_adapters(&defs_root, Some(&defs_data));
            let existing = st
                .get("profiles")
                .and_then(serde_json::Value::as_object)
                .cloned()
                .unwrap_or_default();
            let merged = openbox_emulators::merge_profiles_from_definitions(&existing, &adapters);
            if merged != existing
                && let Some(obj) = st.as_object_mut()
            {
                obj.insert("profiles".into(), serde_json::Value::Object(merged));
            }
            Ok(())
        };

        if let Err(err) = app.transact_state(bootstrap) {
            match &err {
                openbox_store::StateError::FutureVersion(_)
                | openbox_store::StateError::SchemaTooOld(_) => {
                    app.startup_errors.lock().push(err.to_string());
                }
                _ => {
                    app.startup_errors
                        .lock()
                        .push(format!("Library data could not be read: {err}"));
                    match app.store.recover() {
                        Err(rec_err) => {
                            app.startup_errors
                                .lock()
                                .push(format!("Recovery failed: {rec_err}"));
                        }
                        Ok(_) => match app.transact_state(bootstrap) {
                            Ok(_) => {
                                app.startup_errors.lock().push(
                                    "Library data was restored from the last-known-good backup."
                                        .to_owned(),
                                );
                            }
                            Err(init_err) => {
                                app.startup_errors.lock().push(format!(
                                    "Recovered library data could not be initialized: {init_err}"
                                ));
                            }
                        },
                    }
                }
            }
        }

        // Register post-session save-protection coordinator BEFORE reattached watchers start
        // (avoids reverse dependency from openbox-emulators to openbox-sync; ADR 0115 / Package C1).
        app.set_post_session_hook(Arc::new(|hook_app, ev| {
            let res = openbox_sync::post_session::coordinate_post_session_saves(
                hook_app,
                openbox_sync::post_session::PostSessionSaveInput {
                    game_id: ev.game_id.clone(),
                    launch_id: ev.launch_id.clone(),
                    reliable_exit: ev.outcome.is_confirmed_exit(),
                    unreliable_reason: ev.outcome.reason.clone().unwrap_or_default(),
                    expected_save_paths_fingerprint: ev.save_paths_fingerprint.clone(),
                },
            );
            Some(res.to_recap_patch())
        }));

        // Reconcile persisted active_sessions from previous run and refresh tray recent + theme bg
        let reconciled = if let Ok(state) = app.load_state_view() {
            let theme = state
                .get("settings")
                .and_then(|s| s.get("theme"))
                .and_then(serde_json::Value::as_str)
                .unwrap_or("");
            write_native_background(theme, &app.data_dir, &app.root_dir);
            let _ = write_recent_games(&app.data_dir, &state, RECENT_LIMIT);
            Some(openbox_emulators::reconcile_sessions_on_startup(&state))
        } else {
            None
        };
        if let Some((reattached, abandoned)) = reconciled
            && (!reattached.is_empty() || !abandoned.is_empty())
        {
            let mut combined = reattached.clone();
            combined.extend(abandoned);
            let _ = app.transact_local_state(move |st| {
                st["active_sessions"] = serde_json::Value::Array(combined);
                Ok(())
            });
            for sess in &reattached {
                if let Some(lid) = sess.get("launch_id").and_then(serde_json::Value::as_str) {
                    app.registry
                        .lock()
                        .running
                        .insert(lid.to_owned(), sess.clone());
                    openbox_emulators::spawn_reattached_session_watcher(&app, sess);
                }
            }
        }

        // Start durable media download queue worker
        start_media_queue_worker(Arc::clone(&app));

        // Run configured startup automation commands off the async executor
        if let Ok(state) = app.load_state_view() {
            let st_cmd = Arc::clone(&state);
            drop(tokio::task::spawn_blocking(move || {
                run_configured_commands(&st_cmd, "startup_commands");
            }));
        }

        // Startup maintenance check (on_startup health scan, due capsules/vault/deals/backup)
        let init_sched_app = Arc::clone(&app);
        drop(tokio::task::spawn_blocking(move || {
            run_maintenance_tick(&init_sched_app, true);
        }));

        // Background hourly maintenance scheduler (wakes immediately on shutdown)
        let sched_app = Arc::clone(&app);
        tokio::spawn(async move {
            let mut ticker = tokio::time::interval(Duration::from_secs(3600));
            ticker.tick().await; // skip immediate tick; startup pass above already ran
            loop {
                tokio::select! {
                    _ = sched_app.shutdown_notify.notified() => break,
                    _ = ticker.tick() => {
                        let app_ref = Arc::clone(&sched_app);
                        let _ = tokio::task::spawn_blocking(move || {
                            run_maintenance_tick(&app_ref, false);
                        })
                        .await;
                    }
                }
            }
        });

        // Background auto-import job (matching web_app.py JOB_MANAGER.submit("auto-import", ...))
        let auto_app = Arc::clone(&app);
        let _ =
            app.jobs
                .submit("auto-import", false, None, None, move |ctx| {
                    let mut delay_secs: u64 = 10;
                    let mut idle_delay: u64 = 10;
                    while !ctx.is_cancelled() {
                        let steps = (delay_secs * 5).max(1);
                        for _ in 0..steps {
                            if ctx.is_cancelled() {
                                return Ok(serde_json::json!({}));
                            }
                            std::thread::sleep(Duration::from_millis(200));
                        }
                        if ctx.is_cancelled() {
                            break;
                        }
                        let Ok(state) = auto_app.load_state_view() else {
                            delay_secs = (delay_secs * 2).min(300);
                            continue;
                        };
                        let settings = state.get("settings");
                        let folders: Vec<String> = settings
                            .and_then(|s| s.get("watch_folders"))
                            .and_then(serde_json::Value::as_array)
                            .map(|arr| {
                                arr.iter()
                                    .filter_map(|v| v.as_str().map(str::to_owned))
                                    .collect()
                            })
                            .unwrap_or_default();
                        let inspect_archives = settings
                            .and_then(|s| s.get("inspect_archives_on_import"))
                            .and_then(serde_json::Value::as_bool);
                        let relink_mode = settings
                            .and_then(|s| s.get("relink_moved_on_import"))
                            .and_then(serde_json::Value::as_str)
                            .map(str::to_owned);
                        let mut found = 0usize;
                        for folder in folders {
                            if ctx.is_cancelled() {
                                return Ok(serde_json::json!({}));
                            }
                            if let Ok(res) =
                                openbox_imports::state_imports::import_folder_path_detailed(
                                    &auto_app,
                                    &folder,
                                    false,
                                    None,
                                    relink_mode.as_deref(),
                                    inspect_archives,
                                    None,
                                )
                            {
                                found += res.added;
                            }
                        }
                        if found > 0 {
                            idle_delay = 10;
                            delay_secs = 10;
                        } else {
                            idle_delay = (idle_delay * 2).min(300);
                            delay_secs = idle_delay;
                        }
                    }
                    Ok(serde_json::json!({}))
                });

        emit_plugin_event(
            &app.data_dir.join("plugins"),
            "app_startup",
            None,
            None,
            Some(&app.root_dir),
        );

        let running = match bind_loopback(Arc::clone(&app), requested_port, strangler).await {
            Ok(srv) => srv,
            Err(err) => {
                eprintln!("{err}");
                std::process::exit(1);
            }
        };

        // Print tokenless loopback URL to stdout (flushed) for launchers & test harnesses
        let safe_url = format!("http://127.0.0.1:{}/", running.port);
        println!("{safe_url}");
        use std::io::Write;
        let _ = std::io::stdout().flush();
        tracing::info!("OpenBox web UI URL: {safe_url}");

        let force_game_mode = argv.iter().any(|a| a == "--game-mode");
        let guest = is_gamescope_guest(force_game_mode);
        let native_window = if argv.iter().any(|a| a == "--app-window") {
            true
        } else if argv.iter().any(|a| a == "--no-app-window") {
            false
        } else {
            !guest
        };
        let (win_w, win_h) = parse_ui_dimensions(&argv);
        if !argv.iter().any(|a| a == "--no-browser") {
            let launch_url = bigbox_launch_url(
                &format!("http://127.0.0.1:{}/?token={}", running.port, app.token),
                &argv,
            );
            let opened = open_ui(
                &launch_url,
                guest,
                force_game_mode,
                native_window,
                win_w,
                win_h,
            );
            if opened.get("mode").and_then(serde_json::Value::as_str) == Some("kiosk")
                && guest
                && let Some(browser_pid) = opened
                    .get("pid")
                    .and_then(serde_json::Value::as_u64)
                    .map(|p| p as u32)
            {
                let browser_name = opened
                    .get("browser")
                    .and_then(serde_json::Value::as_str)
                    .and_then(|s| Path::new(s).file_name())
                    .and_then(|s| s.to_str())
                    .unwrap_or("")
                    .to_owned();
                let class_hint = if browser_name.to_ascii_lowercase().contains("chrome") {
                    "google-chrome".to_owned()
                } else {
                    browser_name
                };
                let _ = std::thread::Builder::new()
                    .name("openbox-mark-windows".to_owned())
                    .spawn(move || {
                        let cls = (!class_hint.is_empty()).then_some(class_hint.as_str());
                        let _ = mark_process_windows(browser_pid, OPENBOX_STEAM_GAME_ID, cls);
                    });
            }
        }

        // Install SIGINT / SIGTERM graceful shutdown listener
        let shutdown_app = Arc::clone(&app);
        tokio::spawn(async move {
            wait_for_signal().await;
            shutdown_app.request_shutdown();
        });

        let serve_res = serve(running).await;

        // Graceful shutdown sequence matching web_app.py
        let running_ids: Vec<String> = app.registry.lock().running.keys().cloned().collect();
        for lid in running_ids {
            let _ = openbox_emulators::control_game_session(&app, &lid, "stop");
        }
        openbox_emulators::reap_sessions_for_shutdown(&app);
        let _ = cancel_media_queue_worker();
        emit_plugin_event(
            &app.data_dir.join("plugins"),
            "app_shutdown",
            None,
            None,
            Some(&app.root_dir),
        );
        app.shutdown_webhooks(Duration::from_secs(2)).await;
        app.jobs.cancel("auto-import");
        app.jobs.shutdown();
        // `shutdown()` only flips the cancel flags. A save-vault snapshot or a
        // backup restore that is already running has to notice the flag and
        // release its locks; exiting the runtime first abandons it mid-write.
        if !app.jobs.drain(Duration::from_secs(5)).await {
            tracing::warn!("in-flight jobs did not finish before shutdown");
        }
        app.registry.clear_save_ops();
        let _ = std::fs::remove_file(app.data_dir.join("server.token"));
        let _ = std::fs::remove_file(app.data_dir.join("server.port"));
        if let Ok(state) = app.load_state_view() {
            run_configured_commands(&state, "shutdown_commands");
        }
        if let Err(err) = serve_res {
            tracing::error!("{err}");
            std::process::exit(1);
        }
    });
}

fn parse_ui_dimensions(argv: &[String]) -> (Option<u32>, Option<u32>) {
    let mut width: Option<u32> = None;
    let mut height: Option<u32> = None;
    for (i, arg) in argv.iter().enumerate() {
        if (arg == "--fullscreen-width" || arg == "--width")
            && let Some(val) = argv.get(i + 1).and_then(|s| s.parse::<u32>().ok())
        {
            width = Some(val);
        } else if (arg == "--fullscreen-height" || arg == "--height")
            && let Some(val) = argv.get(i + 1).and_then(|s| s.parse::<u32>().ok())
        {
            height = Some(val);
        } else if let Some(rest) = arg.strip_prefix("--resolution=").or_else(|| {
            if arg == "--resolution" {
                argv.get(i + 1).map(String::as_str)
            } else {
                None
            }
        }) && let Some((w_str, h_str)) = rest.to_ascii_lowercase().split_once('x')
            && let (Ok(w), Ok(h)) = (w_str.trim().parse::<u32>(), h_str.trim().parse::<u32>())
        {
            width = Some(w);
            height = Some(h);
        }
    }
    (width, height)
}

fn queue_scheduled_scans(app: &Arc<AppState>) {
    let app_scan = Arc::clone(app);
    let _ = app.jobs.submit(SCAN_JOB_NAME, true, None, None, move |_| {
        run_health_scan_for(&app_scan)
    });
    let audit_state = app
        .jobs
        .snapshot(AUDIT_JOB_NAME)
        .get("state")
        .and_then(serde_json::Value::as_str)
        .unwrap_or("")
        .to_owned();
    if audit_state != "queued" && audit_state != "running" {
        let app_audit = Arc::clone(app);
        let _ = app
            .jobs
            .submit(AUDIT_JOB_NAME, true, Some("setup.scan"), None, move |_| {
                let st = app_audit.load_state().map_err(|e| e.to_string())?;
                let games = st
                    .get("games")
                    .and_then(serde_json::Value::as_array)
                    .cloned()
                    .unwrap_or_default();
                let profiles = st
                    .get("profiles")
                    .and_then(serde_json::Value::as_object)
                    .cloned()
                    .unwrap_or_default();
                let adapters = openbox_emulators::load_adapters(
                    &app_audit.root_dir,
                    Some(&app_audit.data_dir),
                );
                let game_count = games.len();
                let rep = openbox_emulators::audit::audit_library(
                    &games,
                    &profiles,
                    &adapters,
                    &app_audit.data_dir,
                    false,
                );
                app_audit.jobs.update_progress(
                    AUDIT_JOB_NAME,
                    json!({"current": game_count, "total": game_count, "phase": "audit"}),
                );
                openbox_emulators::audit::store_audit(&app_audit.data_dir, &rep)?;
                Ok(json!({"game_count": rep["game_count"], "totals": rep["totals"]}))
            });
    }
}

fn run_maintenance_tick(app: &Arc<AppState>, on_startup: bool) {
    let Ok(state) = app.load_state_view() else {
        return;
    };
    let _ = write_recent_games(&app.data_dir, &state, RECENT_LIMIT);
    let settings = state.get("settings").cloned().unwrap_or_else(|| json!({}));

    let has_locked = state
        .get("time_capsules")
        .and_then(serde_json::Value::as_array)
        .is_some_and(|arr| {
            arr.iter().any(|c| {
                c.get("opened_at")
                    .and_then(serde_json::Value::as_str)
                    .is_none_or(str::is_empty)
            })
        });
    if has_locked {
        let _ = app.transact_state(|st| {
            let _ = openbox_discovery::playerlog::unlock_due_capsules(st, None, None);
            Ok(())
        });
    }

    // The hourly scheduler skips its first tick, so this startup pass is the
    // only chance a session shorter than an hour has to run a due backup. The
    // due check keeps it cheap when nothing is scheduled.
    if auto_backup_due(&settings) {
        let items: Vec<String> = AUTO_BACKUP_ITEMS.iter().map(|s| (*s).to_owned()).collect();
        if let Ok(archive) = create_backup(
            &app.data_dir,
            &state,
            Some(&items),
            auto_backup_keep(&settings),
            false,
            2,
        ) {
            let now_iso = jiff::Timestamp::now().to_string();
            let _ = app.transact_local_state(move |st| {
                if let Some(root) = st.as_object_mut() {
                    let s = root
                        .entry("settings".to_owned())
                        .or_insert_with(|| json!({}));
                    if let Some(sm) = s.as_object_mut() {
                        sm.insert("last_auto_backup".into(), json!(now_iso));
                    }
                }
                Ok(())
            });
            let name = archive
                .file_name()
                .and_then(|s| s.to_str())
                .unwrap_or("")
                .to_owned();
            app.publish_webhook_event(
                "backup.created",
                &json!({"archive_name": name, "items": items}),
            );
        }
    }

    if auto_vault_due(&app.data_dir, &settings) {
        let vault_app = Arc::clone(app);
        let _ = app
            .jobs
            .submit("save-vault-auto", false, None, None, move |jctx| {
                let st = vault_app.load_state_view().map_err(|e| e.to_string())?;
                Ok(run_auto_vault_pass_with_registry(
                    &vault_app.data_dir,
                    &st,
                    Some(jctx.cancel_flag()),
                    Some(&vault_app.registry),
                ))
            });
    }

    if deals_due(&state, &settings) {
        let deals_app = Arc::clone(app);
        let _ = refresh_deals_pass(&app.data_dir, &state, &settings, None, move |updater| {
            deals_app
                .transact_state(|st| Ok(updater(st)))
                .map(|(_, val)| val)
                .map_err(|e| e.to_string())
        });
    }

    let has_games = state
        .get("games")
        .and_then(serde_json::Value::as_array)
        .is_some_and(|games| !games.is_empty());
    if has_games && app.registry.lock().running.is_empty() {
        let rescan_mode = normalize_rescan_setting(
            settings
                .get("health_rescan")
                .and_then(serde_json::Value::as_str)
                .unwrap_or("weekly"),
        );
        // A daily/weekly rescan that is due must not wait an hour for the first
        // scheduler tick; ``rescan_due`` already excludes the on_startup/off modes.
        let should_queue = (on_startup && rescan_mode == "on_startup") || rescan_due(&settings);
        if should_queue {
            queue_scheduled_scans(app);
        }
    }
}

fn handle_cli_flags(argv: &[String], data_dir: &Path, root_dir: &Path) -> Option<i32> {
    if argv.iter().any(|a| a == "--help" || a == "-h") {
        println!("Usage: openbox-server [OPTIONS]");
        println!("Options:");
        println!("  -h, --help                 Show this help message and exit");
        println!("  --no-browser               Start server without opening a browser window");
        println!("  --app-window               Open UI in a chrome-less app window");
        println!("  --no-app-window            Open UI in a regular browser tab");
        println!("  --bigbox                   Open straight into Big Box fullscreen mode");
        println!("  --game-mode                Force Steam Game Mode / Gamescope guest mode");
        println!("  --width, --fullscreen-width <px>   UI window width");
        println!("  --height, --fullscreen-height <px> UI window height");
        println!("  --resolution <WxH>         UI window resolution (e.g. 1280x800)");
        println!("  --play <id>                Launch a game by stable id or numeric id");
        println!("  --uri <uri>                Dispatch an openbox:// deep link URI");
        println!("  --launcher                 Run the keyboard quick launcher (rofi/wofi)");
        println!("  --backup [--items <list>] [--keep <n>]  Create a backup archive");
        println!("  --restore-backup <file>    Restore data from a backup archive");
        println!(
            "  --dump-contracts           Emit the canonical API/settings/catalog contract JSON"
        );
        return Some(0);
    }
    if let Some(pos) = argv.iter().position(|a| a == "--uri") {
        let Some(uri) = argv.get(pos + 1) else {
            eprintln!("Usage: openbox --uri openbox://search/quake");
            return Some(2);
        };
        return dispatch_uri(uri, data_dir, false);
    }
    if let Some(pos) = argv.iter().position(|a| a == "--play") {
        let Some(gid) = argv
            .get(pos + 1)
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
        else {
            eprintln!("Usage: openbox --play <game-id>");
            return Some(2);
        };
        let uri = format!("openbox://launch/{}", quote_path(gid));
        return dispatch_uri(&uri, data_dir, false);
    }
    for arg in argv {
        if arg.starts_with("openbox:") {
            return dispatch_uri(arg, data_dir, true);
        }
    }
    if argv.iter().any(|a| a == "--launcher") {
        return Some(run_keyboard_launcher(root_dir));
    }
    if argv.iter().any(|a| a == "--backup") {
        let items: Vec<String> = argv
            .iter()
            .position(|a| a == "--items")
            .and_then(|pos| argv.get(pos + 1))
            .map(|s| {
                s.split(',')
                    .map(|p| p.trim().to_owned())
                    .filter(|p| !p.is_empty())
                    .collect()
            })
            .unwrap_or_else(|| vec!["library".to_owned(), "settings".to_owned()]);
        let keep = argv
            .iter()
            .position(|a| a == "--keep")
            .and_then(|pos| argv.get(pos + 1))
            .and_then(|s| s.parse::<usize>().ok())
            .unwrap_or(0);
        let app = AppState::new(Some(data_dir.to_path_buf()), root_dir.to_path_buf(), None);
        let state = match app.load_state() {
            Ok(s) => s,
            Err(e) => {
                eprintln!("{e}");
                return Some(1);
            }
        };
        return match create_backup(data_dir, &state, Some(&items), keep, false, 2) {
            Ok(archive) => {
                println!("{}", archive.display());
                Some(0)
            }
            Err(e) => {
                eprintln!("{}", e.message);
                Some(1)
            }
        };
    }
    if let Some(pos) = argv.iter().position(|a| a == "--restore-backup") {
        let Some(archive) = argv.get(pos + 1) else {
            eprintln!("Usage: openbox --restore-backup <file>");
            return Some(2);
        };
        // A restore rewrites library.json and media/ in place. Unlike
        // --repair-library and --migrate-library this refused nothing, so it
        // could overwrite the state underneath a live server.
        if openbox_store::server_running(data_dir) {
            eprintln!("OpenBox is running. Quit OpenBox before restoring a backup.");
            return Some(3);
        }
        return match restore_backup(Path::new(archive), data_dir, None, false, true) {
            Ok(rep) => {
                println!("{}", serde_json::to_string_pretty(&rep).unwrap_or_default());
                Some(0)
            }
            Err(e) => {
                eprintln!("{}", e.message);
                Some(1)
            }
        };
    }
    None
}

async fn wait_for_signal() {
    #[cfg(unix)]
    {
        use tokio::signal::unix::{SignalKind, signal};
        let mut sigterm = signal(SignalKind::terminate()).ok();
        let mut sigint = signal(SignalKind::interrupt()).ok();
        tokio::select! {
            _ = async {
                if let Some(ref mut s) = sigterm {
                    s.recv().await;
                } else {
                    std::future::pending::<()>().await;
                }
            } => {}
            _ = async {
                if let Some(ref mut s) = sigint {
                    s.recv().await;
                } else {
                    std::future::pending::<()>().await;
                }
            } => {}
        }
    }
    #[cfg(not(unix))]
    {
        let _ = tokio::signal::ctrl_c().await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_ui_dimensions_supports_width_height_and_resolution_flags() {
        assert_eq!(
            parse_ui_dimensions(&["--resolution=1920x1080".to_owned()]),
            (Some(1920), Some(1080))
        );
        assert_eq!(
            parse_ui_dimensions(&[
                "--width".to_owned(),
                "1280".to_owned(),
                "--height".to_owned(),
                "800".to_owned(),
            ]),
            (Some(1280), Some(800))
        );
        assert_eq!(
            parse_ui_dimensions(&["--resolution".to_owned(), "2560X1440".to_owned()]),
            (Some(2560), Some(1440))
        );
    }
}
