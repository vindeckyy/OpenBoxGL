# Changelog

All notable changes to OpenBox are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [3.2.1] - 2026-12-30

### Security
- **Plugin, launch, export, and path-containment hardening (`crates/openbox-plugins`, `crates/openbox-http`, `crates/openbox-emulators`, `app/plugins.py`, `pkg/parity/`, `native/native_host_win.c`).** Contained `plugin_checksum` and `_legacy_plugin_checksum` to the plugins root without bypassing symlink/traversal/reserved-ID checks, tightened Windows `file://` local-target checks to require explicit drive-qualified paths (`C:\...`), validated media path settings (`library_music`, `bigbox_startup_video`, `platform_videos`) on write in Rust, blocked secret/linker variables (`LD_PRELOAD`, `LD_AUDIT`, `DYLD_*`) in `launch_env`, enforced XML general-entity resolution across importers, tightened SSRF/allowlist handling in Deal Radar and Gameyfin redirect cookie capture, and added symlink/escape guards across Save Vault, library sync, Flatpak grants, and exports.

### Fixed
- **Rust/Python parity and HTTP contract alignment (`crates/openbox-http`, `crates/openbox-discovery`, `crates/openbox-sync`, `crates/openbox-emulators`, `crates/openbox-cli`, `web_app.py`, `handlers/`, `app/`, `pkg/parity/`).** Added `continue_shelf`, `discovery`, `smart_collections`, and `ra_hardcore` to streaming `GET /api/v2/library` pages; mapped missing-game `GET /api/v2/memories` to `404 GAME_NOT_FOUND`; aligned `POST /api/v2/obs/attach` empty-body validation; standardized `403`/`429` `UNAUTHORIZED` / `request_id` envelopes and query-less problem `instance` paths; emitted node index `i` in Constellation when `id` is null; mapped `library-health-scan` to `library.health_scan` and `trail-rebuild` to `metadata.apply` consistently across Rust, Python, and SSE listeners; sorted artwork health deductions deterministically across both backends; matched Launch Audit job projection, progress counts, and missing-default-adapter detection; and fixed `get_db_connection()` mutating `journal_mode` on cached SQLite readers.
- **Importers, emulators, media queue, and metadata reliability (`crates/openbox-emulators`, `crates/openbox-imports`, `crates/openbox-metadata`, `crates/openbox-http`, `pkg/parity/`).** Added rollback and retracted-file cleanup on emulator definition pack updates, fixed RetroArch `screen_effect` / monitor / `-maximize` / `--appendconfig` generation, kept `_request_sources` across setup revalidation, switched Setup Wizard `files` source matching to multi-suffix helpers (`.p8.png`), unwrapped Heroic nested library arrays, fixed metadata match/media job drop guards and `replace_existing` format-2 safety backups, fixed Gameyfin/plugin storefront scan and import routing, and fixed `tray_recent`, `time_machine`, `repair`, `export`, `radio`, `picker`, `deals`, `netplay`, `deeplinks`, and `household` edge cases.
- **Frontend workflows, dialogs, and accessibility (`static/`, `themes/Harbor Light.css`, `index.html`).** Removed unsupported `media_allow_list` checkboxes/payload from Match Review (`FE-35`), sent `choose` on `possible` matches (`FE-36`), wired async `202` `waitForJob` across Setup/Settings/Metadata (`FE-30`, `FE-31`, `FE-34`, `FE-37`), updated `FACADE_ACTIVE` and `update_all` watching (`FE-38`), fixed `promptInput` signatures and manual playlist note edits (`FE-39`), fixed Game Editor Prev/Next modal guard, multi-browse `Name | ` formatting, focus filtering, `cancel` listeners, Command Palette deferred close, and popped-out Details scrolling/geometry (`FE-42`–`FE-48`), resolved Harbor Light and Launch Doctor contrast failures (`FE-49`, `FE-59`), fixed locale defaulting (`FE-50`), Time Machine `game_id` revert (`FE-51`), `game_id` casing (`FE-52`), health/DNA/activity SSE handling (`FE-53`–`FE-56`), `openSessions` replay (`FE-57`), fallback clip rendering (`FE-58`), `renderPlatformDetails` race (`FE-63`), ephemeral dialog cleanup (`FE-117`), and theme-switch listener cleanup (`FE-131`).
- **Launchers, native hosts, release workflow, and test stability (`openbox.sh`, `openbox-native.sh`, `openbox.ps1`, `openbox-native.ps1`, `scripts/install.ps1`, `scripts/build_macos_app.sh`, `native/native_host_win.c`, `.github/workflows/release.yml`, `tests/`).** Routed `--bigbox` and leading `--web` consistently across all 5 launchers, added `-All` to Windows `Get-Command` interpreter discovery, fixed `pipe_server_thread` shutdown handoff with `InterlockedExchangePointer`, fixed the macOS release installer artifact fallback, restored POSIX/Linux decorators on `test_staged_install_locale_endpoints`, enabled `[licenses.private]` in `deny.toml`, and hardened timing-sensitive tests in both Python and Rust.

## [3.2.0] - 2026-12-25

### Added
- **Continue shelf, pins, and bookmarks across desktop and Big Box (`static/continue_shelf.js`, `handlers/pins.py`, `crates/openbox-http/src/handlers/pins.rs`).** Added `POST /api/v2/library/pins` (414 public `/api/v2/*` routes + 4 `/api/host/*` routes = 418 total) storing up to 3 pinned games (`MAX_CONTINUE_PINS = 3`, 4th pin returns `409 PINS_FULL`) on a 6-title Continue shelf with optional `moment_id` bookmark pointers in `ui_state.continue_shelf` inside schema 7, `expected_revision` conflict detection (`409`), hidden-game rejection (`400 GAME_HIDDEN`) and read filtering, 3.1 schema-7 round-trip preservation, and a shared pure shelf selector driving both desktop and Big Box (Stage, Hybrid, and CoverFlow) with keyboard and remapped gamepad navigation.
- **Real process-boundary tracking and post-session hook (`crates/openbox-emulators`, `crates/openbox-platform`, `crates/openbox-runtime`).** Wired `tracking::resolve_mode` into `launch_engine.rs` supporting `original_process`, `process`, `folder`, and `process_name` modes with start-token PID-reuse/pre-existing rejection, early-exiting wrapper/URI-opener handoff to newly observed child processes under the game's actual install directory, bounded discovery and empty-grace windows distinguishing unobserved/ambiguous timeouts from clean closes, single-owner `launch_id` finalization, and a narrow `AppState` post-session callback hook (`PostSessionHook` / `PostSessionEvent` / `SessionExitOutcome`) wired at CLI bootstrap.
- **Cross-crate real child-process lifecycle & Quick Resume harnesses (`crates/openbox-parity-tests`).** Added `controlled_game` binary plus `tests/session_lifecycle.rs` and `tests/resume_lifecycle.rs` exercising real child processes, early-exiting wrappers, PID reuse, pause/resume, signals, reattachment, privacy parity, RetroArch/MAME capture and load, and live Flatpak `org.libretro.RetroArch` / `org.mamedev.MAME` flag probes on Linux x86_64.
- **Direct LaunchBox XML and ES-DE import entry points and whole-library matching (`static/imports.js`, `static/metadata.js`, `static/palette.js`, `crates/openbox-http/src/handlers/{imports,metadata}.rs`, `handlers/{imports,metadata}.py`).** Added **Import from LaunchBox** and **Import from ES-DE** to **Add games** and `Ctrl/Cmd+K` (`>`) with localized search keywords, 50-row paginated import review with action filters, compact token-verified Apply supporting plans larger than `64 KiB`, and explicit `scope: "library"` whole-library metadata matching on `POST /api/v2/metadata/matches/preview` with bounded batched commits that preserve completed batches on cancellation and advance bulk review acceptance past 200 items.
- **ADR 0118 and 3.2 upgrade guide (`docs/adr/0118-retain-python-fallback-through-3.2.md`, `docs/upgrade-3.2.md`).** Superseded ADR 0115 §6 to retain the Python source fallback (`OPENBOX_BACKEND=python`) and differential oracle (`scripts/diff_oracle.py`) through 3.2 while keeping all shipped release packages Rust-only, requiring one stable cross-host lifecycle cycle before a separate retirement ADR.
- **Reliability catalog rows 183–194 (`docs/reliability.md`).** Documented and test-pinned 12 new failure modes covering wrapper tracking, PID reuse/discovery timeout, recap privacy toggles, unsafe legacy RetroArch `-s` templates, corrupt/stale/Hardcore Quick Resume checkpoints, MAME nested `.sta` collection, partial/over-64 KiB Save Vault restores, per-game save serialization, Continue shelf pin races/hidden games, pinned Moment eviction protection, compact >64 KiB import plans, and whole-library batched metadata matching.

### Changed
- **Unified Quick Resume and Moment Resume launch path (`crates/openbox-emulators`, `crates/openbox-integrations/src/resume.rs`, `crates/openbox-http/src/handlers/{resume,moments}.rs`, `pkg/parity/parity_resume.py`).** Routed Moment Resume through `launch_engine` with pre-armed staging and independent checkpoint copies (never silently falling back to rolling Quick Resume state), switched bundled `emulator_defs/retroarch-*.yaml` (23 definitions) to isolated `--appendconfig {state_config}` (merging managed overrides with RetroArch's `|` delimiter), and changed `emulator_defs/mame-arcade.yaml` capture to `-autosave -state_directory {state_dir}` so normal Play boots cleanly while explicit Resume loads `-state {state_name}`.
- **Structured session recap save outcomes & Save Vault restore presentation (`static/recap.js`, `static/savevault.js`, `crates/openbox-http/src/handlers/{savevault,sessions}.rs`, `handlers/savevault.py`).** Post-session recaps now distinguish `off`, `skipped`, `running`, `saved`, `no_saves`, `partial`, `failed`, `cancelled`, and `unknown` per backup method; Save Vault restores serialize per game (`409 SAVE_OPERATION_IN_PROGRESS`), reject stale previews when roots or `save_paths` change, pre-check all payload hashes before modifying live saves, and preserve counts, failed-path samples, `safety_snapshot_id`, and `truncated: true` when results exceed `64 KiB`.
- **In-app What's New, Help, and 5 locales (`static/whatsnew.js`, `static/help.js`, `locales/{en,es,de,fr,pt}.json`).** Replaced stale 3.0 highlights and 1.17 intro copy with 3.2 "Pick Up & Play" cards carrying working destination actions (Continue shelf, Moments/bookmarks, Save History, direct LaunchBox/ES-DE imports, and Match entire library) and updated Help sections across all five languages.
- **Supply-chain dependency updates (`Cargo.lock`).** Resolved `cargo deny check` advisories while keeping all 15 workspace crates synchronized at `3.2.0`.

### Fixed
- **50,000-game SQLite FTS5 read-model write lock contention & discovery cache invalidation (`crates/openbox-store/src/sqlite_readmodel.rs`, `crates/openbox-runtime/src/app_state.rs`, `crates/openbox-http`, `crates/openbox-plugins/src/discovery.rs`, `pkg/parity/parity_plugin_discovery.py`).** Decoupled `SqliteReadModel` metadata and background FTS5 rebuild locks and extracted compact index rows before acquiring the DB mutex (bringing 50,000-game favorite writes to `556.9 ms` p95 from `8,210.6 ms`, bulk writes to `345.6 ms` p95 from `8,446.7 ms`, and peak RSS to `758.5 MB` from `1,460.5 MB`), cleared `DISCOVERY_CACHE` on library mutations, and omitted empty `discovery_names` maps consistently across Rust and Python.
- **Async metadata match preview `job_id` persistence and import review focus (`crates/openbox-http/src/handlers/metadata.rs`, `static/imports.js`).** Eliminated a TOCTOU race overwriting `job_id` during async match preview persistence and restored keyboard focus cleanly on import review dialog transitions.
- **Save Vault launch `save_paths` fingerprint, cancelled restore metadata, and ZIP restore truth guard (`crates/openbox-sync`, `crates/openbox-http/src/handlers/savevault.rs`, `handlers/savevault.py`, `static/savevault.js`).** Included game `save_paths` in preview fingerprints, preserved metadata on cancelled restores, closed a Python reservation leak on error paths, and guarded ZIP restore error reporting.
- **Pinned Moment eviction protection and deletion downgrade (`handlers/pins.py`, `crates/openbox-http/src/handlers/pins.rs`, `handlers/moments.py`, `crates/openbox-http/src/handlers/moments.rs`).** Exempted pinned Moments from rolling eviction and downgraded a pin to a standard game pin when its referenced Moment is deleted without deleting live saves or screenshots.

### Corrections to 3.1.0
Per [ADR 0064](adr/0064-changelog-truth-contract.md), the following confirmed defects in 3.1.0 are fixed in 3.2.0:
- **Native Rust Quick Resume capture loop was not wired on normal launches, and bundled RetroArch YAML `-s {state_path}` templates pointed battery SRAM at the savestate file.** Normal launches now arm isolated `--appendconfig` capture, clean exits collect and promote SHA-256-verified generations, and legacy `-s {state_path}` overrides or older signed definition packs are refused (`400`) before spawning.
- **Native Rust session tracking waited only on the direct child process.** URI openers (`xdg-open`, `open`, `cmd /c start`, `steam://`, `heroic://`) and wrapper scripts that exited early ended sessions immediately before the game finished writing its final save. Tracking now follows newly observed child processes under the game's install directory with start-token PID-reuse protection and bounded discovery timeouts.
- **Native Rust session close did not execute configured on-close Save Vault snapshots or ZIP save backups.** Enabling `save_vault_on_close` or `backup_on_close` under `openbox-server` previously produced no on-close backup; both now execute through the post-session hook on confirmed clean closes and surface truthful outcomes in the session recap.
- **Partial Save Vault restores (`counts.error > 0`) displayed a success toast.** The Save History dialog now surfaces partial failures clearly with error counts, a failed-file sample, and the retained `pre-restore` safety snapshot ID instead of reporting success.
- **Native Rust session recap producer bypassed `track_session_history` and `session_recap_enabled` privacy toggles.** Cached recaps, SSE broadcasts, and polling recovery now enforce both settings identically to `GET /api/v2/sessions/recap` and invalidate cached recaps when disabled, while keeping explicit save protection working when history tracking is off.
- **Python no-plan LaunchBox/ES-DE apply validated against a freshly computed token instead of the client's preview token.** Both Rust and Python compact Apply paths now verify the submitted preview token and source digest against the reparsed file and current library state, refusing stale or malformed requests with `409` without falling through.

## [3.1.0] - 2026-12-01

### Added
- **Rust daemon wiring and CLI flags (`crates/openbox-cli/src/main.rs`).** Wired `tracing-subscriber` file and stderr logging (`OPENBOX_DEBUG`, `RUST_LOG`), durable media queue worker startup and cancellation, `startup_commands` and `shutdown_commands`, startup and hourly maintenance ticks (tray recent games, due Time Capsules, scheduled health scans and launch audits, auto-backups, auto Save Vault passes, and Deal Radar polls), `--app-window`, `--no-app-window`, `--bigbox`, `--width`, `--fullscreen-width`, `--height`, `--fullscreen-height`, `--resolution`, and `--backup --keep <n>`.
- **Windows process-tree pause and resume (`crates/openbox-platform/src/process.rs`).** Implemented `suspend_resume_tree` using Win32 `TH32CS_SNAPTHREAD` with `SuspendThread` and `ResumeThread`.
- **Reattached session watchers and live session recaps (`crates/openbox-emulators/src/launch_engine.rs`).** Restarted `openbox-server` processes now spawn background watcher threads for surviving sessions reconciled via `process_command_argv`, track pause durations (`PAUSE_TRACKERS`) to exclude paused time from playtime, and compute live `screenshots_taken`, RetroAchievements `ra` deltas, `resume_state_available`, and `capture` script flags in session recaps.
- **Gamescope window tagging and browser launcher (`crates/openbox-emulators/src/gamescope.rs`).** Added `open_ui`, `resolve_kiosk_browser`, `resolve_app_window_browser`, `kiosk_command`, scrubbed host environment execution, and `xprop` `STEAM_GAME` window tagging.
- **Typed external HTTP options (`crates/openbox-metadata/src/http.rs`).** Introduced `HttpRequestOpts { timeout_secs, max_bytes }` and a shared pooled SSRF-hardened client (`POOLED_PUBLIC_CLIENT`) plus a dedicated no-proxy `LOOPBACK_CLIENT` in `crates/openbox-integrations/src/deeplinks.rs`.

### Changed
- **Repository layout consolidation (ADR 0117).** Moved 28 flat runtime Python modules into `app/` (`runtime_modules.txt` entries updated to `app/*.py`), native host sources and `openbox.ico` into `native/`, `openbox.desktop`, `openbox.metainfo.xml`, and `io.openbox.GameLauncher.yml` into `packaging/`, and `build_appimage.sh` + `run_all_tests.sh` into `scripts/`, keeping `web_app.py`, `index.html`, `openbox.svg`, `openbox-release.pub`, and launcher scripts at the repository root. Updated `crates/openbox-plugins/src/host.rs` (`locate_runner_v2`), `scripts/build_macos_app.sh` (`$share/app/plugin_runner_v2.py`), `scripts/install.ps1` (`app/updates.py`), release workflows, Python-bridge Rust tests, and `scripts/ui_smoke.sh` to resolve `app/`.
- **Lazy 64 KiB file streaming and non-blocking HTTP dispatch (`crates/openbox-http`).** Updated `send_file` to stream via `Body::from_stream` in `64 KiB` chunks instead of reading entire files into RAM, offloaded synchronous GET/POST handlers onto `tokio::task::spawn_blocking` under a 30-second `REQUEST_TIMEOUT` (`504 REQUEST_TIMEOUT` / `500 INTERNAL_ERROR`), and bounded `/api/v2/netplay/lobby` and `/api/v2/emulators/defs/*` with the same 30-second timeout.
- **Persistent FTS5 SQLite read model (`crates/openbox-store/src/sqlite_readmodel.rs`).** Replaced per-write thread spawning and full-table `SELECT raw_json` scans with a single persistent `Condvar` rebuild worker (`750 ms` debounce, `5,000 ms` max wait, live `pending`/`rebuilding` status), `PRAGMA busy_timeout=5000`, `games_fts MATCH` ordered by `bm25`, escaped SQL `LIKE ... ESCAPE '\'` fallback, and automatic enablement at `SQLITE_AUTO_THRESHOLD` (5,000 games) in `AppState`.
- **Documentation, screenshots, dev dependencies, and CI stability.** Refreshed OpenBox 3.0 screenshots and README/docs alignment (`d9a70e9`, `ee1b6a9`, `3ed9a7f`), bumped dev-only `ruff` (`0.17.6`) and `coverage` (`7.17.5`) in `requirements-dev.txt`, pointed CI `perf-20k` at `release/1.19.1`, expanded macOS launch-engine registry drain wait to 10 seconds (`200` polls), retried `scripts/ui_smoke.cjs` preset-clear clicks while facet counts arrive, and expanded `scripts/diff_oracle.py` coverage.

### Fixed
- **Library projection and integrity report parity (`crates/openbox-http`, `crates/openbox-store`, `crates/openbox-cli`).** Matched Python `project_game` (`pkg/state/cache.py`) for `store_installed` (probing `path_exists` and `install_dir` when `steam_app_id` and `install_dir` are set, otherwise `path_exists`) and `playable` across store-backed entries (`store_catalog`, Steam, Heroic, Gameyfin) when local paths or `install_dir` are missing, keeping `steam_installable` and `steam_repairable` accurate. Updated `check_library` (`library_v7.rs`) to return `{severity, count, examples}` category objects matching `pkg/state/library_v7.py` and `static/library_storage.js` (preserving full `count` while capping `examples` at 20, mapping `LIBRARY_ROOT_MISSING` tokens to `library_root_missing` with raw `{gid}: {p}` examples, keeping `schema_outdated` warnings and `"absolute"` `path_mode` fallback, and checking Unix readability for `game_path_unreadable`), and wired live `save_vault` summaries (`vault_summary_readonly`) into `/api/v2/library/integrity` and `openbox-server --check-library`.
- **Double-launch races and supervisor thread failure (`crates/openbox-emulators/src/launch_engine.rs`).** Reserved an atomic `"starting"` entry in `AppState::registry` before resolving/spawning a launch, cleaned up the sentinel on validation/spawn failure, and spawned the session supervisor thread before announcing session start or incrementing play count.
- **State store lock ordering and backup durability (`crates/openbox-store`).** Fixed `JsonStateStore::load_readonly_locked` TOCTOU/lock gaps, honored `is_library_frozen()`, fsynced `.bak` temp files, and kept `thread_lock` and `file_lock` across `recover()` and `migrate_primary_to_v7()` to eliminate deadlocks under concurrent recovery and migration.
- **HTTP parity, duplicate routes, and graceful shutdown (`crates/openbox-http`, `crates/openbox-runtime`).** Removed a duplicate `/api/v2/steam/action` arm in `imports.rs`, routed `/api/v2/highscores` to `read_local_highscores`, wired `/api/v2/emulators/dependencies` and plugin `emulator_settings` sections in `handlers/emulators.rs`, changed unscanned `/api/v2/launch/audit` summaries to `{"scanned": false, "job": null}`, enforced weak `W/` `If-None-Match` and `400 RANGE_PARSE_ERROR`, returned `405` + `Allow: GET, POST`, returned `404 HTTP_404` on missing theme assets, applied `find_game_index_strict` (`400 BAD_REQUEST`) across strict game mutations, and added `SseHub::shutdown()`, active connection draining, and 2-second `WebhookDispatcher::shutdown` draining.
- **Strangler proxy and job/SSE reliability (`crates/openbox-http/src/strangler.rs`, `crates/openbox-runtime`).** Read strangler startup stdout on a helper thread with a 20-second timeout, appended multi-value response headers, exempted `auto-import` from foreground worker semaphore permits, pruned `JobManager` `history`/`cancel_flags`/`inflight` collections, preserved slow SSE subscribers on full queues, and stripped `\r`/`\n` in SSE JSON payloads.
- **Swapped HTTP helper arguments and external-tool timeouts.** Fixed swapped `timeout`/`max_bytes` arguments in `crates/openbox-integrations/src/updates.rs` and `crates/openbox-plugins/src/catalog.rs`, and replaced blocking `.output()` calls with `run_command_timeout` (with Unix `setpgid(0, 0)` process-tree cleanup and concurrent pipe drain) across `7z`, Flatpak, `mame -listxml`, `hi2txt`, `ryzenadj`, `ludusavi`, `hoard`, `pgrep`, and screenshot capture.
- **Windows, macOS, YAML, and Flatpak probing parity.** Replaced Windows `cmd /C start` with direct Win32 `ShellExecuteW` (enabling `Win32_UI_WindowsAndMessaging` in `Cargo.toml`, `e75a988`), added `CREATE_NO_WINDOW` to `taskkill`, treated `ERROR_ACCESS_DENIED` as alive in `process_alive`, added `.dll` core matching in `CORE_FILE_RE`, fixed `windows_normcase_normpath` for `\\?\UNC\...`, `\\?\C:\...`, volume prefixes, and bare `\\server\share`, applied `apply_macos_tool_path()` at CLI startup, replaced magic `proc_pidinfo` offsets on macOS with typed `libc` structs, fixed YAML escaped quotes and quoted commas in `defs.rs`, preserved adapter ordering and platform lists in `emulator_status`, implemented real Flatpak `version_probe`, and cached `bwrap` sandbox checks.
- **Identity, rounding, sync, Gameyfin, and UTF-8 parsing.** Treated empty `[]` and `{}` fields as empty strings in `stable_game_id`, switched milestone percentages and hour formatting to half-to-even `round_ties_even()`, defaulted Cloud Sync `favorite` to `false`, initialized `library_sync` metadata in no-op Time Machine transactions, fixed Gameyfin case-insensitive `Content-Type` matching and restricted re-login to `401`/`403`, and replaced unsafe byte-index string slicing on non-ASCII inputs across discovery and metadata parsers.

### Security
- **HTTP Host, path traversal, and token redaction (`crates/openbox-http`).** Hardened `is_loopback_host` against malformed ports and bracketed IPv6 hosts (`[::1]evil`, `localhost:evil`, port `0`), stripped `token` query parameters from RFC 9457 `instance` URIs, blocked backslashes, NUL bytes, and `.` / `..` on `/static/` and `/locales/` with `canonicalize` root containment, and bounded `AuthRateLimiter` map growth.
- **Expanded SSRF, redirect, and webhook DNS protections (`crates/openbox-io`, `crates/openbox-runtime`).** Blocked deprecated IPv4-compatible IPv6 (`::a.b.c.d`), `0100::/64`, Teredo (`2001::/32`), `2001:2::/48`, and `2001:20::/28`, enforced `.no_proxy()` and `validate_public_url_target` on redirect hops, and validated webhook targets asynchronously (`validate_webhook_async`).
- **Archive, backup, save, opener, and cache boundaries.** Enforced cumulative `max_total_bytes` with partial-file cleanup and Windows/macOS case-insensitive duplicate entry checks in `safe_zip_extract`, serialized `7z` extraction with `.lock` files, bounded `backup.rs` (`1 MiB` manifest, `4 GiB` member, `32 GiB` total) and `saves.rs` (`32 GiB` total), restricted `open_url` to `http://` and `https://`, prefixed leading `-` Unix `open_path` targets with `./`, sanitized Gameyfin `Content-Disposition` filenames, validated `game_id` in `ra_cache_snapshot`, and rejected `\r`/`\0` in desktop entry exec paths.

## [3.0.0] - 2026-11-19

### Added
- **Native Rust backend (`openbox-server`, ADR 0115).** Migrated all 170 runtime Python modules and all 417 HTTP endpoints (413 public `/api/v2/*` routes + 4 `/api/host/*` native-window routes) into a standalone Rust workspace (`crates/`). Linux AppImages (x86_64 and aarch64), Linux Flatpak, Windows portable zips (x86_64 and ARM64), and the universal macOS `.app` bundle ship the native `openbox-server` binary directly with zero bundled CPython runtime while keeping `library.json` schema 7 100% compatible with 2.1.x.
- **50,000-game scale graduation (ADR 0116).** On the Rust backend, 50,000-game benchmarks finish at 468.8 MB RSS (2.73x lower than Python's 1,281.9 MB and well below the 1,500 MB budget), 560.4 ms favorite write p95 (5.27x faster), and 345.9 ms bulk write p95 (8.39x faster), beating Python on every server endpoint across 10k, 20k, and 50k games (up to 5,867x faster on media serving, 142.1x faster on Explorer facets, and 82.6x faster on delta search). Formal supported scale graduates from 20,000 to 50,000 games while keeping `library.json` canonical.
- **Desktop UI and usability polish.** Compact single-row library header with Display popover, auto-hidden drag-and-drop banner, dismissible compact Jump back in strip, auto-collapsing empty Details pane with close button and Escape shortcut, promoted Settings button in the top bar, searchable 3-column Tools menu fitting all 41 tools without scrolling, streamlined Game Details with collapsible More actions/Save management/Launch check and no blank dash facts, reordered sidebar with collapsed More filters, sequential 1-6 Guided Setup steps, 2-column Edit Game Basics layout, sticky-footer Filters drawer, 1-click Surprise Me instant picks, sticky-search Settings dialog with isolated Danger Zone, top-positioned card star ratings, cleaner List view, calmer Activity drawer, and Big Box Exit button with fixed portrait cover framing.
- **An upgrade guide.** `docs/upgrade-3.0.md` covers schema 6, schema 1-5, plugin API v2, and the Python 3.11 floor for source/plugin runs. A 2.1 build can still open a 3.0 library.
- **Save Vault (ADR 0109).** Indexed, SHA-256-verified snapshots of game saves triggered manually, on session close (`save_vault_on_close`), or on schedule (`save_vault_auto_days`) through `/api/v2/saves/vault*` and a tabbed Save History dialog, with mandatory pre-restore safety snapshots (`trigger:"pre-restore"`, exempt from pruning), automatic exclusion of shared emulator roots, `>= 5 GiB` disk warnings, `512 MiB` / `5,000`-file bounds, and self-healing `index.json` rebuilds. Excluded from `BACKUP_ITEMS`.
- **Achievement Trail (ADR 0110).** Offline RetroAchievements analytics over `cache/retroachievements/` via `/api/v2/ra/trail*` with signature-keyed `cache/trail.json` stale-while-rebuild (`>250` files), 8-week ISO velocity bar charts, confidence-rated ETAs, cheapest-first next-up queues, explicit cancellable refresh jobs, and additive `id`/`date_earned`/`date_earned_hardcore` fields on `retroachievements.py::game_progress` (old date-less caches degrade with an explicit notice).
- **Deal Radar (ADR 0111).** Opt-in (`deals_enabled=false` by default) Steam price watchlist and manual entry tracker via `/api/v2/deals*`, hard-restricted to `https://store.steampowered.com` on requests and HTTP redirects, weekly poll default (`168 h`), unwatch history purge, and durable `last_notified_price_cents` deduplication immune to `CAP=200` feed eviction.
- **Player's Log — Time Capsules & Milestone Cards (ADR 0112).** Server-redacted sealed notes/questions (`time_capsules`) unlocking once at local midnight via durable `opened_at` startup/hourly sweeps plus `/api/v2/capsules*`, alongside 9 deterministic library/game milestone kinds (`/api/v2/insights/milestones`) with binary-searched crossing dates and offline 1200×630 PNG card export via a shared canvas renderer refactored out of `static/moments.js`.
- **Backlog Itinerary (ADR 0113).** Advisory multi-week play schedule stored in `state["itinerary"]` via `/api/v2/itinerary*`, featuring `quick-wins`, `comeback`, and `raided` strategies, IGDB (`cache/igdb/`, bounded concurrency-2 job) → own-history (`>= 3` samples) → labeled `8.0 h` default estimation with RetroAchievements progress refinement, derived `done`/`on_track`/`behind`/`stale` live statuses, and `done`-pinning replanning.
- **Settings & contracts.** Eight new `KNOWN_SETTINGS` (`save_vault_enabled`, `save_vault_keep`, `save_vault_on_close`, `save_vault_auto_days`, `deals_enabled`, `deals_poll_hours`, `deals_min_drop_pct`, `deals_store_cc`), six typed OpenAPI schemas (`docs/openapi.json`), compat report `save_vault` + `deals` disclosures, and 12 tested `docs/reliability.md` rows (`170–181`).

### Changed
- **Opening a library does not migrate it.** Schema 7 opens. Schema 6 and older raise `STATE_SCHEMA_TOO_OLD` and the file is left unchanged. `openbox --migrate-library` is the only writer that upgrades a schema 6 library. Schema 1–5 names OpenBox 2.1 as the build that can bring the library forward.
- **Python 3.11 is the floor.** Source launches and Python v2 plugins on 3.10 stop before bind. CI runs 3.11 and 3.12. The release container stays `ubuntu:22.04` to compile `openbox-server` and `native_host` with a `GLIBC_2.35` floor and zero bundled CPython.
- **State machines are declared once (ADR 0107).** `pkg/state/machines.py` lists every lifecycle (operations, legacy jobs, facades, sessions, previews, storefront scans, media queue, and the declared-only UI machines) with its states and allowed transitions; the operation service validates against that table, and the UI pollers share one set of job-state literals instead of re-declaring them. `legacy_job` is exposed only through `/api/v2/jobs`.

### Removed
- `openbox --rollback-library`. The command exits 4, changes no file, and names OpenBox 2.1.0 as the build that restores `library.v6.backup.json`. Existing backup files are left in place. The HTTP route stays registered and returns `409` `ROLLBACK_REMOVED`.
- The plugin API v1 runner. A manifest must set `"api_version": 2`. A missing version and an explicit `1` fail with `PLUGIN_API_RETIRED`. `plugin_runner.py` is gone.
- Python 3.10 runtime support.

### Fixed
- A schema 6 library no longer stops startup before the window can explain `STATE_SCHEMA_TOO_OLD`. Recovering a schema 6 backup writes `library.v6.backup.json` first. An interrupted migration report is finished on the next open, and a leftover marker does not rewrite a report that already exists.
- Plugin ids `data`, `credentials`, and `plugins-state.json` are rejected. Sandboxed plugins cannot set `LD_*` or `DYLD_*` on an emulator, cannot read a data directory that sits inside the application tree, and cannot import a storefront row whose launch command is a shell or a system binary.
- Media downloads refuse private, link-local, multicast, and NAT64 addresses, including a redirect onto one. ScreenScraper and SteamGridDB media URLs use that check.
- Title duplicate matching no longer treats "Assassin's Creed" and "Revelations", or "Super Mario" and "Super Mario World", as the same game. Disc grouping understands `(Disc 1 of 3)` and does not merge `Hillside 1` with `Hillside 2`. MAME clones that share a parent zip stay separate. A file-root save restore cannot overwrite a sibling file.
- Search matches a word in the middle of a title. A hash such as `#/q/game/game/42` keeps the selection. Holding Enter in Big Box launches once. Statistics sync keeps other devices' records. Backups redact the museum kiosk PIN. MAME is launched with `-rompath` and the set name. `open` / `xdg-open` no longer ends the session the moment the opener returns.
- Starting a metadata database sync while auto-match is running no longer wipes the match's visible progress, and vice versa: `/api/metadata/status` reports the sync as `job` and the match as `match_job`.
- The Launch Audit keeps its run button in the running state when a run is `cancelling`, instead of offering a rerun mid-cancellation.

## [2.1.0] - 2026-11-02

### Added
- **Media checksum toggle.** Settings > Library > Record media checksums controls whether downloads and captures are recorded in `media/manifest.json`. Turning it off skips manifest writes and media hashing; the integrity report says the manifest is disabled instead of reporting every file as untracked.
- **A v2 jobs panel.** Background jobs and export polling read `/api/v2/jobs` list/cursor rows. The legacy job-name map is gone.
- **Retired-surface errors.** API clients that still call `/api/v1`, an unversioned path, or a legacy native-host name receive a `410` problem document with the replacement path.

### Changed
- **The public API is `/api/v2` only.** Unversioned public `/api/*` paths are private implementation aliases and are no longer dispatched. `/api/host` is the only native-host channel. `OPENBOX_ENABLE_V1_API` is ignored with a startup warning.
- **Backups write format 2 only.** Format 1 archives still restore. New format 1 writes return `BACKUP_FORMAT_RETIRED`; use a 2.0.x build for a 1.19-compatible export.
- **Every frontend API URL is versioned.** Covers, theme CSS, theme sounds, RA badges, documents, platform videos, startup videos, and the reader now use `/api/v2`; the unversioned request path is no longer a second way in.
- **Flatpak runtime 51.** The manifest moved from runtime 49 to 51; `libwebkit2gtk-4.1.so.0` is present, and a full `flatpak-builder` bundle build and install was verified. The macOS notarization claim remains conditional on real Developer ID evidence.
- **Python 3.10 is deprecated.** It still works in 2.1 and remains in CI; 3.12 is recommended, and removal is planned for 3.0.

### Removed
- `/api/v1/*` and the `OPENBOX_ENABLE_V1_API` bridge (ADR 0103).
- Unversioned public `/api/*` dispatch, including `/api/jobs` and the legacy host names `/api/launch`, `/api/shutdown`, and `/api/native/capabilities`.
- Backup format 1 write support (the 1.19-compatible export). Format 1 reads remain.
- `contracts.py` and the v1 contract generator, which no longer described a live surface.

### Fixed
- **Deep-link readiness probes a real route.** `openbox://` dispatch checks `GET /api/v2/version` instead of a `GET /api/health` route that only exists as `POST`, so an already-running server is detected and a second server is not started.
- **Media manifest toggle has an effect.** The setting now controls record, verify, and repair.
- **Decorator-only routes load when the server is started as a script.** `python web_app.py` now registers `/api/v2/version`, the native host routes, and other decorator-only routes instead of importing a second copy of `web_app`; `tests/test_script_entrypoint.py` pins it.
- **Docs and version surfaces agree.** `release.sh` uses the polished release notes, and the version-sync gate checks the release-notes heading and the docs index shipped-release line.

### Deprecated
- `openbox --rollback-library` remains available in 2.1 and is planned for removal in 3.0.
- Python 3.10 support (removal in 3.0).

### Security
- Retired paths authenticate before they return their `410`, so an unauthenticated caller still receives `403`.
- The v1 bridge can no longer be re-enabled by an environment variable.

## [2.0.0] - 2026-10-31

### Added
- Settings > About has a short support line and a Buy me a coffee button. The repository shows a Sponsor button, and the AppStream metadata includes a donation URL.
- **Portable library (ADR 0090).** Game paths can live under one library folder and be stored as `@library/...` tokens. Settings > Library > Move library previews a move, rebases the paths after you move the folder, and refuses a stale preview (`MOVE_PLAN_STALE`). Changing the folder or the path mode outside that flow is refused.
- **Library maintenance commands.** `openbox --check-library`, `--repair-library`, `--migrate-library`, and `--rollback-library` run without starting a window. `GET /api/v2/library/integrity` serves the same report.
- **Version endpoint.** `GET /api/v2/version` reports the app, API, state schema, plugin API, backup format, and sync format versions.
- **Backup format 2 (ADR 0093).** New backups record a SHA-256 for every file, and restore refuses a corrupt or unlisted file before writing anything. A 1.19-compatible export is available.
- **Problem-details errors.** API errors are `application/problem+json` with `type`, `title`, `status`, `detail`, `code`, `retryable`, and `request_id`. The `error` field is kept.
- **Library integrity check.** Settings > Library > Check integrity reports missing, unreadable, and outside-folder game paths, plus media files that were changed, deleted, or added behind the app's back. Nothing is changed by a check; the repair command rebuilds the media manifest.
- **Media manifest.** Downloads and captures are recorded in `media/manifest.json` with their size, mtime, and SHA-256, so the integrity check can tell a changed file from an untouched one.
- **Compatibility report.** Settings > About > Show compatibility report lists the library format, each theme's token fallbacks, which backups restore on which version, unknown settings keys, the public API and host channel, and the sync folder. The report is the same on every run.
- **Restore results.** A restore reports every archive member: whether its hash was checked and whether this restore wrote it.
- **Extra-app paths move with the library.** Extra apps, versions, and documents under the library folder are stored as tokens and are rebased by a move, like the game path.
- **Plugin API v2 (ADR 0092).** A plugin may declare `"api_version": 2`, the oldest OpenBox that serves it (`min_openbox`), and the events it subscribes to. A v2 plugin is served by a JSON Lines runner with a 4 MiB output cap, and the host services it can ask for are versioned and read-only. A v1 plugin keeps the v1 runner and the v1 payloads unchanged; the v1 runner goes in 3.0. `docs/plugin-api-v2.md` is the reference, and `plugins/openbox.sample-v2/` is a working sample.
- **Windows ARM64 release lane (ADR 0095).** The release workflow builds `OpenBox-arm64-windows.zip` and `OpenBox-arm64-windows-native-host.exe` on `windows-11-arm`, and `scripts/install.ps1` resolves arm64 and selects that asset.
- **macOS notarization machinery (ADR 0094).** `scripts/notarize_macos.sh` and the hardened-runtime entitlements are in the tree, so a maintainer with the secrets can notarize. The shipped `OpenBox.app` remains ad-hoc signed — the first-run Gatekeeper step is unchanged.
- **OpenAPI document (W2-08).** `docs/openapi.json` is generated from the route registry and `scripts/api_schemas.py`, and `scripts/check_openapi.py` gates it in `make check`.

### Changed
- **2.0 readiness on the first launch.** The migration gate lists what needs a look before the upgraded library is used: a theme with a token the app does not know, a plugin with an API version this build does not serve, a missing sync folder, an archive with no format, a library over the formal scale, or a custom data directory. A backup can be written from the gate before the library is opened. The 1.19.2 preflight release was dropped, so these checks run here instead.
- **Search projection rebuilds in the background (ADR 0101).** A write queues a debounced rebuild of the SQLite read model instead of rebuilding it on the request. A search that arrives before the rebuild lands answers from the canonical library and reports `source: "json"`; the next one is served from the projection. A corrupt projection is deleted and rebuilt, and a projection that disagrees with the library drops back to the JSON path.
- **The library filter chips count off the UI thread.** The platform and platform-category counts come from the search worker, so a large library no longer spends the UI thread counting chips on every render. A reply for an older request is ignored, and without a worker the counts are computed on the UI thread as before.
- **Library format 7 (ADR 0089).** Libraries upgrade on first start. A copy of the old file is kept as `library.v6.backup.json`, and `openbox --rollback-library --yes` restores it. Changes made after the upgrade are listed before a rollback discards them. 1.19.x cannot read a format 7 library.
- **Public API is `/api/v2` (ADR 0091).** The frontend and the native windows use `/api/v2` and `/api/host`. `/api/v1` is off by default; `OPENBOX_ENABLE_V1_API=1` restores it through 2.0.x and returns 410 otherwise. Native windows from a different major API version are refused with `HOST_API_UNSUPPORTED`. The live route contract moved to `api_contracts.json` gated by `scripts/check_api_contract.py`; the frozen v1 route list is archived at `docs/archive/v1_contracts.json`.
- **Flat `parity_*` imports are gone.** Parity modules are imported as `pkg.parity.*`; `scripts/check_flat_imports.py` keeps it that way.
- **Sessions are written to `sessions.json`** for crash recovery and are no longer stored in `library.json`.

### Fixed
- **The library commands work on Windows.** `openbox --rollback-library` refuses cleanly instead of failing when the terminal cannot answer the confirmation, and a corrupt search projection is released before it is deleted, so it is rebuilt rather than left broken. `pkg/state/library_cli.py`, `pkg/state/sqlite_readmodel.py`.
- **A restored trash entry expires on every platform.** A `trashed_at` stamp written in UTC (`Z`) is read like any other, so an entry from a backup is pruned once it is old instead of being kept for ever. `state_store.py`.

## [1.19.1] - 2026-10-28

A cross-platform bug sweep. Every platform-specific control is now decided by one server-computed
capability contract, so a Linux-only control is hidden on Windows and macOS instead of failing at
click time, and the controls those platforms do have use their own tools. Linux behavior is the
reference and is unchanged. Upgrade from 1.19.0.

### Fixed
- **A stored gamescope preset no longer breaks Windows and macOS launches.** The preset is applied
  only on Linux, so it can no longer be prepended to a Windows or macOS command line; the preset,
  MangoHud, and handheld-performance controls are hidden on those hosts, and `web_app.py --game-mode`
  refuses to start there with the Linux-only message instead of entering a broken guest mode.
  `pkg/state/launch.py`, `web_app.py`, `pkg/parity/parity_gamescope.py`,
  `tests/test_launch_gamescope_preset.py`, `tests/test_macos_platform_fallbacks.py`.
- **Windows reports its real battery.** `/api/native/battery` reads `GetSystemPowerStatus` instead of
  answering "no battery" everywhere: a desktop reports absent, a laptop reports its percentage and
  charging state, and the reading is cached for 30 seconds like the macOS one. `pkg/platform_compat.py`,
  `handlers/native.py`, `tests/test_platform_compat.py`, `tests/test_native_handlers.py`.
- **Wine, Faugus, and Flatpak management answer only on Linux.** The Wine/Proton manager reports
  `available: false` and never scans the disk on Windows and macOS, the Faugus scanner returns
  nothing, the Flatpak folder grant refuses the request before any subprocess runs, and the Launch
  Doctor no longer offers a Flatpak install on a platform without Flatpak. `pkg/parity/parity_wine.py`,
  `pkg/parity/parity_faugus.py`, `handlers/wine.py`, `pkg/parity/parity_flatpak_grant.py`,
  `pkg/parity/parity_launch_doctor.py`, `pkg/parity/parity_emulator_defs.py`,
  `tests/test_wine_faugus.py`, `tests/test_parity_flatpak_grant.py`, `tests/test_launch_doctor.py`,
  `tests/test_emulators.py`, `tests/test_platform_route_guards.py`.
- **Storefront browsing uses the platform URL opener.** The Steam and Heroic catalogs no longer assume
  `xdg-open`; they use the same opener as the rest of the app, say clearly when a host has none, and a
  Git/MSYS `xdg-open` no longer wins over Explorer on Windows. `pkg/parity/parity_storefront.py`,
  `importers.py`, `pkg/platform_compat.py`, `tests/test_parity_storefront.py`,
  `tests/test_platform_compat.py`, `tests/test_macos_platform_fallbacks.py`.
- **The storefront list and its import routes match the host.** `/api/v2/storefronts` lists Heroic on
  Linux and Windows, Lutris only on Linux, and GOG/EA/Ubisoft only on Windows; the native Windows
  import POSTs refuse other hosts with a clear 400 and never run their discoverer.
  `handlers/imports.py`, `tests/test_windows_storefront_http.py`.

### Changed
- **One capability contract drives every platform-specific control.** `GET /api/native/capabilities`
  now carries a `features` object (gamescope, mangohud, handheld_perf, flatpak, wine, faugus, lutris,
  heroic, epic, native_storefronts, desktop_entry), and the UI gates every one of those controls from
  `data-feature` instead of per-OS markup markers. A missing object means every feature is false, so
  the failure mode is a hidden control, never a broken one. `pkg/platform_compat.py`,
  `handlers/native.py`, `static/state.js`, `static/app.js`, `static/setup.js`, `static/settings.js`,
  `index.html`, `docs/adr/0086-platform-capability-contract.md`, `docs/native-host-contract.md`,
  `tests/test_capability_contract.py`.
- **PARITY and the reliability catalog state the gated behavior.** The Windows and macOS channels now
  name the battery, Wine, Flatpak, Lutris/Faugus, and gamescope rows as capability-gated, and six new
  reliability rows cover the mismatches. `docs/PARITY.md`, `docs/reliability.md`,
  `scripts/contracts/reliability.json`.

## [1.19.0] - 2026-10-27

OpenBox now runs natively on macOS. The release adds a universal app bundle for Apple Silicon and Intel,
a WKWebView host with the same window, tray, dialogs, deeplinks, and verified updater as the other
platforms, macOS path and process handling, and macOS values for every bundled emulator definition.
Linux-only features are hidden there rather than broken. The Linux and Windows behavior is unchanged.
Upgrade from any 1.18.x release.

### Added
- **OpenBox runs on macOS 11 or newer.** `OpenBox-macos.zip` is one universal app bundle carrying arm64
  and x86_64 builds of the WKWebView host and one merged CPython 3.12, so a Mac needs nothing installed.
  It has the same native bridge, `NSStatusItem` tray, native dialogs, `openbox://` deeplinks, window
  geometry, and verified in-app updater; the updater replaces the bundle after the server exits and keeps
  the previous one as `OpenBox.app.previous`. `native_host_mac.m`, `scripts/build_macos_app.sh`,
  `scripts/install-macos.sh`, `docs/adr/0085-macos-support.md`.
- **macOS uses native paths and process identity.** Library data lives in
  `~/Library/Application Support/openbox-game-launcher`, process identity comes from libproc, path
  comparison folds Unicode (NFC) and case, symlinked save targets are refused, and app bundles resolve
  through `Contents/Info.plist`. `pkg/platform_compat.py`, `tests/test_platform_compat_darwin.py`,
  `tests/test_symlink_refusals.py`.
- **Every emulator definition says whether it ships a macOS build.** `native_exe_macos` accepts an app
  bundle (`RetroArch.app`), a bare program (`mame`), or an explicit empty value when no macOS build is
  verified; an empty value is reported as not installed instead of launching a Linux binary, and the
  Flatpak install controls are hidden. `emulator_defs/*.yaml`,
  `pkg/parity/parity_emulator_defs.py`, `pkg/parity/parity_launch_doctor.py`, `static/settings.js`.
- **macOS saves and desktop features.** Save discovery covers Steam Cloud plus the documented macOS
  folders for PPSSPP, RPCS3, Dolphin, and RetroArch; the Big Box battery indicator reads `pmset`;
  screenshots use `screencapture`; the tray and recent-games menu behave as on the other hosts.
  `saves.py`, `pkg/platform_compat.py`, `handlers/native.py`.
- **macOS is a CI and release target.** CI runs the suite and the portable gates on `macos-15` and
  `macos-15-intel`, and the release workflow builds, smoke-tests, signs, and attaches the bundle next to
  the Linux and Windows artifacts. `.github/workflows/ci.yml`, `.github/workflows/release.yml`,
  `.github/workflows/release-smoke.yml`.

### Changed
- **Linux-only features are hidden on macOS instead of failing.** Heroic, Lutris, Epic, Faugus, Proton
  scanning, Flatpak emulator installs, and the plugin sandbox are not offered there, and Game Mode exits
  with "Game Mode needs gamescope and is only available on Linux." The Linux and Windows paths are
  unchanged. `static/settings.js`, `web_app.py`, `handlers/native.py`.
- The version gate now reads the release version the bug-report template advertises instead
  of looking for the version string anywhere in the file, so a stale "current release is
  v1.16.0" line fails `make version-check` again. `scripts/check_version_sync.py`.

### Fixed
- **Backups no longer carry provider tokens or the OBS WebSocket password.** The redaction
  list covered the Gameyfin password and webhook secrets but not the per-provider
  integration tokens (IGDB, ScreenScraper, SteamGridDB, Gameyfin, RetroAchievements) or
  `obs_websocket_password`, so a default backup wrote both into `settings.json` and
  `library.json` in cleartext. Both are now redacted like every other credential, and a
  restore still preserves the local copy. `pkg/parity/parity_redact.py`,
  `tests/test_backup_redaction.py`.
- **The Windows installer explains itself when the release verifier is missing.** The
  standalone `install.ps1` asset is shipped next to the verifier it trusts, so running it
  on its own now fails with the supported flow (extract the release archive and run
  `OpenBox\scripts\install.ps1`) instead of "run this script from a checkout".
  `scripts/install.ps1`, `tests/test_install_scripts.py`.
- **A native `openbox://resume/<id>` deeplink is no longer ignored.** The host resumes the
  session server-side and then loaded the window at `?deeplink=resume&id=`, which the page
  did not handle; the page now selects the game and scrolls it into view, and
  `?deeplink=showgame&id=` scrolls as the contract describes. `static/app.js`,
  `tests/test_frontend_contract.py`.

## [1.18.0] - 2026-10-19

A release that makes OpenBox a clearer and deeper library manager. The first-run pass consolidates actions, adds
guided setup and help, and surfaces the most recently played game; the rest of the release adds platform
administration, durable media automation, plugin capability services, save manifests with selective restore, richer
emulator and Big Box controls, and a broad LaunchBox parity pass. No v1 route is removed or changed.
Upgrade from any 1.17.x release.

### Added
- **Big Box input parity.** Pointer drag, mouse wheel, trackball, and spinner input navigate Big Box with configurable
  sensitivity and wheel speed; holding Back opens the menu, and a battery indicator reads the Linux sysfs battery
  through the new `GET /api/native/battery` route. The game editor's path pickers open at the current file's folder or
  the first game on the same platform, and Big Box can hide platforms, categories, and playlists.
  `static/pointer_nav.js`, `static/battery.js`, `handlers/native.py`, `tests/test_native_handlers.py`.
- **Keyboard and controller remapping.** Settings > Controller records keyboard shortcuts for play, back, menu, pause,
  paging, search, settings, and the reader; controller buttons can be cleared, and duplicate assignments are swapped
  only after confirmation. `static/settings.js`, `handlers/settings.py`, `tests/test_settings_schema.py`.
- **Filter exclusions and richer rules.** Platform and category filters cycle include → exclude → clear on repeated
  clicks, and the Source filter has a matching **Exclude** toggle; presets and playlists accept source,
  achievement-source, region, text operators, and
  exclusions. Exclusions survive a refresh through the hash route. `pkg/parity/parity_filter_presets.py`,
  `static/state.js`, `static/library.js`, `static/router.js`, `tests/test_parity_features.py`.
- **Configurable progress values.** Progress automation and the game editor only offer the labels enabled in Settings;
  ineligible labels are rejected at the API boundary. `catalog.py`, `handlers/library.py`, `tests/test_catalog.py`.
- **Sidebar ordering.** Settings can reorder the sidebar and hide the Explorer section.
- **Discovery achievements list.** The Discovery Center gains a "Games with achievements" shelf that also recognizes
  per-provider achievement totals. `pkg/parity/parity_discovery.py`, `static/storefront.js`.
- **Platform administration.** A platform view can rename a platform across games, launch profiles, filter playlists, platform settings, and platform media, or delete one by typing its name; deletion moves games to Trash. `pkg/parity/parity_platform_admin.py`, `handlers/data.py`, `static/library.js`.
- **Steam missing and repair states.** Imported Steam games now record whether their install folder still exists. Missing games show a red Missing badge and an Install handoff; installed games offer Verify files through `steam://validate/<id>`. `importers.py`, `pkg/parity/parity_storefront.py`, `pkg/state/cache.py`.
- **Per-provider integration tokens.** Optional IGDB, ScreenScraper, SteamGridDB, Gameyfin, and RetroAchievements tokens are stored outside the public settings projection and shown only masked. `pkg/parity/parity_integration_tokens.py`.
- **Save manifests and selective restore.** Backups record each file's size, mode, mtime, and SHA-256. A version-history dialog lists every older backup with add/overwrite/unchanged counts; the restore dialog lists archive contents, supports a dry run, and restores only checked files after a safety backup. `saves.py`, `static/sessions.js`.
- **Bulk find and replace.** Bulk Edit can preview and apply a literal replacement in one metadata field across the selected games. `pkg/parity/parity_bulk_edit.py`, `static/app.js`.
- **Controller types and per-platform emulator overrides.** Settings define controller types shown as chips in the game editor and as one badge per type on library cards; a platform can override its emulator adapter, RetroArch core, and extra launch arguments. `settings_schema.py`, `handlers/settings.py`, `pkg/state/launch.py`, `static/state.js`.
- **Tray recent games.** OpenBox writes a private recent-game list at boot; the Linux and Windows tray menus launch the eight most recent games directly. `pkg/parity/parity_tray_recent.py`, `native_host.c`, `native_host_win.c`.
- **Launch deeplink.** `?deeplink=launch&id=<id>` starts a game, used by the tray menu.
- **Media automation.** Automatic imports queue poster, square, video, music, and manual downloads with global and
  per-platform limits; the durable queue survives restarts and supports pause, resume, cancel, retry, and per-item
  errors. Folder and storefront imports enqueue their matched LaunchBox or metadata-provider games, so the queue is
  fed by real imports rather than only bulk actions. EmuMovies joins LaunchBox, SteamGridDB, IGDB, ScreenScraper, and
  plugin media providers, now covering covers, box backs/spines/3D boxes, screenshots, title screens, marquees,
  cart fronts and backs, discs, clear logos, theme and snap videos, manuals, and music. The queue response includes
  `items`, `queue`, and per-state `counts`, and existing files are preserved unless overwrite is requested.
  `pkg/parity/parity_media.py`, `pkg/parity/parity_emumovies.py`, `handlers/media.py`,
  `tests/test_parity_media_queue.py`.
- **Plugin platform expansion.** Manifests declare storefront, metadata, media, stats, emulator-settings, and discovery
  capabilities; capability hooks get a bounded data bag, settings, and credential store and may request read-only
  library, achievement, profile, activity, leaderboard, catalog, metadata, and media services. Plugin storefronts use
  the shared catalog/import UI, plugin stats merge monotonically into library projections, plugin discovery lists
  join the Discovery Center, and plugin notifications resolve localized messages. Disabling or removing a plugin
  deletes its imported games and stops its cached stats from merging; removal also clears its settings, trust,
  permissions, data, credentials, and stats cache. Metadata results persist their provider so bulk media can
  prioritize it, and the catalog browser shows each entry's author and homepage. Capability hooks opt into the
  one-round host-service contract; there is no standalone `services` hook. Backups exclude the capability credential
  store and blank password-format plugin settings. `plugins.py`, `pkg/parity/parity_plugin_*.py`, `handlers/extensions.py`,
  `docs/plugin-api.md`, `tests/test_plugin_*.py`.
- **Metadata provider priority and local verification.** Metadata and media searches can mix built-in and plugin
  providers in a configured order, candidates carry their source, and bulk downloads can prioritize plugin results.
  LaunchBox media downloads verify HTTP status, content type, and payload before writing; local database imports keep
  retry/progress reporting. Partial-word metadata search prefers exact matches and filters by platform.
  `pkg/parity/parity_metadata_providers.py`, `metadata.py`, `tests/test_metadata_providers.py`.
- **Emulator management.** Manage Emulators gains an Edit Emulator dialog with a managed flag, per-platform overrides,
  and install/version status; MAME and RetroArch settings cover display, fullscreen, effects, run-ahead, rewind, and
  upscaling and render into launch arguments or `--appendconfig`. Update-all probes installed versions and honours a
  per-emulator opt-out. MAME imports can filter by player count, skip CHD-dependent sets, and generate vertical
  playlists. `pkg/parity/parity_emulator_settings.py`, `handlers/emulators.py`, `emulators.py`, `arcade.py`.
- **Storefront scanning and imports.** Startup scans report per-source progress, skip sources with no library games,
  stop after the 30-second budget, and preserve partial state. Per-source auto-import stores the target platform and
  can include owned-but-uninstalled games; imports can restrict to new games only. PICO-8, MSU-1, and WHDLoad join
  the source list, and RPCS3 imports external folders and ISOs from `games.yml`. `pkg/parity/parity_storefront.py`,
  `pkg/parity/parity_legacy_import.py`, `pkg/state/imports.py`.
- **Big Box presentation.** Reader controls are remappable and persist theme/spread; image cells and Ctrl+I open the
  fullscreen lightbox with labels and integer scaling; 3D cassette and jewel-case models render box art; Big Box
  videos gain controls and audio mix, startup video plays once, themes may add background music and a sound pack, and
  the details window remembers its position and size. `static/reader.js`, `static/library.js`, `static/model3d.js`,
  `static/bigbox.js`, `static/sfx.js`, `native_host.c`.
- **3D model controls.** Cassette models offer straight or angled backs and clear or solid cases, the rotation lock can
  be free, horizontal, or vertical, and each can be overridden per platform; the selected CoverFlow card now uses the
  same 3D model instead of a flat image. `static/model3d.js`, `static/library.js`, `static/bigbox.js`,
  `handlers/settings.py`, `tests/test_parity_platform_admin.py`.
- **Achievements, high scores, and netplay.** Steam achievements and playtime import through the Steam Web API with
  monotonic playtime/last-played merges; achievement tabs show provider totals and source filters, and manual
  overrides persist. MAME high scores parse hi2txt's JSON or pipe-delimited score table, import/export, and render in
  a searchable table.
  Automatic matching also reads WiiWare WADs with the rcheevos TMD/content layout. RetroArch's public HTTPS netplay lobby is available from Tools > Online play and the Big Box menu.
  `pkg/parity/parity_steam_achievements.py`, `pkg/parity/parity_highscores.py`, `pkg/parity/parity_netplay.py`.
- **Resume slots, disc hashing, and plugin settings.** A game can store a RetroArch save-state slot from its Save
  management card, and automatic RetroAchievements matching expands to M3U playlists, PlayStation CHD, and
  GameCube/Wii RVZ through `chdman` or `dolphin-tool`. Notifications fetch their unread count on boot (without opening
  the center), and enabled plugin settings render under Settings > Plugins with the shared schema form; palette
  commands refresh per open and never run for a disabled plugin. `handlers/resume.py`, `retroachievements.py`,
  `static/plugin_form.js`, `static/palette.js`, `tests/test_resume_http.py`, `tests/test_retroachievements.py`.
- **Plugin repair and achievement refresh.** Installed plugins can be reinstalled from their catalog entry from the
  Plugins browser without losing settings, stats, or trust, and achievement tabs refresh Steam and plugin sources
  independently of RetroAchievements. The launch audit also appends a compact rolling history to
  `cache/launch_audit.jsonl` for trend checks. `handlers/extensions.py`, `handlers/metadata.py`,
  `pkg/parity/parity_launch_audit.py`, `tests/test_parity_admin_http.py`, `tests/test_launch_audit.py`.
- **Audit source filtering and bulk media moves.** Library checkup now shows a Source column, per-source counts, and a
  source filter; plugin sources use their display names. Bulk platform edits can move selected games' media with the
  field update committed even when a move fails, reporting `media_errors` for retry. `static/settings.js`,
  `handlers/library.py`, `pkg/parity/parity_platform_admin.py`.
- **Big Box pause high scores.** The running-game panel now shows, exports, and imports MAME high scores for arcade
  entries, using the same endpoints as the library details pane. `static/bigbox.js`, `index.html`.
- **Settings, lifecycle, and media caches.** Options search scans every category and focuses the field; a font-family
  picker, custom-field dropdown options, platform-document ordering, report-issue link, save-management toggle,
  startup error surface, and Big Box shutdown-on-exit complete the settings surface. A shared
  placeholder cover replaces repeated missing-art text, and the media cache cleanup route removes stale generated
  files. `static/settings.js`, `handlers/settings.py`, `assets/placeholder-cover.svg`.
- **Newcomer GUI pass.** The top bar collapses four add actions into one Add games menu; Setup Center opens on a
  six-step quick path with advanced steps behind a toggle; Help & shortcuts (`F1` / `?`) adds a glossary and the real
  shortcut table; the empty library shows one illustrated card; the details pane adds a dismissible three-step
  onboarding checklist; a Jump back in hero surfaces the most recently played game with Play and View details; the
  Themes dialog gains a swatch gallery; and the default palette uses a brand-orange action ramp with teal focus.
  Play insights now follows the grid so games are visible on the first screen. Tool actions are grouped Start here /
  Library / Imports & extras / More, the details-pane Launch Doctor card reads Launch check, the Health tool and its
  dialog read Library checkup (previously Health and Library Audit), Online play is a new Tools entry for the netplay
  lobby, and the arcade kiosk overlay is titled Kiosk mode (previously Museum). `index.html`, `static/help.js`,
  `static/setup.js`, `static/library.js`, `static/palette.js`, `static/app.js`, `static/app.css`, `static/settings.js`, `themes/*.css`, `locales/*.json`.
- **Localization note.** In `es`, `de`, `fr`, and `pt`, the renamed and newly added Tools and top-bar entries (including the
  four group headings and all 17 hints), the Add games menu, and the new setup, help, onboarding, and Jump back in copy are
  English: 52 of the 55 renamed or new `tools.*` and `nav.*` keys. The PICO-8, MSU-1, and WHDLoad import labels are
  translated. Untouched entries such as Massenbearbeitung and Verlauf keep their existing translations. The i18n gate verifies
  key and placeholder parity, not translation quality. Native copy for these blocks will follow in a translation pass.

### Fixed
- Cross-device platform media moves flush the copied file through a writable handle and tolerate platforms that
  cannot `fsync` it, so Windows migrations no longer fail with a bad file descriptor.
  `pkg/parity/parity_platform_admin.py`, `tests/test_parity_platform_admin.py`.
- Manage Emulators shows the probed emulator version string and an explicit update-checks-off note instead of
  rendering nothing for an installed emulator. `handlers/emulators.py`, `static/settings.js`.
- Saving settings no longer rejects an older sidebar order that still contains section ids from an earlier build.
- Gameyfin auto-import now honors `auto_import_excluded_platforms` and its include-owned-but-uninstalled option, like the other storefronts.
- Legacy boolean `storefront_auto_import` entries are migrated to the per-source options shape on the next settings save,
  so enabled stores keep importing after the upgrade.

### Changed
- `storefront_auto_import` values are now `{enabled, platform, include_uninstalled}` objects; readers accept the old
  boolean shape until it is migrated.

### Documentation and gates
- ADRs 0077-0084: plugin capability services, the emulator-settings contract, the GUI clarity and colour system,
  the durable media queue, save manifests with selective restore, platform rename/delete with scoped media
  migration, native tray recents with the launch deeplink and battery route, and per-source storefront auto-import.
- `docs/reliability.md` rows 98-122, each naming a real test or a written manual procedure.
- The route and settings contracts are regenerated; no v1 route is removed or changed.

## [1.17.0] - 2026-10-18

A release that brings the other Windows launchers into the library, remembers Game Night decks, records what each game
cost, and translates server notices. No v1 route is removed or changed. Six routes are added:
`GET`/`POST /api/v2/party/decks`, `POST /api/v2/party/decks/delete`, and
`POST /api/v2/import/{gog,ea,ubisoft}`.

### Added
- **Native Windows storefront imports.** GOG Galaxy, EA app, and Ubisoft Connect games installed on Windows are found
  from the registry and the launchers' own manifests, then merged by a stable provider id. GOG launch tasks are kept
  inside the install dir and run their executable directly; EA and Ubisoft launch through their registered
  `origin2://` and `uplay://` handlers. Every id is digit-validated, every path is checked, and a malformed entry is
  skipped with an error rather than crashing the import. `pkg/parity/parity_storefront_windows.py`,
  `tests/test_parity_storefront_windows.py`, `tests/test_windows_storefront_http.py`.
- **Game Night decks.** A deck stores players, a minute budget, and a filter query; saving is bounded to 20 decks.
  Building a queue returns an 8-character seed, and the same seed and library reproduce the same draw on another
  device. The deck dialog can save, load, and delete decks. `pkg/parity/parity_party.py`,
  `tests/test_parity_party.py`, `tests/test_handlers_party.py`.
- **What the library cost.** A game can record a price paid and its currency. Play Insights shows totals grouped by
  currency plus cost per hour for games with at least a minute played, and the detail pane shows the price and rate.
  Bulk edit can set or clear a price. No exchange-rate source is involved and no conversion is performed.
  `catalog.py`, `pkg/parity/parity_insights.py`, `tests/test_catalog.py`, `tests/test_insights.py`,
  `tests/js/pure.test.mjs`.
- **Translated server notices.** Cloud sync, launch-check changes, rejected definition packs, and webhook failures now
  carry `title_key`/`body_key` plus parameters, and the notification center translates them in all five locales. Older
  stored notifications keep their English text and still render. `notifications.py`, `pkg/state/sse.py`,
  `tests/test_notifications.py`.
- **A currency setting.** Settings > Library selects the default currency for new prices. `tests/test_settings_schema.py`.

### Fixed
- **ScreenScraper lookups failed with HTTP 400 (#52).** Requests used parameter names the API does not read: the login
  went out as `user=`, the ROM hashes as `rommd5`/`romsha1`/`romcrc`, and archives as `romtype=zip`, a value the API does
  not document. Requests now send `ssid`/`sspassword` and `softname`, the hashes as `md5`/`sha1`/`crc` with `romtaille`,
  and `romtype` as `rom` or `iso`. The Test button called `userInfos.php`, which does not exist; it now calls
  `ssuserInfos.php`. Errors carry the server's own reason, and refusals the server sends as plain text are no longer
  retried. A ScreenScraper developer ID and password are now required (`SCREENSCRAPER_DEV_ID` and
  `SCREENSCRAPER_DEV_PASSWORD`), because the API refuses lookups without them; they were documented as optional.
  `tests/test_screenscraper.py`, `tests/test_gapfill_f2.py`.

### Documentation and gates
- ADRs 0073-0076: Windows native storefront imports, Game Night decks, price paid/cost per hour, and translated
  server notices.
- `docs/reliability.md` rows 87-97, each naming a real test or a written manual procedure.
- The route, settings, and reliability contracts are regenerated; `v1_contracts.json` is unchanged.
- The 1.16.1 entry's “folded into 1.17.0” note is corrected to “shipped in 1.16.1”, and its duplicated
  `perf_bench.py --browser` known-limit bullet is removed.

### Known limits in 1.17.0
- Xbox PC package scanning and owned-but-uninstalled GOG/EA/Ubisoft catalogs are not imported. In 1.17.0 native
  storefront imports are manual; 1.18.0 adds opt-in per-source startup auto-import for them.
- Provider ids, price paid, and decks stay local. They do not cross the library-sync protocol, and Time Machine does
  not journal price changes; adding them would make a mixed-version peer reject the whole event.
- Cost totals are grouped by currency and are not converted. A rate is shown only for a priced game with at least
  one minute of playtime.
- GOG games launch their executable directly, so Galaxy overlay and cloud-save features are not started. EA and
  Ubisoft games launch through their launcher URI; uninstalling the launcher breaks those launches until it returns.
- Notification titles and bodies are translated. Other server responses and some dialog labels remain English.
- Windows ARM64 and macOS remain out of scope. The Flatpak RetroArch check still covers one Flathub build and one
  core, as recorded in the 1.16.1 limits.


## [1.16.1] - 2026-10-08

A release that finishes launch readiness and includes the fixes from the 1.16.1 cycle. It finishes launch readiness, adds launch definitions
for 18 more systems, and keeps the library live and responsive. No route is removed or changed. Five routes are
added: `GET /api/v2/launch/audit/status`, `POST /api/v2/launch/grant`, `POST /api/v2/launch/grant/undo`,
`GET /api/v2/launch/cores` and `POST /api/v2/launch/core`.

### Headlines
- **Launch readiness everywhere.** Games that will not launch are marked on the grid. Groups of games that share one
  fix get one button for the group, a missing-file group relinks from one place, and a game can choose its RetroArch
  core. The check says when its results change.
- **Every system out of the box.** Launch definitions for 18 more systems, each RetroArch definition names its core
  once, and the definition pack is signed and released with each tag. Disc images that several systems share ask which
  system they belong to.
- **Always live and fast.** One live connection per tab, a search no longer moves the panels below it, and the browser
  benchmark measures first render, long tasks and layout shift.

### Security and data safety
- **A stale window could edit a different game (B1).** When the library changed after an edit
  dialog opened (a delete, trash or sync in another window), the save fell back to the game's
  position and could overwrite a neighbouring game. A request that names a stable game id which no
  longer exists is now refused. Edit, favorite, trash, screenshot, metadata, RetroAchievements,
  save and extra-launch requests send the stable id as well as the position.
  `tests/test_launch_phases.py`, `tests/test_game_addressing_ratchet.py`.
- **Removing imported Steam games can be undone.** Remove Steam games used to delete them outright. It now
  moves each one to the Trash with its position and manual-playlist memberships, so Restore brings it back.
  The Trash keeps 200 entries, and a removal moves only as many games as it has room for, so entries you already
  trashed are never evicted. The rest stay in your library and the notice says how many. `tests/test_parity_api.py`.
- **Plugins trusted before this release need one re-approval.** The trust check now covers file boundaries, which the
  old checksum did not. Accepting the old checksum would let a package with the same bytes moved between files pass
  as trusted, so the old record is not honoured. Approve each affected plugin again under Plugins in Settings.
- **Coalesced writes could roll back a newer commit (sweep).** A snapshot queued before a full
  commit was flushed after it. The full commit now discards it; a mutation that raises no longer
  leaves its half-applied change in memory; and a file changed by another process is no longer
  treated as the last commit. `tests/test_perf_writes.py` (`CoalesceCommitOrderingTests`).
- **Snapshot rotation could delete the newest recovery point (sweep).** Rotation now prunes in the
  same order the snapshots are listed, not by modification time, which ties. `tests/test_perf_writes.py`.
- **Unescaped bridge ids (Linux host).** The page's id is written as one escaped JavaScript literal, so
  an id with an apostrophe, backslash or line break no longer breaks the call and leaves the page's
  promise pending. The Windows host received the same line-break escape; that change was checked by
  reading only, as the Windows toolchain is not available to this release.

### Fixed
- **Flatpak probes could hang a request (B4).** The status, open, setup and install probes give up after 5 s and
  count the emulator as not installed. The two Windows `taskkill` calls are bounded too. A gate keeps new
  unbounded subprocess calls out of the runtime. `tests/test_subprocess_timeouts.py`.
- **Per-game RetroArch core on Windows.** A game's chosen core now applies on Windows. Its file name replaces the
  core in the definition's `{EmulatorDir}\cores\` path, as a `.dll`, and resume states record the chosen core there
  too. Before, the choice was ignored on Windows. `tests/test_emulators.py` (`CoreChoiceTests`),
  `tests/test_parity_resume.py`.
- **"Played recently" missed offset-stamped dates (B5).** A last-played value written with `Z` or an offset
  was ignored by the query engine, so `played recently` never matched it. All date rules now compare in local
  time through one parser. Bulk edit rejects a last-played value it cannot read, instead of storing it and
  silently hiding the game from every date rule. A restore whose backup carries an offset no longer fails
  with an internal error. `tests/test_parity_query.py`, `tests/test_platform_compat.py`, `tests/test_catalog.py`.
- **A Flatpak emulator without folder access was told to reinstall (B6).** The fix for `FLATPAK_FS_DENIED`
  was a reinstall, which cannot grant access. The Launch Doctor now offers **Grant access**. After you
  confirm, it runs `flatpak override --user --filesystem=<folder>:ro <app>`, and **Remove access** reverses
  it until OpenBox restarts. The grant is read-only, and the home folder itself cannot be granted. The exact
  command is still shown with a Copy button. `tests/test_parity_flatpak_grant.py`, `tests/test_launch_doctor.py`.
- **Each tab could open three live connections (ADR 0068).** The server accepts 16 at a time, so a busy tab
  could be refused and lose updates. Each tab now holds one connection that every live feature shares, and a
  gate fails a second one. `tests/test_frontend_contract.py`.
- **A search no longer moves the panels below it.** Typing a search added filter chips to a row that grew with them,
  and the row pushed the drop zone and Play Insights down. The chip row is now its own line under the library title,
  and its items keep their natural width; long rows scroll sideways (ADR 0070). The sidebar's Game DNA
  Title and Smart toggle wraps under the search box instead of squeezing it, and its labels are translated. The browser measure reads 0 on every run at 1,000 and 10,000 games; it was 0.099 on the cold run.
  `scripts/perf_browser.cjs`; docs/development/PERF.md.
- **Live session updates stopped after the window was hidden (B3).** The session event stream stayed closed
  for the rest of the session, so the UI fell back to polling. It reopens when the page is shown again and
  catches up with one poll. The scheduled-rescan stream retries with backoff instead of closing for good.
- **"Retry failed" had no button (B7).** The media manager's retry, which re-runs only the failed games, is
  now a button. It is enabled only when a download has failed games.
- **A failed setting save looked applied (B8).** The cover grouping and list/grid view roll back on a failed
  save and say why; a failed list sort is reported. Startup storefront imports name the sources that failed,
  instead of failing silently.
- **Emulator Health showed buttons that did nothing (B9).** The BIOS button reveals the folder where the host
  can; the missing core and firmware are stated rather than offered as dead buttons.
- **Preflight endpoints validated nothing (B10).** Two blocks that claimed to validate launch tokens were
  no-ops and are removed. Both endpoints reject a body that is not a JSON object.
- **Sweep fixes.** Across the Python core and handlers: a timestamp check that raised on naive and aware
  values, a Retry-After that could shorten a wait, a `.env` parser that dropped quotes in secrets, a Steam
  root lookup with no home directory, plugin checksums that could be made to match, save-root matching,
  an undo batch id that could escape its folder, and a web server that left a missing icon request hanging.
  Across the frontend: Big Box platform tabs and empty results, the constellation tooltip, import wizard
  prompts that could cancel themselves, a duplicate session poll timer, the moments capture for newly added
  games, insights' negative momentum, and Party Mode's Enter key on buttons. Across the native hosts: dialog
  paths with `;` or accents, SIGTERM and SIGHUP shutdown, and a launch request on the first Windows
  instance. This list covers the main areas, not every change.

### Added
- **Launch readiness on the grid (H1, part).** After a Launch Audit, a game it found blocked shows a
  "Won't launch" badge and one it found with warnings shows "Needs attention". The badges come from the
  cached audit and disappear when the library has changed since the audit ran, so a stale report is never
  shown. Route: `GET /api/v2/launch/audit/status`. `tests/test_launch_audit.py`.
- **The Launch Audit runs on the library health schedule.** The audit behind the badges runs with the
  scheduled library check (daily or weekly), so the badges follow the library without a setting of their own.
  `tests/test_gapfill_rest.py`.
- **Launch definitions for 18 more systems.** RetroArch cores for Genesis, Master System, Game Gear, Sega CD,
  PC Engine, Neo Geo Pocket, Atari 2600, 7800, Lynx and Jaguar, WonderSwan, Virtual Boy, C64, MSX and Amiga,
  and standalone definitions for Dreamcast (Flycast), 3DS (Azahar) and MS-DOS (DOSBox Staging). Core names
  follow the libretro buildbot and Flathub ids were checked with `flatpak remote-info`. The RetroArch core
  path is verified on one machine only (ADR 0067). `tests/test_emulators.py` (SystemCoverageDefinitionTests).

- **Group fixes and a scoped relink.** A group of games that share one Flatpak grant or one emulator install has one
  button for all of them. After a grant, only that group's games are checked again, and the merged result equals a full
  audit (`POST /api/v2/launch/audit/refresh`). A missing-file group has a "Find moved files" button that opens the repair
  wizard limited to its games. ADR 0072; `tests/test_launch_audit.py` (RefreshReportTests), `tests/test_parity_repair.py`.
- **Choose the RetroArch core for one game.** The Launch Doctor's "Choose core" lists the installed cores. The game
  launches with the one you pick, and "Use the default core" restores the definition's. ADR 0072 and the ADR 0061
  addendum; `tests/test_emulators.py` (CoreChoiceTests).
- **The Launch check says when it changes.** When the blocked or warning totals change, one notice reaches the
  notification feed. `tests/test_launch_audit.py` (TotalsChangeNoticeTests).
- **Turn the launch badges off.** Settings > Appearance has a switch for the grid's "Won't launch" and "Needs attention"
  badges. `tests/test_settings_schema.py`.
- **Disc images ask which system they belong to.** `.bin`, `.cue` and `.iso` files that several systems share wait for
  a platform choice in the import wizard instead of being guessed. A file cannot import until it has one. ADR 0072;
  `tests/test_parity_setup_preview.py` (AmbiguousDiscChooserTests).
- **Definitions use schema 2.** RetroArch definitions name their core once. A definition pack written for a newer
  schema is refused, with the version it needs. ADR 0061 addendum; `tests/test_parity_emulator_defs_update.py`
  (SchemaGateTests).
- **The native window starts in the theme's colour.** Both native hosts paint the active theme's background before the
  page loads, instead of the dark default. ADR 0071; `tests/test_native_background.py`.
- **The definition pack is released with each tag.** The release workflow builds, signs and verifies
  `community-defs.tar.gz` and uploads it to the `emulator-defs` release, with its signature and index. The first
  signed pack needs a tagged CI run with the release key.
- **Emulator Health styling uses named classes.** Its inline styles now use classes built from the design tokens, so
  the look is unchanged. The Media Manager had no inline styles to move.

### Corrections to 1.16.0
- **"Both flatpak probes have a timeout" (S6)** covered the two Launch Doctor probes. Four other
  `flatpak info` calls and the Windows `taskkill` calls had no timeout. All are bounded now (B4).
- **"A failed launch says it failed" (S26)** is true of the event that is sent. The stream that carries
  it closed when the window was hidden, and nothing reopened it, so a session that ended while the window
  was hidden was not shown until a reload. The stream reopens on return (B3).

### Documentation and gates
- New ratchets, each with a measured allowance: unbounded subprocess calls (`tests/test_subprocess_timeouts.py`);
  game requests that send only a position, and bare `datetime.fromisoformat` calls
  (`tests/test_game_addressing_ratchet.py`); literal English `notify()` calls (`tests/test_notify_literals.py`).
  ADR 0066 records them.
- The full gate now fails when a test run leaves a new untracked entry in the repository root
  (`scripts/check_tests.py`).
- ADR 0065 proposes the release runner change (keep the Ubuntu 22.04 glibc floor on a supported runner). It
  is not yet in effect.
- ADR 0007 gained an addendum for the coalesced-write lock.
- `docs/reliability.md` rows 55-67 were added in 1.16.1. Rows 60 and 61 are manual checks, with their procedures written there.

### Known limits in 1.16.1
- RetroArch under Flatpak: checked on one machine with the Flathub build (RetroArch 1.22.2) and the SNES core,
  where a core in the sandbox's config folder loads (ADR 0067). Other cores and other Flatpak builds are not
  checked on a real install.
- Notification text is fully translated, and the gate holds it at zero. Some dialog and button labels are still
  English. Server notices (the Launch check change, cloud sync) are English too; translating them is a separate change.
- The search does not move the facet count to a worker. A profile of broad searches at 20,000 games found no facet
  time among the top functions; the long tasks come from Play Insights and rendering (docs/development/PERF.md).
- The Linux native host builds here against WebKitGTK 2.52 and its 13 tests pass. The Windows CI job builds the Windows
  native host with MSVC against the WebView2 SDK and runs the Windows test suite; both pass on this release. Nobody has
  run the Windows app by hand on a Windows desktop yet (ADR 0071).
- The Linux AppImages build in an ubuntu:22.04 container on a 24.04 runner, so the glibc floor stays at 2.35 (ADR 0065).
  A manual dry run built both arches, and their highest `GLIBC_` symbol is 2.35. The attestation and publish jobs run on
  ubuntu-24.04, and the first tag run verifies them. The first signed definition pack needs a tagged CI run with the
  release key (ADR 0061 addendum).
- The integrated `perf_bench.py --browser` step measured an empty directory (the 20,000-game write-path folder)
  and failed with `Waiting for selector .cover`. It now measures the largest library the run generated for the
  read benchmark. `tests/test_perf_bench.py`.

## [1.16.0] - 2026-10-05

### Security
- **`preview_id` path traversal (S2).** `parity_setup_preview` and the Launch Doctor's
  `validate_preview` joined a request's `preview_id` into a path unchecked, so a
  `../`-laden id returned any `*.json` on disk, `settings.json` included. One validator
  (`safe_identifier`) and a containment check (`contained_path`) in `pkg/platform_compat.py`
  now guard both paths. `tests/test_path_traversal.py`.
- **`rom_name` write traversal (S3).** The high-score restore built its destination name from
  `rom_name`; it is now reduced by `safe_filename_component` and the destination is checked to
  stay inside the high-score folder.
- **Plugin sandbox data-dir mask (S4).** The bubblewrap command masked five fixed paths, so a
  data directory moved with `OPENBOX_DATA_DIR` was readable by sandboxed plugins. The resolved
  data directory is now masked wherever it is. `tests/test_plugin_sandbox.py`.
- **Wrapped report escaping (S1b, S41).** All four interpolations and the error message are
  escaped, and `test_unescaped_untrusted_data_never_reaches_an_html_sink` fails if a bare
  `game.*`/`top.*`/`data.*` property reaches `innerHTML` again.
- **`orjson` removed (S1).** State writes used `orjson` when it happened to be installed, with
  output that could diverge from the standard library. The runtime is standard-library only;
  `scripts/check_dependencies.py` enforces it, with `yaml` and `py7zr` as the two reviewed,
  parity-tested exceptions.
- RetroAchievements cache names are built from `int(console["ID"])` (S5), and both
  `flatpak info` probes have a 5 s timeout (S6) that is now caught, so a hung Flatpak reports
  "not installed" instead of failing the request.

### Added
- **Launch Readiness (F1).** `POST /api/v2/launch/audit/scan` queues a cancellable
  `launch-audit` job that runs `run_preflight_checks` over every game, and
  `GET /api/v2/launch/audit` serves the cached report: ready/warning/blocked totals, one row
  per root cause (code plus subject, such as the Flatpak app id or file extension), and
  paginated member lists (`?group=`, at most 500 per page). The Doctor is reused unchanged, so
  the audit's codes are the Doctor's. `ProbeCache` (`pkg/parity/parity_launch_audit.py`)
  memoizes the `flatpak info` result per argv and `which` per name, so a 2,000-game audit makes
  at most two spawns per distinct app id (28 with the shipped definitions) instead of 4,000.
  The report lives in `cache/launch_audit.json`, never in `library.json`. Deep mode (archive
  listing and BIOS hashing) is opt-in; `run_preflight_checks` gained `deep=True` so the
  single-game path is unchanged. The Library health dialog shows the report, with an
  *Install* action for Flatpak causes and "show me" links to each game.
- **Restore Preview (F2).** Selecting a backup fetches `GET /api/v2/backup/diff` and renders
  what the restore would remove, bring back and overwrite (per-field from/to), with true
  totals and explicit truncation, plus a settings line when `settings.json` would change. The
  restore button is built only from a successful diff; a failed diff offers a retry and no
  restore. `parity_backup.diff_manifests` was rewritten around `restore.will_remove`,
  `will_add` and `will_change`.
- Singular forms for counted strings: `t()` prefers `<key>_one` when `count` is 1 (S19), and
  every counted string has one in all five locales.

### Fixed
- **A failed launch was reported as a success (S26).** The `stopped` event carried the
  `WaitResult` namedtuple, which JSON serializes as `[1,false]`, so the client's exit-code
  check was always false. The exit code is now an int with a separate `timed_out` bool on both
  the session event and the `session.stopped` webhook (whose allowlist gained `timed_out`).
- **The import wizard imported candidates it said needed review (S27).** `review` was posted as
  `import`; it is now left undecided, so the server's unresolved-candidate guard applies, and
  the Confirm step counts the candidates still waiting.
- **Deleted game's playtime credited to the last game (S7).** The "not found" index was `-1`,
  which indexes the last element; it is now `None`. `tests/test_playtime_attribution.py`.
- **A user's `.m3u` overwritten on import (S8)**, and its sheet's platform read from a stale
  parse. `tests/test_import_playlist_safety.py`.
- Data integrity and concurrency: cloud sync re-merges inside the write (S9); definition
  installs are two-phase with full rollback (S10); a replaced job is cancelled, archived and
  notified, and a finished job's id stops resolving to its name before anything is told it
  finished (S11); SQLite read-model readers take the lock and a superseded rebuild does nothing
  (S12, S13); the platform-category cache keys on a content hash (S14); a failed Windows update
  restores the install (S15); unchanged state is not rewritten (S16); the definition registry
  is published complete under a lock (S17). Snapshot names now order themselves, fixing a
  flaky snapshot test.
- Frontend: request sequencing and `AbortSignal` in the details pane (F5); a 60 s `api()`
  timeout with caller signals (F9); the 20k list view stays windowed (F3); quoted query
  phrases, empty tokens and unknown keys (F7, F11, F12); a truncated query match count is shown
  (F10); and F1, F2, F4, F6, F8, F13, F14.
- Trust bugs: the session card's game lookup (S28), the palette launching the shown game
  (S29), Big Box video snaps on close (S30), gamepad input after blur (S31), a zero-length
  guard and a session-control failure in Big Box (S32, S33), the constellation's reduced-motion
  path freezing the page and its stuck spinner (S34, S35), the mood pipeline hanging after one
  bad image (S36), silent metadata bulk-accept failures (S37), setup decision and preflight
  failures (S38), the Arcade Room closing on a cancelled launch (S39), forked session polls
  (S40), timeline covers requesting `id=undefined` (S42), overlapping match reviews sharing a
  revision (S43), Time Machine pagination dying on a double click (S44), a false "timed out"
  for a pruned job (S45), stale emulator choices after a failed setup (S46), double-escaped
  definition errors (S47), a silently reverted DNA search mode (S48), duplicate insights
  navigation after a language switch (S49), confirmation and sample notes on the LaunchBox and
  ES-DE apply paths (S50, S51), dead mastery clicks (S52), an uncancellable Gameyfin install
  watch (S53), and the museum PIN prompt with no backoff (S54).
- Artwork chooser candidates without an `http(s)` URL are no longer offered.
- Fixed the **ScreenScraper credential aliases being accepted but ignored**: the four
  `OPENBOX_SCREENSCRAPER_*` names are in `ENV_KEYS`, so `load_dotenv()` kept them, but
  `credentials()` read only the bare names — a user who set an alias got a provider that
  reported itself unconfigured. They now resolve through `env_value()`, bare name first,
  like every other credential provider.

### Corrections to 1.15.0
The 1.15.0 entry below described four behaviours that had shipped as documentation only.
They are corrected here rather than by editing that entry (ADR 0064, rule 4).
- **"Every dialog now plays an exit"** held only for JS `close()`. Escape and backdrop clicks
  bypass it, so 21 of 29 dialogs snapped shut and lost focus. One delegated, bubble-phase
  `cancel` listener that honours `defaultPrevented`, plus a backdrop handler, now route every
  close through `closeDialog` (B1).
- **The toast queue** was one element with several writers. `state.js` now owns a toast
  manager (`TOAST_LIMIT = 3`, per-toast timers that pause on hover and focus) and the
  `#toasts` container is a `popover="manual"` that is raised above open dialogs (B2–B5).
- **Definition-channel atomicity** did not hold on failure; see S10 above.
- **The reduced-motion gate** accepted either of two reads (an OR), so a module using neither
  passed. It is an AND over a reviewed allow-list, and `motionMs()` is the only motion read (S22).

### Documentation & Gates
- **ADR 0064, the changelog-truth contract.** A claim is written only after the gate that
  proves it; gates test behaviour, not presence; a gate that cannot fail is fixed or removed;
  a shipped claim is re-checked at the next release.
- New gates: `check_dependencies.py`; i18n placeholder parity in `check_i18n.py` (S20); the
  `--dur-loop` completeness check (S21); the counted-string singular gate with a self-policing
  exemption list (S19); `tests/test_launch_audit.py` asserting the Flatpak spawn count, not the
  wall clock; and `ui_smoke` cases for the restore preview and Launch Readiness that assert
  non-empty lists. The vacuous `if errors:` guard is gone (S25).
- `docs/reliability.md` rows 50–54 (Restore Preview, Launch Readiness ×2, S7, S8), each naming
  a test that exists. `docs/development/PERF.md` records `launch_audit_ms_p95` (3.3 s at 20k,
  documented, not gated). `docs/SECURITY.md` leads with the security class fixed in this
  release; 1.15.x is no longer supported.

## [1.15.0] - 2026-09-29

### Added
- **Signed emulator-definition update channel (ADR 0061).** A verified
  community definition pack installs into the per-user data directory and
  shadows the bundled set without ever overwriting it. Fetch is verified with
  the release Ed25519 key via `updates.verify_artifact`; a signature failure
  raises a security notification instead of a silent skip. Local definitions
  win: a file already in the data directory is never clobbered. New v2
  routes: `GET /api/v2/emulators/defs/status`, `GET`/`POST
  `/api/v2/emulators/defs/update`, and `POST /api/v2/emulators/defs/rollback`.
- **High Contrast theme.** A sixth stock theme redeclaring every `:root`
  token with a maximum-contrast palette (21:1 body text, AAA foregrounds) —
  and the proof that the token contract holds end to end.
- **Time Machine compare.** `GET /api/v2/library/time-machine/compare?after=`
  (&optional `before=`, `fields=`, `limit=`) diffs the library between two
  journal points read-only: added, removed, and per-field changed rows with
  true totals even when the page truncates.
- **Story PNG export.** The per-game Story card gains a PNG export rendered
  entirely client-side on a canvas — no new endpoint and no dependency.

- **Emulator definitions panel (ADR 0061).** Settings > Emulators can check for, install and
  roll back the signed community pack, shows which definitions you edited (never overwritten), and
  says plainly when no pack has been published yet. `scripts/build_defs_pack.py` builds the
  byte-deterministic archive and index; signing stays a maintainer step. `PACK_BASE` moved from a
  pinned commit that never held an index to a rolling `emulator-defs` release.
- **Time Machine Compare tab.** Pick one date, or two, and see games added, removed and changed
  with true totals ("showing 200 of 1,340") and a warning when the start date predates the kept
  history. Read-only; revert is exactly as bounded as before.
- **Settings > About.** Version, platform, data folder, and whether OpenBox is in its native
  window or a browser tab, from the host report. The capabilities response gained `version`,
  `platform` and `data_dir`.
- **`scripts/uninstall.ps1` (ADR 0062).** Removes exactly what `install.ps1` creates: the install
  tree and its rollback copy, the user PATH entry, the Start Menu shortcut and the `openbox://`
  registration. The library and settings are never touched. `-WhatIf` previews it.
- **Motion tokens and one reduced-motion switch (ADR 0063).** Every duration and easing is a
  token; a single block zeroes them, so reduced motion cannot regress by omission. Every dialog
  now plays an exit, the toast is one queue-safe surface in the top layer, and a live theme
  switch cross-fades.
- **Semantic ink tokens and a theme contrast matrix.** `--ink-strong`, `--on-active`,
  `--on-danger`, `--border-input`, `--state-hover`, `--state-press`, checked against every theme
  by a contrast matrix in `tests/test_stock_themes.py`.
- **Grid list semantics.** The card grid is a list with the true `aria-setsize` and
  `aria-posinset`; Big Box, its menu, pause panel and the screensaver announce as dialogs; job
  rows expose a progressbar; the result count is a live region; forced-colors mode gets outlines.
- A **Clear filters** button on the "No games match this view" state.

### Documentation & Gates
- **Feature-regression ratchets (ADR 0060).** The gate suite proved a great
  deal about code and almost nothing about features. Six new gates now pin
  every surface a feature can disappear from, so a regression is a failing
  check instead of a 404 in a user's browser:
  - `check_routes_contract.py` freezes the **full** HTTP route surface.
    The v1 contract only covered 61 routes, so every `/api/v2/*` route and
    every unversioned route could be deleted unnoticed.
  - `check_settings_contract.py` protects the `KNOWN_SETTINGS` allowlist, which
    is *destructive*: removing one key erases that setting from every existing
    library on the next save. Retiring a key that holds user data now requires
    a reason naming the migration that preserves it.
  - `check_emulator_defs.py` requires `native_exe_windows` and the other
    required keys on every definition, and ratchets the set. ADR 0048 added
    that key to all definitions but nothing enforced it, so a new emulator
    could ship Linux-only and silently fail on Windows.
  - `check_frontend_modules.py` resolves every ES module import against the
    filesystem: no dangling imports (which break the whole page at runtime)
    and no orphaned modules (features unreachable while still shipping).
    Dynamic `await import('./x.js')` and subdirectory specifiers count too — a
    dangling lazy import broke its feature at runtime with the gate green.
  - `check_reliability_catalog.py` requires every `Tested` row in
    `docs/reliability.md` to name a test that actually exists.
  - `check_clock_coupling.py` fails when a test pins a calendar date against a
    rolling `*_DAYS` window, and a `# clock-coupled` marker alone does not
    exempt a test: the exemption has to be recorded in the contract to be
    reviewed.
  - `check_exec_modes.py` requires the exec bit on every tracked file that
    carries a shebang. ruff's `EXE001` reports a missing exec bit only on
    Linux, so the failure was **structurally invisible from a Windows
    checkout**: every local gate and the `windows-latest` job stayed green
    while the Linux `gate` job was red. The gate reads the git index, which
    records the mode on every platform, so the defect is now caught pre-push.
- **Every gate is a two-layer ratchet.** A single-layer ratchet is defeated by
  editing its own baseline, so each contract is also ratcheted against a
  **reference commit that predates the change** — the merge-base with the
  default branch, or the parent commit on a direct push. The reference is
  deliberately *not* `git HEAD`: in CI that is the file under test, so
  comparing against it compares the contract with itself and the layer is
  inert. Each gate reports the reference it used, and the two CI jobs that run
  the ratchets check out with `fetch-depth: 0` so the layer is real rather than
  skipped. Deleting an entry to hide a removal is itself a failure: surfaces
  may only shrink through an append-only `retired` ledger carrying a reason, so
  **removal stays possible but never silent** and always leaves a reviewable
  record. Growth is free and expected. The rule lives once, in
  `scripts/contract_ratchet.py`, and every gate calls it.
- `make ratchets` runs the six gates alone; `make contracts` regenerates the
  frozen baselines after an intentional change. Both run in `scripts/check_tests.py`
  and in the Linux `gate` and `windows-latest` CI jobs.
  `tests/test_feature_contracts.py` covers them, including that each gate stays
  wired into the orchestrator and CI so it cannot be quietly unhooked.
- `check_version_sync.py` now reads the locale files.

### Fixed
- Fixed **Harbor Light (the light theme) being unreadable**: `--white` was used as a text colour in
  15 places and is literally white there, so inputs, card titles and the active nav item were
  white on white, insight cards were dark on dark, and toast and health text sat between 2.3:1
  and 3.7:1. Text now uses semantic ink tokens, Harbor Light's leaked dark-theme colours were
  re-derived, and the accent and danger text that failed in five of six themes now passes.
- Fixed the **grid replaying its entrance animation on every search keystroke**, favourite, bulk
  toggle and cover-ratio regroup. It now plays for a view change only.
- Fixed **toasts hiding behind modal backdrops and Big Box**, and an Undo toast being overwritten
  by any message sent while it was showing.
- Fixed the **party wheel showing "Spinning" for 2.4 s under reduced motion**, the
  **constellation layout ignoring reduced motion and never stopping when the dialog closed**
  (about 259 frames of O(n^2) layout), and `.library-head` ignoring reduced motion.
- Fixed **covers collapsing to zero height and jumping on load** (the shimmer was on an element
  that had no height); the box is reserved, the cover fades in, and a failed cover falls back to
  the title tile.
- Fixed the lightbox arrows **jumping about 17 px on mouse-down**: the global press style
  outranked their positioning transform.
- Fixed the **busy state blanking the label** on dark buttons; it now keeps the label and trails a
  spinner (an ellipsis under reduced motion).
- Fixed the workspace **clipping between 1101 and 1119 px**: the breakpoint was 1100 but the
  three columns need 1120.
- Fixed a **light theme opening dark**: the last theme is remembered and applied before the API
  answers, and the theme list is no longer re-fetched on every sidebar click.
- Fixed lazily built dialogs missing the shared focus wiring and focus restore.
- The def-update channel's User-Agent now reads the running version instead of a hardcoded string.
- `ui_smoke.cjs` now runs on Windows (`scripts/run_ui_smoke.py`) and waits for the add-game
  dialog instead of a fixed 300 ms.

- Fixed the CI **Lint** step failing on both Linux architectures, and red on
  every commit since `f605e27`. Eight files that carry a shebang had lost the
  exec bit (`100644`), which ruff's `EXE001` rejects on Linux. Because Windows
  has no exec bit, no local gate and not the `windows-latest` job could see it.
- Fixed the UI smoke test failing `activityUi.partitionRecent.includes('job-recent')`
  on every run since 2026-09-23. The activity fixture pinned absolute job
  timestamps while the recent partition is a rolling 30-day window, so the
  fixture slowly aged out of its own window and began failing for a reason
  unrelated to the code under test. Timestamps are now offsets from the
  fixture's own `now`.
- Fixed a class of flake that could only ever appear in CI. `run_windows_tests.py`
  — the runner behind the `windows-latest` job — ran each suite exactly once,
  while the local gate allows three attempts. A wall-clock assertion such as the
  10k-ROM import budget therefore failed on a loaded shared runner and passed on
  every developer machine. The runner now retries with the same budget, marks a
  retried suite as passed, and prints the first attempt's failure so a genuine
  intermittent bug still surfaces.
- Fixed the 10k-ROM import budget measuring itself out of contention. The
  benchmark took a **single cold** wall-clock reading, so it charged the
  algorithm for lazily-compiled regexes, first-touch page faults, and
  `dedupe_ranked_imports`' own lazy `parity_premium` import — and on a loaded
  shared runner it measured the machine's scheduling rather than
  `group_multi_disc` + `dedupe_ranked_imports`. Measured properly the real
  median was 231ms against a 250ms budget — about 8% headroom, which is why it
  passed on a developer machine and failed on CI. The test now warms up both
  functions before timing and asserts the **best of three** samples, reporting
  the median alongside so the load the runner carried stays visible. The 250ms
  budget is unchanged: the contract did not move, only the measurement stopped
  measuring the harness. Proven by extracting the pre-change file and running
  both forms side by side under escalating CPU load — the old form fails at 8
  and 10 competing threads, the new form passes at 8, 10, 12, 14 and 16.
- Fixed the web UI failing to boot (`Cannot access 'AppState' before
  initialization`): the Game DNA search initializer ran at module load time,
  before the app state module finished evaluating. It now runs after module
  evaluation completes.
- Fixed `POST /api/v2/metadata/scrape-settings` (and its `GET` counterpart)
  returning 400: the routes were registered with bare handler names that the
  dispatcher could not resolve to the module-level functions in
  `handlers/metadata.py`. Both now use dotted specs.
- Restored the `window.AppState` / `window.filteredGames` page globals used by
  the UI smoke harness.

- **A definition update did not take effect until restart.** Installing a pack
  cleared the memoized registry but not the import-time snapshots that
  `emulators.py`, `parity_import.py` and `openbox` share by value, so
  `find_adapter` saw the new definition while every emulator list — and folder
  import, which could not recognize a new extension — kept answering from the
  pre-install data. Those snapshots are now refreshed in place through a
  registry of them, so a module that derives data at import time can register
  rather than drift silently.
- **A retracted definition kept shadowing the bundled set.** A pack that no
  longer shipped a definition the channel had installed left the old file in
  place, and only a full rollback — which removes everything the pack
  installed — could clear it. An update now honors the retraction it declares.
- **Folder import silently ignored ten file extensions the bundled set
  already supports.** The scan whitelist was a hand-written literal that no
  definition ever fed, so `.nca`, `.xiso`, `.img`, `.bin`, `.scummvm`, `.cso`,
  `.nro`, `.rpx`, `.wud` and `.wux` were filtered out before the platform map
  was consulted — a folder of Switch, Xbox, ScummVM or PlayStation discs
  imported nothing at all. The whitelist is now the static floor (launchers,
  scripts and archives, which have no definition) unioned with what the
  registry declares, and it refreshes on install like the platform map does.
- **A cue sheet and the disc image it names imported as two games.** Only
  files named by an `.m3u` were excluded from the scan, never the ones a
  `.cue` points at, so `Game.cue` and `Game.bin` each became a row. They land
  in different platform buckets, which the ranked-import dedupe cannot merge
  on, so this is two entries for one game — and a folder of disc images grew
  noisier the more definitions the scan learned about. Cue-referenced files
  are now excluded the same way m3u-referenced ones are. Two gaps in that first
  pass: the sheet matcher only recognized `BINARY`, so the `MOTOROLA`, `WAVE`
  and `AIFF` variants of mixed-mode and legacy tooling still imported twice;
  and the surviving row was left on "Disc image", which recommends no emulator
  at all, so a PlayStation disc offered no DuckStation suggestion. The row now
  inherits the platform of the file the sheet names, whether it is a `.cue` or
  an `.m3u`.
  A sheet may also name its target with an absolute path carrying `..` segments,
  which the parsers hand back verbatim and which therefore never matched the
  resolved scan paths; both sides of that comparison are now normalized.
- **A disc sheet's own row recommended no emulator.** A `.cue` or `.m3u` row
  kept the platform the map gives the sheet, "Disc image", which
  `recommend_emulators` returns nothing for — so a PlayStation disc imported
  with no suggestion at all. The row now follows the sheet to a file it names
  and takes that platform, walking playlist-to-cue chains the way Redump-style
  sets arrange them. A sheet whose targets map to nothing keeps its own
  platform rather than becoming blank.
- **A concurrent search could fail with a 400.** The DNA index was written
  through one shared temp file, so the background rebuild job and an
  in-flight search could each rename the other's file out from under it —
  surfacing as `[WinError 32]` or `[WinError 2]` from an unrelated search. The
  temp file is now per-write, the rename rides out a reader holding the old
  index open, and the synchronous build no longer turns a lost write race
  into a failed request.

- **What's New advertised the wrong version for two releases.** All five
  locales hardcoded `"What's new in OpenBox 1.11"` in the dialog title while
  1.12 and 1.13 shipped, and `check_version_sync.py` never read the locale
  files, so the drift was invisible to the gate by construction. The title is
  now a `{version}` template filled from the live settings payload, and any
  `OpenBox 1.x` literal in a locale now fails the version gate.
- `tests/test_parity_radio.py` and `tests/test_parity_query.py` carry an
  explicit `# clock-coupled:` marker recording that every call injects
  `now=NOW`, which is why their pinned dates are safe. The query marker was
  added after the gate was fixed and immediately found that coupling.
- **A local emulator definition saved under a new filename was silently
  ignored.** Precedence was decided by filename while the `adapter_id` map was
  last-writer-wins, so `pcsx2-custom.yaml` loaded but `find_adapter` returned
  the bundled definition, while the platform and emulator lists ranked the
  local one first — which definition won depended on the lookup path. The
  higher-precedence folder now wins by `adapter_id` on every path.
- A corrupt definition file in the data directory crashed definition loading
  outright instead of falling back to the bundled file of the same name.

### Changed
- In-app What's New dialog now highlights the 1.14.0 flagships instead of
  the 1.11 highlights.

## [1.14.0] - 2026-09-22

### Added
- Plugins 2.0 (ADR 0056, ADR 0057): per-plugin checksum-bound trust for
  sandbox-unavailable hosts (no global trust toggle; updates re-prompt);
  Android-style permission prompts at install/enable time (`network`
  permission grants `--share-net`); per-plugin settings forms generated
  from a manifest JSON Schema subset (text, number, boolean, enum,
  password) and delivered to hooks as `payload["settings"]`; a
  `library_source` importer hook that merges plugin games into the library
  with a source badge (disable/removal drops them on rebuild); a single
  `events` lifecycle hook (`app_startup`, `app_shutdown`, `scan_finished`,
  `playtime_milestone`, `game_added`, `game_removed`, `game_updated`);
  a catalog browser tab with per-entry Install/Update and installed/update
  state; and palette integration listing plugin commands under the `>`
  prefix with notification support. New `GET/POST /api/v2/plugins/trust`,
  `POST /api/v2/plugins/permissions`, `GET/POST /api/v2/plugins/settings`,
  and `GET /api/v2/plugins/catalog` routes.
- Backlog management (ADRs 0054, 0058). Every game now has a personal
  backlog layer on top of the existing progress field:
  - Status stays on the existing `progress` enum; unset renders as
    "Unplayed" everywhere (cards, details, badges, explorer facets, filters).
    "Abandoned" covers the plan's "Dropped" wording; only "Unplayed"
    canonicalizes (to unset). New smart-query grammar: `progress:unplayed`,
    `my 4 stars`, `unrated by me`, `myrating:4`, plus `user_rating_min` /
    `user_rating_unrated` clause kinds distinct from the metadata `rating`
    predicates.
  - Personal star rating (`user_rating` 0-5, distinct from metadata `rating`):
    hover star widgets on cards and in details, card badges, a "My rating"
    sort option, "My rating" bulk field, and picker weighting that favors
    highly-rated unplayed games with a composite reason
    ("rated {stars} stars, never started it, ~{ttb}h to beat").
  - Manual playtime: log sessions (date, seconds, note) from the details pane
    with edit/delete; stats and playtime totals include manual time while
    streaks still count observed sessions only; exports carry the new fields.
  - Dated notes: legacy single-string notes migrate to `{ts, text}` entries
    on read (no bulk rewrite), with add/edit/delete in the details pane.
  - Optional one-time "Mark as Playing?" prompt on first launch for unplayed
    games, with a settings kill switch and per-game prompted-once persistence.
    Never sets progress silently. New v2 routes under
    `/api/v2/library/playtime/*`, `/api/v2/library/notes/*`,
    `/api/v2/library/progress/set`, and `/api/v2/library/rating/set`; v1 is
    frozen.
- Effortless metadata (Flagship 2): new `POST /api/v2/metadata/auto-scrape`
  queues exactly two jobs per import batch — `metadata-match:{batch}` (offline
  LaunchBox match preview plus opted-in ScreenScraper dual-hash and IGDB
  exact-title passes) and `metadata-media:{batch}` (LaunchBox media for
  confidently matched games, then SteamGridDB fill for anything still
  missing). All providers stay off by default; each runs only when its opt-in
  setting is enabled and the provider is configured, with per-run budgets, and
  a single game's failure never aborts a pass. The setup wizard's Options step
  gains an "Automatically match metadata and download media after import"
  toggle (default on) plus opt-in checkboxes for ScreenScraper, IGDB, and
  SteamGridDB (all default off), persisted through the new
  `GET`/`POST /api/v2/metadata/scrape-settings` (the master toggle, provider
  opt-ins, and empty media-type lists are honored: unchecking every media type
  runs match-only). The wizard drives one auto-scrape call and leaves the
  match-review preview available for anything the automatic pass could not
  resolve.
- ScreenScraper ROM-hash confidence (ADR 0059): independent MD5-only and
  CRC32-only lookups must agree on the same ScreenScraper game id (`dual`
  confidence) before anything auto-applies; weaker evidence stays review-only.
  `/api/v2/screenscraper/match` accepts `apply_confident` for bulk runs.
- Thumbnail chooser: every LaunchBox, SteamGridDB, and ScreenScraper search
  result now offers a Thumbnails button that opens a chooser dialog with all
  image candidates grouped by media kind; picking one applies exactly that
  image (`media_urls` on the three apply routes) instead of the top pick. New
  `GET /api/v2/metadata/media-candidates` lists LaunchBox image candidates.
  Chosen URLs are downloaded only when they match a candidate the
  provider/database returned for that record, so a client cannot make the
  server fetch an arbitrary URL.
- Information card: "Time to beat" fact (from IGDB, projected into the game
  list), validated `http:`/`https:` fact values now render as safe links, and
  a Links row derives Steam store and custom website URLs.
- Game DNA search (ADR 0052): offline smart search with a Title | Smart toggle
  on the sidebar search box (default Title, persisted). Smart mode runs
  classical IR only — BM25 + a curated 151-concept lexicon (en/de/es/fr/pt) +
  1024-dimensional feature hashing — with a 250 ms debounce, "why" explanation
  chips, and honest building (cancelable) / degraded / no-description states.
  New `/api/v2` routes in `handlers/discovery.py` (`library/dna/search`,
  `library/dna/status`, `library/dna/index/rebuild`); the atomic sidecar index
  lives at `<APP_DIR>/dna_index.json` and is excluded from cloud sync. Taste
  boosting uses the F4 `progress` / `user_rating` fields; library mutations
  invalidate the index best-effort, and the picker gains additive
  `seed_query` / `dna_boost` parameters. "More like this" is available in the
  details pane, the card context menu, and Big Box (gamepad-operable toggle
  feeding `#bigBoxHybridSearch`, why-chips as subtitle lines). No AI cloud, no
  downloads — everything runs locally with the standard library.
- Plugin API v1 is frozen (ADR 0050, `docs/plugin-api.md`): manifests declare
  `api_version` (default 1; newer versions are refused and surfaced with an
  error), a `command` hook, and up to 32 palette `commands` (`{id, label,
  description?}`). New `GET /api/v2/plugins/commands` and
  `POST /api/v2/plugins/command` run palette commands through the sandboxed
  runner with a bounded read-only library projection (500 entries) and support
  a `notification` post; `GET /api/plugins` now also reports `api_version` and
  `sandbox` status. Malformed packages and unavailable sandboxes are surfaced
  in the Plugins manager instead of being hidden.
- Artwork Doctor: scan the library for missing covers, missing files,
  low-resolution and wrong-aspect artwork, and duplicate images, then fix all
  with SteamGridDB in one cancelable batch job. Every replacement is
  attributable to its provider and undoable per batch.
- Duplicate games: detection now groups identity, path, and title collisions,
  with a merge preview that picks the record with the most play history, unions
  media and list fields, and moves absorbed entries to the Trash so merges are
  reversible. The health dialog's dedupe button opens the merge dialog.
- Repair missing files: a wizard that scans for missing game and media paths,
  matches them against a folder you pick, and relinks only the matches that are
  still missing, skipping anything that changed since the scan.
- Bulk media downloads now commit one transaction for large batches and keep
  per-game commits for small ones; malformed `Range` requests map to 416
  without masking missing files as range errors.
- Big Box boot: a new "Start in Big Box mode" checkbox in Settings → Big Box
  (`bigbox_start_at_launch`) and a `--bigbox` CLI flag that opens the UI with
  `?deeplink=bigbox`, so a Deck/HTPC can boot straight into Big Box like
  Steam Big Picture.
- Big Box on-screen keyboard: a d-pad-navigable QWERTY + symbols grid that
  opens when the hybrid search takes focus, types into it via input events
  (reusing the existing filter), and sits on the gamepad loop just below the
  pause overlay. Big Box-native for v1.
- Steam Bridge now copies cached SteamGridDB artwork (cover → capsule,
  background → hero, clear logo → logo) into the account's Steam grid
  directory after shortcuts are applied, so bridged games are no longer grey
  tiles in Game Mode. Original bytes are copied as-is (no resize); skips are
  logged and reported, and nothing is ever written outside a detected Steam
  account directory.
- Library health score: a 0–100 score with five weighted dimensions (file
  integrity 35, duplicates 20, artwork 20, metadata 15, launch readiness 10),
  where every deduction names its games. The audit dialog gained a health card
  and a breakdown dialog with per-dimension issue lists, a "Fix all in this
  dimension" queue (dry-run preview first, every fix undoable), a Big Box
  health tile with re-scan, and a scheduled rescan (daily/weekly/on
  startup/off, default weekly) that skips active game sessions. Weights and
  the never-auto-fix principle are recorded in ADR 0053.

### Fixed
- Big Box pause overlay trapped gamepad users: with the panel open, the pad
  kept driving the grid behind it, A launched the highlighted game, and B
  killed the whole Big Box mode. The overlay now owns the pad while open —
  d-pad moves focus between its buttons, A activates the focused button, and
  B (or Escape, or the new Close button) dismisses only the overlay.
- Attract mode could start over the Big Box pause panel and the Game Night
  party overlay; the overlay guard dropped by a461edd is restored.
- Opening the Big Box pause overlay for a game without attached documents
  crashed on a missing documents list; it now treats a missing list as empty.

### Changed
- The three per-surface gamepad poll loops (Big Box, library view, arcade
  room) are unified into a single rAF loop in `static/gamepad.js` that
  dispatches each frame to the highest-priority active surface. No input
  behavior changes.

## [1.13.1] - 2026-09-22

### Fixed
- Utility dialogs (prompt, choice, confirm, trophy case) were rendered inside a
  `hidden` wrapper, so they opened invisibly — every path prompt and
  confirmation was a silent dead end, including the unsaved-changes guard on
  the game editor.
- Clicking outside a nested dialog closed every open dialog instead of only the
  topmost one, which could dismiss the whole setup wizard mid-flow.
- `input { width: 100% }` also applied to checkboxes and radios, detaching them
  from their labels app-wide; they are now excluded from the full-width rule.
- Setup wizard: source tiles used emoji icons that render as tofu boxes without
  an emoji font (now monograms), selected sources never highlighted (the
  selection key was never written), duplicate sources piled up, and there was
  no way to remove a selected source. Completed steps are clickable, "More
  sources" stays expanded across re-renders, the scan-empty message no longer
  tells you to start a scan that already ran, the raw preview hash is no longer
  shown on Confirm, and Finish hides actions that do nothing on an empty
  import.
- The setup wizard re-opened on every library refresh while the library was
  empty, even after closing it; dismissing it now holds for the session.
- The empty library hid the "Start your library" call-to-action below a full
  screen of empty insights widgets; the insights panel is now hidden until the
  library has games.
- Big Box on an empty view showed only a fleeting toast; it now explains the
  prerequisite and opens the setup wizard.
- Saving the game editor with a required field on a hidden tab failed silently;
  the editor now jumps to the section containing the invalid field.
- Reloading the page dropped the session token (it is stripped from the URL
  after first load), forcing a fresh sign-in; the token is now kept in
  sessionStorage for the tab's lifetime.
- "View imported games" after a scan landed on an empty library because
  `import_batch_id` was stored but never projected to the library payload.
- Setup wizard Readiness rows and Activity Center job titles showed raw
  candidate/job hashes; they now show the detected title and a cleaned-up
  fallback name.
- "Scan all save paths" reported a bogus updated count; it now points to the
  Activity Center where the queued scan reports progress.
- The Play Insights panel pushed the game grid below the fold at short
  viewports; it is now collapsible and the choice persists.
- "Hidden sidebar sections" was a comma-separated free-text field; it is now
  a checkbox group.
- The game editor showed Prev/Next navigation while adding a new game.
- The Activity badge rendered "0" before the jobs stream connected and was then
  destroyed by the i18n pass (`data-i18n` on the button overwrote its child
  spans); the label moved onto its own span and the badge starts hidden.
- The game editor's Media tab showed ~22 path rows at once; the 16 rarely used
  media types are now behind a "Show more media types" toggle that
  auto-expands when the game already has values there.
- Static JS/CSS was served `immutable` for a year, so app updates could run
  stale modules until the cache expired; app statics now send `no-cache` and
  rely on the ETag for cheap revalidation.
- Hiding a sidebar section in settings only hid its header — the `.platforms`
  grid overrode the `hidden` attribute.
- Switching tabs inside the game editor with a dirty form prompted "Discard
  unsaved changes?" even though tab switches discard nothing.
- On Windows, "Reveal in Explorer" from the native host never opened anything;
  the command line passed to `CreateProcessW` started with `/select,"<path>"`
  with no `explorer.exe` first token (a dead `wchar_t explorer[]` variable sat
  unused); the folder path is now passed to `explorer.exe` in the executable
  position.
- Rejected or malformed messages on the native WebView2 bridge used to leave
  the pending frontend promise hanging forever; they now reject it so the UI
  can surface the error.
- When every SSE subscriber slot was taken, the server opened a stream that
  only ever sent heartbeats and no events; it now answers `503 SSE_BUSY` with
  `Retry-After` so clients retry once another tab closes.
- Reconnecting the session event stream leaked the previous `EventSource`; it
  is closed before a new one opens, and streams close when the tab hides.
- A hidden tab could send state-changing requests with stale `AppState` and
  overwrite newer state written by the visible tab; mutations from hidden tabs
  are now blocked (except shutdown) and close on hide.
- The Windows installer left a half-registered installation behind when Start
  Menu or protocol registration failed; it now restores the previous
  installation tree.
- Late-night moments were filed under the wrong day in the story view and the
  history timeline: timezone-aware timestamps are now converted to the
  viewer's local day before grouping, so a moment captured at 23:30 local
  sits with its session instead of the next day.
- Utility dialogs created lazily (prompt, choice, confirm, Trophy Case) missed
  the focus-restoration wiring of dialogs in the page markup; they now share
  the same wiring, so opener focus is restored consistently.
- Clicking outside a dialog bypassed the shared close path; dismissal now
  routes through `closeDialog()` so focus restoration stays consistent.
- Every Setup Center open path goes through the single refresh-and-render
  entry point, so reopening the wizard never shows stale content.
- Six user-visible strings were never translated (the game editor's media
  toggle labels, two Big Box empty-view messages, and the sidebar Filters
  label); they now go through i18n in all five locales.
- A test file that fails and then passes on retry now prints the first
  failed attempt's output, so the defect is identifiable instead of
  passing silently on the retry.
- The standalone changed-line checker now applies ADR 0025 itself: changed
  files excluded from coverage measurement (tests, scripts) no longer count
  as misses, and a touched module fails only at 0% instead of an
  unenforceable whole-file 95%.

## [1.13.0] - 2026-09-19

### Added
- **Windows support (ADR 0048).** OpenBox runs natively on Windows alongside
  Linux: a WebView2 native window (`native_host.exe`) that renders the same one
  UI in a real window, `openbox.cmd` / `openbox.ps1` / `openbox-native.ps1`
  launchers following the same native-host-then-browser ladder as the shell
  scripts, a signed portable release zip (`OpenBox-x86_64-windows.zip` with
  `.sha256` and `.sig`) built, attested, and signed by the same release job as
  the AppImages, the compiled WebView2 host published as its own signed asset
  (`OpenBox-x86_64-windows-native-host.exe`) so a source checkout gets the
  native window without a toolchain, an installer (`scripts/install.ps1`) that
  verifies the release key anchor, the checksum, and the Ed25519 signature
  before extracting to `%LOCALAPPDATA%\OpenBox\share\openbox`, Start Menu plus
  `openbox://` protocol registration, and a `windows-latest` CI job that runs
  the full test suite and the portable gates.
- `pkg/platform_compat.py` is the single platform seam the port is built on:
  file locking, process liveness/termination/suspend/resume, `/proc`
  equivalents, command quoting, path openers, Steam discovery, and data-dir
  resolution. The runtime stays dependency-free — stdlib plus `ctypes`.
- Windows binary names for every emulator definition (`native_exe_windows`), so
  adapter detection, resume, and launch doctor work with Windows builds of
  Dolphin, RetroArch, PCSX2, RPCS3, and the rest.

### Fixed
- Process-group signalling can no longer reach group `0` or `1`. A stored
  session whose `pgid` was missing, zero, or not a number could make pause,
  stop, or shutdown signal the caller's own process group (or init) instead of
  the game; the launcher now validates the group, refuses PID 1 outright, and
  falls back to the game process's own group.
- Import each memories root once when the same folder is configured through
  more than one spelling (an 8.3 short name, a differing case, or a trailing
  separator), instead of scanning it twice and importing every screenshot
  again.
- Canonicalize the resume state directory. A data root reached through an 8.3
  alias or a junction used to produce one `argv` carrying the resolved state
  file next to an unresolved `--appendconfig` path; the state directory and
  everything under it now share one spelling.

## [1.12.1] - 2026-09-15

### Fixed
- Harden the AppImage update path: reject order-8 Ed25519 small-order
  verification keys (ZIP-215/libsodium set), fail closed on non-object
  GitHub releases payloads, normalize the signature digest before
  validation, resolve a symlinked install destination so the real AppImage
  is replaced, fsync the install directory, and escape `%` so AppImage
  paths cannot inject desktop-entry field codes.
- Surface unreadable Steam libraries instead of skipping them silently:
  `POST /api/import/steam` now carries an `errors` array naming the path and
  the OS error (reliability row 12).
- Translate RetroAchievements 401/403 responses into "RetroAchievements
  rejected those credentials" instead of a generic HTTP failure (row 13).
- Report an unreachable metadata database as a clean connection error in the
  job panel — `URLError`/`TimeoutError` during LBDB sync no longer leak raw
  socket messages (row 11).
- Automate the last manual reliability rows: non-UTF8 scan names,
  read-only mounts, wrong credentials, offline sync, 400-character names,
  deleting the selected game with details open, and rapid filter switching
  are all gated tests now (`docs/reliability.md` has zero Manual rows).
- Ratchet coverage floors to 83% total / 58% web_app.py to match measured.
- Stop `test_launch_doctor.py` from writing a probe ROM into the real
  `$HOME` during test runs.
- Return 404 when deleting a playlist that doesn't exist instead of a false
  success, and reject scoped library exports without a name synchronously
  (400) instead of failing later inside the export job.
- Explain empty Game Night queues: `POST /api/v2/party/queue` now returns an
  `empty_reason` plus an exclusion breakdown (e.g. no games support N
  players), rendered in the party setup status instead of a bare empty state.
- Type background jobs correctly in Activity: export, SteamGridDB,
  ScreenScraper, auto-import, and reel jobs no longer masquerade as
  `setup.scan` (with the wrong retry policy); new `library.export`,
  `screenscraper.*`, `steamgrid.*`, `storefront.auto_import`, and
  `clips.reel` operation types and policies.
- Fix "undefinedm" estimates in Backlog Radio rows served from the stored
  playlist: hydrated picks now carry `estimated_minutes`, with a frontend
  fallback for older entries.
- Stop the test suite from clobbering the developer's real library: an
  import-order hazard in `tests/test_sse.py` wrote 100 synthetic games into
  `~/.local/share/openbox-game-launcher/library.json` on every full run.
  `run_all_tests.sh` and `scripts/check_tests.py` now export an isolated
  `OPENBOX_DATA_DIR`, and the test module guards itself at import time.

## [1.12.0] - 2026-09-14

### Living Library

### Added
- **Smart collections:** save the active Backlog Radio search as a
  named, living shelf. Collections store the query — not a snapshot — so
  membership stays correct as the library changes. New routes
  `GET/POST /api/v2/collections` and `POST /api/v2/collections/delete`, a
  Collections sidebar section, and a "Save as collection" chip in the query
  bar (backed by `pkg/parity/parity_collections.py`).
- **Game Story:** a per-game narrative tab in the detail pane,
  served by `GET /api/v2/story?game_id=` — a deterministic projection
  (`pkg/parity/parity_story.py`) over the game record, session journal, and
  Moments: added date, first played, longest session, playtime milestones,
  progress, and captured moments.
- **Per-game environment overrides:** Edit game → Launch gains a
  `launch_env` field (`KEY=value` lines), validated at save and merged over
  the launch environment in `pkg/state/launch.py`, plus an “Always confirm
  before launch” per-game flag that asks before preflight.
- **Weekly automatic backups:** Settings gains an opt-in weekly
  library backup with retention and a “last automatic backup” line; the
  scheduler reuses the existing backup engine (`auto_backup_due()`).
- **SQLite self-enables for large libraries:** at 5,000+ games the
  FTS read model turns itself on; an explicit env opt-out is honored and
  small libraries see identical behavior.
- **Command palette learns:** recently chosen games and actions
  rank first, from local usage counts — no telemetry.

### Changed
- Replace the application logo with the new OpenBox GL mark: `openbox.svg`
  (app icon and favicon) now carries the hexagonal OBGL monogram traced in
  `assets/OpenBoxLogo.svg`, and `assets/openbox-logo.png` plus
  `assets/OpenBoxGL.png` are re-rendered from it.
- Complete the logo rebrand with consistent square, transparent application
  and README artwork generated from the supplied SVG. Native window and tray
  icons use the bundled mark when running directly from source as well as
  installed builds. Regenerate the artwork with `bash scripts/render_branding.sh`
  (ImageMagick is needed only for development).

### Fixed
- Route export downloads through the shared `send_bytes` writer so they
  inherit the same partial-write discipline as every other response.
- Restore focus to the opening element on every dialog close: `closeDialog()`
  in `static/dialogs.js` now owns a focus stack, so no caller needs its own
  focus dance and competing Escape handlers can't blur the restored target.
- Project the per-game **Gamescope preset override** to the client: the field
  saved correctly but `_project_game` never included it, so the Edit game
  select always rendered blank.
- Serve large media files completely: `os.sendfile` on the timeout-managed
  socket could stop mid-response and leave the transfer truncated, hanging
  browsers waiting for the promised `Content-Length` bytes; the buffered
  writer now resumes exactly where sendfile stopped.
- Honor the **Show Play insights** setting in the web UI: the setting was
  saved but never included in the public settings payload, so the insights
  panel always rendered.
- Restore the in-app document reader: the 1.11 security headers marked every
  response `frame-ancestors 'none'`, which blocked the reader iframe from
  ever loading `/api/document` or `/api/platform/document`; those endpoints
  now allow same-origin framing (`frame-ancestors 'self'`), and closing the
  reader also unloads the frame instead of only dropping the `src`
  attribute.
- Keep the grid rendered when the library pane scrolls: the virtual window
  treated the pane's scroll offset as grid-relative even though the library
  header, drop zone, and insights panel sit above the grid, so scrolling
  could blank the card grid; scroll offsets are now converted by the grid's
  position inside the pane.
- Restore focus to the card when Escape closes the context menu: the
  navigation Escape handler blurred the restored focus because it ran after
  the menu handler had already consumed the key.
- Stop the resume affordance from probing the server for games that have no
  server-issued stable id (e.g. client-only entries); the request could
  never resolve and surfaced as a console error.

### Documentation & Gates
- Enforce the CSP framing contract in the gate (Stage 2.8,
  `scripts/check_csp.py`): only the document endpoints may relax
  `frame-ancestors` to `'self'`, so the 1.11 reader regression can't
  return (ADR 0047).
- Stabilize the perf-20k gate against single-run scheduler spikes: each
  benchmarked endpoint now does one unmeasured warm-up request, and the p95
  statistic drops the single worst run of a five-run sample. Sustained
  regressions still fail; one-off runner noise no longer flakes the gate
  (ADR 0042).
- Move superseded 1.10.0 planning documents and 1.7.2/1.8.0 release notes to
  `docs/archive/`; rewrite `docs/README.md` as a complete docs index (ADR 0041).
- Extend the runtime-modules gate to root `*.py` files, list all handler modules
  explicitly in the route registry loader, and add the documented
  `import pkg.parity` to `web_app.py` (ADR 0041).
- Repair the README screenshot pipeline (parity finder import, auth token,
  lazy-loaded covers, virtualized-grid click) and regenerate the four
  screenshots against the current UI.

## [1.11.0] - 2026-09-12

### Every Second Counts
- Add Quick Resume, progress-aware session recaps, Moments capture/timeline,
  and replay-buffer or screenshot-backed Record That clips with deterministic
  highlight reels.
- Add the Library Time Machine with journal-backed timeline, bounded as-of
  inspection, and safe revert previews that preserve the canonical state
  boundary (ADR 0044).
- Add Backlog Radio, the deterministic natural-language query bar with
  editable interpretation chips, and the Ctrl/Cmd-K command palette (ADRs
  0043 and 0045).

### Showroom and Household
- Add the controller-friendly Arcade Room and Museum mode with bounded media
  caching, reduced-motion rendering, real metadata fact cards, and an optional
  salted kiosk PIN convenience boundary.
- Add opt-in, local-first Household members, challenges, results, shares, and
  leaderboard projections over the existing sync folder; no account or hosted
  service is required.

### Handheld Migration and Polish
- Add Steam Bridge preview/apply/remove support for lossless `shortcuts.vdf`
  files and `openbox --play <id>` launch dispatch.
- Add reviewable ES-DE `gamelist.xml` preview/apply with bounded parsing,
  explicit source identity, source-digest checks, stale-plan rejection, and
  transactional application.
- Add What's New/tips discovery, detail-pane Moments and Clips surfaces,
  query chips, kiosk settings, and localized UI coverage across all five stock
  locales.

### Artwork and achievements
- Add an optional SteamGridDB artwork provider for searching, previewing,
  applying, and bulk-matching covers, backgrounds, clear logos, icons, and
  banners with a local cache and `STEAMGRIDDB_API_KEY` configuration.
- Add deterministic local OpenBox launcher trophies with a persisted trophy
  case, separate from the optional RetroAchievements account integration.

### Corrective hardening
- Complete the 1.10.1 sweep of state, save, import, media, launch, sync, and
  frontend edge cases, with the full gate keeping changed-line coverage and
  release contracts green.
- Keep memory-root imports stable across supported Python pathlib
  implementations and ship a square vector icon accepted by Flatpak.

## [1.10.0] - 2026-09-08

### Safe Library Sync
- Disable unsafe legacy full-library publish/pull with an explicit error before
  mutation; preserve remote files and keep statistics sync available (ADR 0038).
- Add opt-in causal catalog sync with content-addressed events, device identity,
  tombstones, outbox acknowledgement, bounded validation, stale previews,
  recovery snapshots, and transactional recording at the canonical state
  boundary (ADR 0039).
- Preserve every concurrent field and tombstone alternative with stable review
  IDs, allowing independent conflict choices without silently acknowledging an
  unresolved alternative.

### LaunchBox Migration
- Add bounded LaunchBox XML preview/apply flows with explicit source IDs, path
  and emulator mappings, exclusions, deterministic preview tokens, stale-plan
  rejection, tamper detection, and transactional application (ADR 0040).
- Keep provider identity separate from numeric metadata IDs so distinct records
  cannot merge implicitly.

### Search, Facets & Shelf
- Wire the canonical JSON search and facet implementation through the HTTP
  surface, with bounded limits, hidden-item handling, library order, and an
  optional SQLite read model for large libraries.
- Add manual and shelf entry projection, editing, conversion, filtering, export,
  and health/doctor semantics while preserving entry type until conversion is
  explicit.
- Install all locale JSON assets with the system Makefile and verify locale
  endpoints from the staged installed tree.

### Launch & Performance
- Make launch reservations atomic by stable game ID and hold them until the
  configured tracker finishes, including wrapper-exit and child-process cases.
- Reuse the validated warm state cache for large-library writes while keeping
  direct state-store transactions isolated from mutable caller records and
  results, including nested containers.
- Recompute weighted picker requests so “Again” can produce a new result and
  handle mixed legacy timestamp formats safely.

### Packaging & Gates
- Keep AppImage and Flatpak packaging relocatable and complete across locales,
  desktop metadata, SBOM, update metadata, and installed-tree checks.
- Validate the x86_64 and emulated aarch64 paths, native WebKitGTK host build,
  frontend checks, UI smoke, coverage floors, and strict seven-run performance
  budgets for 10k/20k libraries.

## [1.9.0] - 2026-09-04

### Mood Match — Adaptive Cover Theming
- New **Settings → Appearance** toggles "Adaptive cover theming" and "Adaptive theming in Big Box" (`mood_match_enabled`/`mood_match_bigbox`), off by default.
- `static/mood.js` extracts a live 5-color palette (primary, ink, secondary, glow, tint) from the selected/focused cover and applies it to the selected card, detail hero, play button hover, and Big Box background/cover ring via `--mood-*` CSS tokens.
- New tokens added to `static/app.css :root` and all five stock themes; palette extraction is a fast 4×4×4 RGB bin quantizer with a documented upgrade path (ADR 0026).

### Picker
- New **"What should I play?"** picker replaces the random "Surprise me" button. Pick by available time, mood (action/chill/story/retro/party), familiarity (new/favorite), and number of players.
- `static/picker.js` dialog renders the top pick with an explanatory reason, quick Launch / Details / Again actions, and a "Just surprise me" fallback.
- `POST /api/v2/library/pick` returns scored, scoped recommendations via `pkg/parity/parity_picker.py` and `handlers/picker.py` (ADR 0028).

### Constellation
- New **Tools → Constellation** opens a full-screen, pan/zoomable relationship graph of the library.
- Backend `GET /api/v2/library/constellation` returns capped, deterministic nodes/edges by series, developer, publisher, genre, platform family, and co-play history.
- `static/constellation.js` runs a client-side spring-electric layout on a canvas; clicking a node dispatches `app:show-game` to select it in the library.
- Edge colors are tokenized as `--constellation-edge-*` and defined in all five stock themes (ADR 0028).

### Wrapped + Timeline
- New **Insights → Wrapped** opens a printable "Your Year in Games" report with playtime, sessions, streaks, progress, and top game/platform/genre.
- `GET /api/v2/insights/wrapped?year=YYYY` returns privacy-safe annual aggregates.
- New **History → Timeline** tab shows sessions grouped by day with covers and recording badges.
- `GET /api/v2/history/timeline?days=90` returns grouped sessions; recording values are basenames only (ADR 0029).

### Mastery
- New **Tools → Mastery** opens a completionist dashboard with stacked per-platform and per-decade bars over local progress states (never/played/beaten/completed/mastered), plus a RetroAchievements column.
- `GET /api/v2/insights/mastery` returns platform/overall/decade aggregates read from the existing RA disk cache — zero new network calls (ADR 0030).
- `static/mastery.js` renders tokenized `--mastery-*` segments (defined in all five stock themes); clicking a segment filters the library to that platform.

### Game Night
- New **Big Box → Game Night** party mode: set players (2–8) and session length, build a couch-multiplayer queue, spin the wheel, launch, and advance rounds.
- `pkg/parity/parity_party.py` filters by `max_players`, couch platforms / `controller_support`, path usability, and a 3x session-length budget; sorts rating-first with a random tiebreak (ADR 0031).
- Additive routes `POST /api/v2/party/queue`, `GET /api/v2/party/queue`, `POST /api/v2/party/next`; queue + round index persist in settings and survive restarts.
- `static/party.js` wheel, "Up next" cover strip, gamepad support via the existing `pollGamepads` edge detection, and keyboard fallback (arrows/Enter/N/Escape).
- Fixed M2 latent bug: `POST /api/v2/library/pick` hung on a live server because the handler re-read the already-consumed request body; POST handlers now take the parsed `payload` argument (ADR 0031).

### Fixed
- **Constellation canvas was blank for all users**: canvas 2D ignores CSS `var()` colors (assignments silently keep black), so nodes and edges were invisible on dark themes. Colors now resolve via `getComputedStyle` with keyword fallbacks (ADR 0027).
- **Constellation layout exploded**: unclamped spring-electric steps teleported nodes off-canvas on tick one. Steps are clamped and repulsion corrected to Fruchterman-Reingold `k²/d` so pairs settle near distance `k` (ADR 0027).
- **Raw i18n keys in freshly opened UI**: module-level `t()` maps froze before the async locale arrived (Constellation kind labels), and the Insights panel rendered before it. Label maps resolve lazily and the panel re-renders on `localechange`.
- Constellation loading indicator now hides after a successful render.

### Architecture — Parity Shims & State Registry
- Deleted all 28 root-level `parity_*.py` compatibility shims; the `MetaPathFinder` in `pkg/parity/__init__.py` is now the sole flat-import bridge (ADR 0003).
- Central `pkg/state/_deps.py` registry replaces 4 private `_ns()` helpers in `pkg/state/{cache,launch,media_probe,sse}.py`; `webapp_state._populate_deps()` registers all exported names at import time (ADR 0009).

### SQLite Read Model Graduation
- `OPENBOX_ENABLE_SQLITE_READ=1` now actually changes behavior: `GET /api/explorer/facets` uses SQLite GROUP BY with `query_parity_check()` safety net; new `GET /api/v2/library/search?q=&limit=` uses FTS5 (or LIKE fallback). Default off = byte-identical behavior (ADR 0032, amends 0014).

### LaunchBox Library Migration
- New `POST /api/v2/import/launchbox/preview` and `POST /api/v2/import/launchbox/apply` parse LaunchBox XML exports and merge via `merge_imported_games`. Emulator mappings are reported, not silently applied (ADR 0033).

### Big Box Video Snaps
- Big Box stage mode now shows looping gameplay videos when available, with 600ms debounce, BGM ducking, and `prefers-reduced-motion` support. Falls back to static covers (ADR 0034).

### Library Sync via Mounted Folder
- New `POST /api/v2/library/sync/publish` and `POST /api/v2/library/sync/pull` extend cloud sync to the full library with tombstones for deletions and last-writer-wins conflict resolution. Stats sync remains separate (ADR 0035).
- **Superseded in 1.10.0:** the legacy full-library routes now fail closed before mutation; use the opt-in causal catalog transport described by ADRs 0038–0039.

### Manual/Shelf Entries
- New `POST /api/v2/library/manual-entry` adds games without a local file path (physical media, board games, console games). Marked with `manual_entry: true` (ADR 0036).

### Gate & Hygiene
- `scripts/check_tests.py` now auto-wraps itself under `xvfb-run -a` when available, guarded by `OPENBOX_HEADLESS_GATE=1`.
- Corrected stale JS module count in `AGENTS.md` (27, not 20).

## [1.8.0] - 2026-09-02

### Navigation & Routing
- **Keyboard and gamepad navigation** for the library grid and list view (arrows/Home/End/Page, `f` favorite, Escape clear, gamepad via configurable controller map with edge detection) (ADR 0021).
- **Hash routing**: refresh and shared links restore platform/playlist/preset/query/selection/sort via `#/key/value` hash fragments (ADR 0021).
- **Sortable list-view columns** with persisted direction (`list_sort`/`list_sort_dir` settings); screenshot lightbox with prev/next/zoom; cover skeleton loading shimmer.

### ScreenScraper Provider
- **Per-ROM-hash metadata and media scraping** with credentials in `~/.env`, 1 req/s throttle, 429/5xx backoff, 30-day disk cache, region-priority media selection, and an https-only URL guard (ADR 0022).
- Additive v2 routes: status/test/search/info/match (batch, cancellable)/apply (durable job, downloads outside the state lock).
- Deliberately not wired into the LaunchBox match-review pipeline (ADR).

### Custom Gamescope Presets
- **User-defined presets** (≤16, unique names, bounded ints) with per-game override; per-game `gamescope_preset` wins over global (completes ADR 0016).

### Library Export
- **JSON/CSV export** with `all`/`platform`/`playlist` scopes, shareable-by-construction field projection, media paths opt-in, collision-safe filenames, and newest-10 rotation (ADR 0023).
- Additive v2 routes: queue durable job, download with Content-Disposition, list exports.

### ARM64 & Flathub Prep
- **aarch64 AppImage** release artifacts alongside x86_64; architecture-aware self-update refuses non-matching-arch releases (ADR 0024, un-defers ADR 0013).
- CI matrices build/attest/publish both arches (aarch64 on `ubuntu-24.04-arm`).
- Flatpak manifest runtime bumped `org.gnome.Platform 46` → `49`; AppStream `<content_rating>`, `<developer>`, and `<screenshots>` added; `docs/flathub-checklist.md` (submission stays a maintainer decision).

### Play Insights (Library)
- Play Insights now renders in the library with 30/90/365-day ranges, lazy IntersectionObserver load, debounced reload, and top-games deep links.

### Fixed
- `gamescope_preset`/`mangohud_enabled`/`show_insights` settings persisted instead of silently dropped (M0 whitelist bug).
- Context-menu "add to playlist" (`addGamesToPlaylist`) and Big Box "Achievements" (`openAchievements`) no longer throw ReferenceErrors.
- Chosen UI language now survives reload via `openbox-locale` localStorage.
- `app:state-refreshed` event dispatched (debounced) from `library.js refresh()`.
- Changed-line coverage gate skips unmeasured test/script files (ADR 0025).

## [1.7.2] - 2026-09-01

### Localization

- Full **i18n system** with `data-i18n` attributes in `index.html`, `t(key)` in JS via `static/i18n.js`, and JSON locale files for **English, Spanish, German, French, and Portuguese** in `locales/`.
- Settings → Interface language selector populated from `available_locales` in `public_settings`; switching re-translates the UI without reload.
- `scripts/check_i18n.py` gate verifies 100% key coverage across all locale files; wired into `make check`.
- Removed the "Localization is planned for a future release" note; localization is now live.

### Scale Foundation

- Optional **SQLite read model** (`pkg/state/sqlite_readmodel.py`) behind `OPENBOX_ENABLE_SQLITE_READ=1` env flag. Provides FTS5 full-text search (with LIKE fallback), indexed filtered queries, and GROUP BY facets. Disabled by default; zero behavior change when off.
- `query_parity_check()` verifies SQLite results match the JSON read path.

### Deck Polish

- **Gamescope presets**: 8 profiles (Steam Deck, HD, 1080p, 1440p, 4K, integer, stretch, borderless) in `pkg/parity/parity_gamescope.py`; selectable in Settings → Controller.
- **MangoHud** performance overlay toggle; `apply_mangohud_env()` sets `MANGOHUD=1` on game launch when enabled.
- Controller bench tab in Settings with live gamepad SVG visualization.

### Emulator Health

- **BIOS SHA1 drift detection** in Launch Doctor: reports `BIOS_SHA1_DRIFT` when a BIOS file exists but its hash doesn't match the expected value in `emulator_defs/*.yaml`.
- Health badge CSS classes (ok/warn/fail) with tokens in `static/app.css` and all 5 themes.
- `GET /api/v2/emulators/registry?health=1` returns `bios_ok`/`firmware_ok`/`core_ok` per adapter.

### Smart Collections & Backup Diff

- **Visual chip builder** for filter presets: `rules_to_chips()` and `chips_to_rules()` in `pkg/parity/parity_filter_presets.py` convert between preset rules and UI chip descriptors.
- **Backup diff**: `GET /api/v2/backup/diff?archive=<name>` compares current library against a backup archive, returning added/removed/changed game IDs and settings change status.

### Gates & Release

- `scripts/check_i18n.py` wired into `scripts/check_tests.py` as a strict gate.
- New runtime module `pkg/state/sqlite_readmodel.py` added to `runtime_modules.txt` (115 entries).
- 6 new locale-serving GET routes + 1 backup diff v2 route.
- Coverage: 81% total (floor 70%), web_app 55% (floor 54%), sqlite_readmodel 90% (floor 85%).
- Token baseline: 0 (15 new tokens across gamepad + health, all in `:root` + 5 themes).
- ADRs: `docs/adr/0014-sqlite-read-model.md`, `docs/adr/0015-i18n-system.md`.

## [1.7.1] - 2026-08-29

### Play Insights

- Local-first **Play Insights** dashboard: 366-day heatmap (levels 0-4), current/longest streak, top platforms/genres, momentum (last 30 vs previous 30) from `history` + `games` — no new storage, no telemetry. `GET /api/v2/insights/summary` + `GET /api/v2/insights/heatmap?days=&end_date=`.

### Performance

- Virtual spacer-window library grid with `localStorage['openbox-virtual-grid']` kill-switch, `IntersectionObserver` + `contain-intrinsic-size`, rAF coalescing preserved.
- Trigram search off main thread via `static/worker.search.js` with main-thread fallback; identical results.
- `pkg/state/cache.py` `FacetCache` LRU (64) + budget + epoch bump on `_invalidate_all()`; `state_store.py` 50 ms micro-batch coalesce, single fsync.
- `scripts/perf_bench.py` now supports `--json-out` alias and artifact-friendly JSON; gates remain 10k/20k (20k <15 ms for insights heatmap).

### Setup & Launch Doctor Polish

- Setup preview `preview_document` now includes human `message` (“Found 342 games — 12 need your pick →”) for progress storytelling.
- Launch Doctor every blocking check now carries `fix_action {kind, label, payload}` (`flatpak_install`, `reveal_bios_path`, `pick_core`, `explain_token`) — actionable buttons instead of red badge only.

### Frontend & Themes

- New tokens in `static/app.css` `:root`: `--overlay-insight-cell-0`…`--overlay-insight-cell-4`, `--border-insight`, `--shadow-insight`, `--surface-insight-card`, `--focus-ring`; all 5 themes updated.
- Insights panel CSS: cards, heatmap grid 53×7, ranked lists, streak, legend; lazy-loaded via `static/insights.js`.

### Gates

- `runtime_modules.txt` + shim `parity_insights.py`, `handlers/insights.py` wired; `routes.py` 4 new GETs; `v1_contracts.json` unchanged (frozen).
- `make check` green: ruff, py_compile, `check_tokens` 0, `check_v1_contract` 60 routes, `check_runtime` 114, `check_frontend` eslint/tsc.

## [1.7.0] - 2026-08-26

### Library Setup Center

- Guided **Set up library** workflow with preview-before-commit imports, paginated review, emulator readiness, metadata enrichment, and completion actions.
- Side-effect-free scan previews with idempotent commit, stale-preview guards, and `import_batch_id` tagging for post-import filtering.

### Activity Center

- Durable operation service backed by `operations.json` with queued/running/cancelling/done/partial/error/cancelled/interrupted states.
- Persistent top-bar Activity control, SSE progress, cancellation, retry/resume, and legacy `/api/jobs` compatibility.

### Launch Doctor

- Preflight validation for game paths, adapters, Flatpak/native executables, BIOS/firmware, and tokenized launch arguments.
- Registry-driven emulator detection with explicit ambiguity handling and launch precedence rules.

### Additive v2 API

- Exact `/api/v2/*` routes for setup preview/commit, emulator registry, launch preflight, metadata match review, and durable jobs (see ADR 0010).
- Stable error codes for preview staleness, unresolved candidates, job conflicts, and cloud sync failures.
- Canonical `library.json` schema remains version **6**; previews and operations use separate disposable storage.

### Performance & scale

- Formal support target of **20,000** games with query-cache correctness, bounded index fallback, and performance gates.

### Packaging

- Release-gated **x86_64** artifacts: Ubuntu 22.04 **AppImage** and **Flatpak** (runtime 25.08).
- No Flathub store submission in this release; no telemetry added.

## [1.6.0] - 2026-08-23

### Architecture & State Management

- Decomposed `webapp_state.py` into focused state modules: `pkg/state/imports.py` (import orchestration, duplicate merging, auto-import), `pkg/state/commands.py` (command execution), and `pkg/state/registry.py` (process and session tracking with typed `Session` dataclass), keeping a lightweight backwards-compatible re-export facade.
- Centralized launch token expansions (`{path}`, `{name}`, `{dir}`, `{stem}`, `{platform}`, `{app_id}`, `{heroic_app_id}`, `{lutris_id}`, `{rom_name}`, `{DataDir}`, etc.) into `pkg/parity/launch_tokens.py`.
- Consolidated caches and locks into coordinated `CacheEpoch` dataclass with atomic full invalidation (`_invalidate_all()`).

### Frontend & Accessibility

- Replaced details/summary tools dropdown with fully accessible WAI-ARIA button and menu pattern (`#toolsButton`, `#toolMenu`, and `#toolsWrap.open`) supporting full keyboard navigation (Arrows, Home, End, Escape, Tab).
- Memoized search index with LRU cache, debounced input, and bounded trigram expansion for instant lookups across 20k+ games.
- Implemented dialog focus traps with inert fallbacks and proper focus restoration.
- Memoized grid geometry calculation for faster library view rendering.

### Security & Hardening

- Added `frame-ancestors` directive to Content-Security-Policy (CSP) headers.
- Hardened exception handling across handlers, state imports, commands, and SSE streams to eliminate broad except catches and add structured error logging.
- Added input validation and authentication checks to native dialog, window, and emulator scan endpoints.
- Added performance benchmark write-path gate (<500ms for 10k games).

## [1.5.1] - 2026-08-19

### Performance

- Optimized state writes with dirty-field tracking, batched snapshot persistence, and cached library projections for large libraries.
- Accelerated import scanning, metadata batching, and archive inspection throughput.
- Streamlined BigBox CoverFlow rendering and indexed title search matching.
- Improved native host startup responsiveness with non-blocking IPC polling.

### Changed

- Enhanced cross-store import consolidation across Steam, Heroic, Lutris, Faugus, and ROMs using canonical identity normalization.
- Hardened CLI help formatting and argument parsing for headless and native host invocations.
- Updated parity compatibility shims and LaunchBox feature matrix documentation.

### Fixed

- Ensured completed background job futures are released synchronously to eliminate future and memory retention.
- Hardened import endpoint error handling and input validation against malformed payload structures.

## [1.5.0] - 2026-08-18

### Added

- Edit Game modal now features Previous (← Prev) and Next (Next →) navigation buttons to rapidly cycle and edit games in the active filtered/sorted library without reopening the modal.
- Media cleanup can now be scoped to single platforms in addition to full library scans via `POST /api/media/cleanup`.
- Added "Reset play statistics" to the game right-click context menu and bulk edit wizard, clearing `play_count`, `playtime_seconds`, and `last_played`.
- Filter presets and smart filter playlists can now filter games by capability rules: `has_saves`, `has_achievements`, `has_missing_media`, and `has_highscores`.
- Added `Ctrl+Alt+Q` (and `Ctrl+Alt+R`) global shortcut to shuffle and focus a random game in the desktop grid and list views.
- Search and filter queries now support acronym matching for game titles (e.g., `oot` matches *The Legend of Zelda: Ocarina of Time*, `mgs` matches *Metal Gear Solid*, `sotn` matches *Castlevania: Symphony of the Night*).
- Expanded dynamic launch variables for custom emulators and launch commands, supporting `{ImagePath}`, `{dir}`, `{Dir}`, `{file}`, `{File}`, `{stem}`, `{FileNameWithoutExtension}`, `{Platform}`, `{EmulatorDir}`, and `{DataDir}`.
- Added Proton and Wine prefix manager (`/api/wine/*`), Faugus scan and import (`/api/faugus/*`), and Eden Switch emulator definition (`emulator_defs/eden.yaml`, later renamed `eden-switch.yaml`).
- Added canonical identity normalization across Steam, Heroic, Lutris, Faugus, and ROMs with duplicate game consolidation in library health checks.
- Added `--fullscreen-width`, `--fullscreen-height`, and `--resolution <WxH>` CLI flags to control kiosk and native window viewport sizing.

### Fixed

- Resolved frontend module reference errors, prevented media dialog DOM accumulation, fixed play queue and tag selected game lookups, and expanded BigBox menu controller navigation.
- Worker job queues and webapp state cleanup now guarantee cleanup on failure and process termination to prevent queue and process leaks.
- Preserved shared media files during media deletion via realpath reference counting.
- Stale Unix socket single-instance focus handling and native host boot cleanup now recover cleanly from crashed instances.

### Hardened

- Active sessions are now persisted and reconciled against PID, start time, and cmdline verification, marking abandoned sessions and reattaching watchers.
- Launch preparation is transactional with explicit 8-phase lease tracking.
- Backups and exports centralize credential and secret redaction with manifest tracking, preserving local secrets on restore.
- Performance benchmark runner covers full operational matrix with 10k game scaling gates.

## [1.4.0] - 2026-08-17

### Fixed

- AppImage and Flatpak now bundle every static module, fixing 404s for util.js, state.js, library.js and other chunks that left the top bar unresponsive. Routes now handle future JavaScript chunks without manual table updates. Fixes #19.
- AppImage bundling now creates parent directories for pkg/parity modules so the build does not fail on packaged layouts.
- Build provenance, SBOM generation and packaging tests now cover the full static set so the UI ships complete.

### Changed

- Repository layout reorganized: docs moved to docs/, tests to tests/ and parity modules to pkg/parity with backwards compatible shims at root. Agent conventions and layout docs added.
- CI, test runner, coverage gates and token hygiene updated to handle both flat and packaged layouts. Docs paths fixed after reorg.

## [1.3.0] - 2026-08-16

### Hardened

- Plugin execution now uses bubblewrap with isolated namespaces, no network access, and temporary mounts for home, temporary, runtime, and removable-media paths when the host supports it. If the sandbox cannot be created, enabled plugins are skipped by default; `OPENBOX_ALLOW_UNSANDBOXED_PLUGINS=1` is an explicit opt-in for trusted local plugins.
- Gamescope regression tests now launch in their own process groups and terminate the full group on timeout, preventing nested gamescope processes from surviving the test gate.

### Changed

- Cloud sync, save and backup restore, launch handling, settings validation, metadata application, Lutris import, 7z validation, webhook validation, filter matching, and game resolution were split into focused helpers, keeping the security-sensitive paths easier to audit and test.
- The background job manager now has dedicated coverage for retries, cancellation, queue and name limits, bounded results, shutdown, and completed-future cleanup.
- Dead backend code and obsolete browser, screenshot, migration, and performance-capture scripts were removed.
- From-source setup documentation now explains the tokenized UI URL and the supported `OPENBOX_ENV_FILE`, data-directory, home-directory, and user-config locations.
- CI and release tooling now use the refreshed GitHub Actions and JavaScript dependencies, with CodeQL action components kept on one version and grouped Dependabot updates for future changes.

## [1.2.0] - 2026-08-15

### Fixed

- SteamOS AppImages no longer export bundled libraries into the host shell, fixing startup failures where `/bin/bash` could not resolve `rl_print_keybinding`.
- Webhook delivery rejects non-public destinations, pins validated DNS results, disables proxies and redirects, and bounds response reads.
- Library and save backups use private atomic files, reject unsafe archive entries, and protect restore paths against symlinks and archive replacement races.
- Native bridge authorization now requires the exact OpenBox origin, including its dynamic port.
- Gameyfin validates IDs before path construction, contains filesystem operations under the install root, requires HTTPS, and verifies supplied checksums.
- 7z extraction rejects links, operates on a bounded snapshot, and validates the staging tree before promotion.
- Media and document reads enforce approved roots, including symlinked parent checks.
- Environment loading accepts only owner-controlled files and supported keys, and no longer searches the current directory.
- Job and SSE queues now have explicit capacity, expiry, cleanup, and slow-client behavior.

### Changed

- Release artifacts require Ed25519 signatures against the pinned production public key.
- Release jobs separate build, provenance attestation, and publication permissions and refuse asset overwrites.
- Build and CI inputs are pinned, the SBOM is generated from the completed AppImage, and Puppeteer 25.7.0 resolves the audited npm dependency issues.
- Plugin catalogs require a pinned digest, HTTPS package URLs, and package checksums.

## [1.1.0] - 2026-08-15

### Fixed

- Cloud sync: the local-wins merge branch contained a dead condition (`remote_played > local_played` can never be true there), so newer per-field remote values were silently dropped.
- State backup now mirrors the latest committed primary, staged atomically, instead of aliasing the brand-new write.
- Plugin environment filtering fixed a typo (`GAMEFYIN_` -> `GAMEYFIN_`), so correctly spelled Gameyfin variables are stripped from plugin subprocesses.
- Play queue: skip flags recorded while advancing are now written back to state before a valid item is returned, so they can no longer silently disappear.
- Queue `path_exists` now checks the filesystem instead of reporting any nonempty path string as existing.
- OBS status: `recording` now requires a recording file produced within the last two minutes instead of reporting any running OBS process as actively recording.
- Steam and Lutris imports now verify the Flatpak app is actually installed (`flatpak info`) before building a `flatpak run` command.
- IGDB: time-to-beat came from a nonexistent `time_to_beat` field on the games endpoint. It now queries the separate `game_time_to_beats` endpoint and converts its seconds value to hours.
- Gameyfin: catalog requests the provider list once; raw responses are returned open and closed by the caller; the tautological `str(folder) if installed else str(folder)` is gone.
- Job manager: completed futures are now released via a done callback so job bookkeeping cannot accumulate indefinitely.
- Webhook retry: the injected clock now measures the sleep duration and warns when the wall-clock sleep overshoots.
- The emulator-defs YAML fallback parser no longer decides a key is a list based on whether its name ends in "s"; indented values build sequences from the actual shape.
- Native dialog bridge: selected paths are now JSON-quoted strings, so paths with spaces or quotes produce valid JSON and no longer leak the `g_strescape` allocation.
- Ed25519 point decoding now rejects out-of-range coordinates, small-order points, and off-curve values in both `updates.py` and `scripts/verify_release.py`, and checks the canonical scalar before point arithmetic.
- `remove_exclusion` returns the number of removed entries; the API route reports `removed` truthfully.
- `sanitize_settings` no longer iterates a non-dict input into garbage dropped-key lists.
- The 7z archive validator counts a final member even when the listing omits the trailing blank separator.
- Screenshot capture: the previously ignored `window_hint` now selects active-window flags for gnome-screenshot, spectacle, and scrot.

### Changed

- `_tdp_args` returns only the argument list; the unused milliwatt value is gone.

## [1.0.1] - 2026-08-15

### Fixed

- Big Box hybrid mode: platform buttons were emitting a broken `data-bigbox-AppState.platform` attribute that the click handler never matched, so switching platforms did nothing. The attribute now matches the selector.
- IGDB search sent a malformed `&AppState.platform =` query parameter instead of `platform=`, dropping the platform hint from searches.
- Custom-field keys in the details pane were rendered without escaping; a crafted key could inject HTML. Keys and values are now both escaped.
- The session token stayed in the browser address bar after load. It is now scrubbed from history immediately, with deeplink parameters preserved.

### Changed

- CSP tightened: `script-src 'self'` without `'unsafe-inline'`, plus `object-src 'none'` and `base-uri 'none'`.
- Requests without a Host header are now rejected instead of bypassing the loopback check.
- The SSE stream now carries the same security headers as every other response.
- The startup URL printed to stdout no longer contains the session token.
- The updater verifies an Ed25519 signature when a release publishes one, and skips with a loud warning while the public key is still the placeholder.
- WebKit rendering defaults changed: dmabuf renderer disabled unless `OPENBOX_ENABLE_DMABUF` is set (fixes silent window failures on AMD GPUs, including Steam Deck), and hardware acceleration switched to on-demand.

### Hardened

- The native host now validates full URIs (scheme, host, no userinfo, no control characters) before handing anything to the default handler.
- Reveal-in-folder is restricted to paths under the data directory or home directory.
- The native bridge rejects suspicious payloads instead of evaluating them.
- Plugin catalog downloads now require a valid sha256 checksum; entries without one are refused.
- Plugin subprocess environments are scrubbed of token, password, secret, and API-key variables.
- `before_launch` plugin hooks can no longer swap the launch binary or move the working directory outside the game or data directories; tampered results fall back to the original command.

### Fixed (launch reliability)

- AppImage launches now route through the fallback ladder instead of exec-ing the native host directly, and all launch failures are written to `~/.local/share/openbox-game-launcher/openbox-launch.log` instead of vanishing on a double-click.
- The native host writes its own log and the single-instance message is no longer invisible.
- Game Mode with no kiosk browser installed now prints the server URL instead of failing silently.

### Verification

- `./run_all_tests.sh`: 47 test files, 0 failures.
- `make check`: lint, compile checks, coverage floors green.
- CI smoke test now covers Big Box platform switching and IGDB search parameters; JS linting runs in CI; Dependabot watches GitHub Actions and npm.

## [1.0.0] - 2026-08-14

### Added

#### Native window (native-first)

- `native_host.c` (C, WebKitGTK) renders the same `index.html`, `app.js`, and `app.css` as the web UI in a native window, with smooth scrolling, hardware acceleration, and the app's exact background color. The native host owns server lifecycle, single-instance locking, minimize-to-tray, window geometry persistence, and a fallback ladder (system-browser chrome-less app window, then the default browser) when WebKitGTK is missing or the host fails to start.
- `openbox` and `openbox-native` launchers resolve the share directory across repo, Makefile/Flatpak, and AppImage layouts; `openbox --web` remains the development opt-out to the loopback web UI in a browser.
- Native IPC: `/api/native/*` routes with dynamic capability reporting, plus a JS↔C bridge (`window.openboxNative`) for native dialogs, external opens, reveal-in-file-manager, and window chrome including Big Box fullscreen enter/exit.
- Server-Sent Events: `/api/events` streams session and job events; the job manager emits observer events and polling remains the fallback. SIGTERM/SIGINT teardown stops running sessions and drains work before exit.

#### State and API contract

- Schema v5 adds a host-owned `ui_state` block; existing games, settings, playlists, and history migrate untouched.
- The v1 API contract is frozen: `contracts.py` + `v1_contracts.json` (60 routes) with `scripts/check_v1_contract.py` wired into the coverage gate and CI, and `test_v1_aliases.py` pinning legacy aliases.

#### Batch metadata auto-match

- One "Auto-match library" action binds every unmatched game whose title exactly matches the LaunchBox Games Database, replacing the one-game-at-a-time dialog flow. Only exact normalized-title hits qualify, so ambiguous titles are left unmatched for manual confirmation.

#### Frontend

- Grid cover-grouping by aspect ratio (default), persisted as `cover_grouping` and toggleable from the library header.
- The topbar regroups into Library, Actions, and Tools zones; the empty-state import surface covers every storefront path.
- The dialog manager traps focus and closes on Escape.
- Scroll-lag fixes: rAF-coalesced grid rendering, backdrop blur removed from the base scroll path, hover-gated cover transitions, and a constrained workspace grid row.

#### Tests and documentation

- `test_native_ipc.py` and `test_sse.py` cover the native bridge and the event stream.
- The screenshot pipeline now waits for Big Box and game-detail views to settle and enriches fixture metadata (ESRB, max players, play time, region, play mode, wiki links).
- `docs/adr/0001-native-host.md` and `docs/native-host-contract.md` document the host/server split and the IPC contract.

### Changed

- The 260-method `Handler` class is split into capability mixins under `handlers/` (data, library, settings, media, metadata, imports, sessions, extensions, health, emulators, native). `web_app.py` drops from 3,755 to 1,628 lines and keeps server plumbing, shell/SSE serving, bootstrap, and lifecycle; each mixin's methods resolve the live `web_app` namespace at call time, so response bytes and route wiring are unchanged. Authentication is centralized in dispatch and route tables resolve module-qualified method names.
- The removed Tk interface no longer ships: AppImage dependencies drop python3-tk/tcl/tk in favor of WebKitGTK 4.1 and GTK dev headers, and the AppImage installs the `handlers/` package. CI compiles the native host (libwebkit2gtk-4.1-dev) on pull requests so C build breaks fail early, and release CI ships the compiled host and the logo asset.
- Packaging installs the runtime modules and `handlers/` (tracked in `runtime_modules.txt`), with SHARE resolution for Makefile/Flatpak layouts.

### Fixed

- The AppImage build now creates the `handlers/` directory so the handler split installs correctly.
- The `gen_sbom` usage example version, stale 0.9.0 release-date and localization claims, and SECURITY.md support rows (the 1.0.x row is pinned in tests).

### Verification

- Ran `./run_all_tests.sh`: 47 test files, 0 failures.
- Ran `make check`: lint, compile, tests, coverage floors (59.0% total vs 55.0% floor; 65.0% `web_app.py` vs 44.0% floor), and the v1 contract check all pass.
- UI smoke test (`scripts/ui_smoke.sh`) boots a real server, drives the grid, and asserts the Tools menu still opens under every stock theme with no page errors.

## [0.9.0] - 2026-08-12

### Added

#### LaunchBox media catalog and archive manuals

- Full LaunchBox Games Database media downloads beyond covers, backgrounds, and screenshots: box backs, box spines, 3D boxes, clear logos, fanart, banners, title screens, cart fronts, cart backs, discs, and advertisement flyers. The metadata dialog, bulk download dialog, media audit, artwork gallery, image groups, and the auto-import setting all accept the expanded type set.
- Manuals are not in the LaunchBox feed, so the manual option now pulls a PDF or text manual (`MANUAL_SUFFIXES = (".pdf", ".txt")`) out of the game's own archive. The finder ranks `manual.pdf` first, then shortest and most recent candidates, caps the candidate list at 8 to stay safe on pathological archives, copies the winner next to the game's media, and never blocks a sync on a bad archive. When nothing is found, the game records a `manual: no manual in this archive` note that the UI surfaces.
- Metadata search maps the app's own platform names to their LaunchBox spellings: `Game Boy` to `Nintendo Game Boy`, `PlayStation` to `Sony Playstation`, `GameCube` to `Nintendo GameCube`, `Xbox` to `Microsoft Xbox`, and 22 more (26 aliases total, including `PC` to `Windows` and `DOS` to `MS-DOS`). Exact-name searches now rank platform-correct results first.
- The LaunchBox Games Database dialog shows library coverage facts (matched games, match ratio, and per-field media counts) once the local database is ready.
- Batch auto-match: one "Auto-match library" action binds every unmatched game whose title exactly matches the database, instead of matching one game at a time. Only exact normalized-title hits qualify, so ambiguous or partial titles are left unmatched for manual confirmation rather than guessed onto the wrong record.

#### Desktop window

- The desktop UI opens in a chrome-less app window by default instead of a browser tab: a Chromium-family browser opens with `--app=`, Firefox falls back to a separate window, and with no compatible browser the default browser is used. The Settings panel controls this with an "Open the UI in" option, and `--app-window` / `--no-app-window` override it at launch.

#### Engineering gates

- `make check` runs ruff lint, compile checks over every runtime module and test, the full test suite under coverage, and coverage floors in one command. CI enforces it on push, pull requests, and a weekly schedule. At the time, floors in `scripts/check_tests.py` were 60% total and 48% for `web_app.py` (now ratcheted higher; see `scripts/check_tests.py`), and the floors fail the build when coverage regresses.
- A version-sync check (`scripts/check_version_sync.py`) fails when `updates.py` disagrees with the README badge, metainfo, PARITY.md, the bug report template, or CHANGELOG, so a release can no longer ship with a stale version claim.
- Dev-only tooling (ruff, coverage) is pinned in `pyproject.toml` and lives in `.venv-dev`; the runtime app still has zero third-party dependencies.

#### HTTP layer

- The two monolithic dispatch chains (a 613-line GET and a 195-line POST if-chain) became a route registry in `routes.py`: 109 GET and 126 POST entries, each a named `Handler` method or dotted handler spec, with zero behavior change during the mechanical extraction. The contract-frozen v1 surface is 60 routes (`v1_contracts.json`).
- Structured errors in `api_errors.py`: every failure carries a stable machine code (`BAD_REQUEST`, `GAME_NOT_FOUND`, `MEDIA_NOT_FOUND`, `ROUTE_NOT_FOUND`, `MEDIA_JOB_RUNNING`, `STATE_UNAVAILABLE`, ...) and a per-request id that appears in the UI and the diagnostic log. POST handlers re-raise `ApiError` unchanged and convert legacy `ValueError`s into `400 BAD_REQUEST` instead of leaking them to the generic 500 path.
- A versioned `/api/v1` surface aliases the stable routes; legacy paths keep working for older clients.
- The library payload is gzip-compressed once per state change and served with a `private, no-cache` ETag, so polls get 304s when nothing changed: 5,000 games serve in about 2 ms at 638 KB instead of 13.8 MB (measured in `docs/development/PERF.md`).
- Settings saves now drop unknown keys against the settings key registry (`settings_schema.py`) with a diagnostic warning, instead of persisting junk from a stale client.

#### Reliability

- Rolling state snapshots: the state store keeps the last 5 committed states as timestamped JSON copies under `library.json.snapshots/`, rotated on every commit. `/api/state/recover` gained `dry_run` (preview what recovery would do) and `snapshot` (restore a named point in time) modes; snapshot names are strictly validated.
- Background jobs keep a bounded history of the last 50 finished jobs, exposed at `/api/jobs` and rendered in the Library Audit dialog as a jobs panel.
- Graceful shutdown: Ctrl-C / SIGTERM now stops running sessions and drains webhooks in the `finally` block instead of stranding game processes.
- The browser's session poll runs every 1s while a game is running and every 10s when idle, cutting idle wakeups on handhelds.
- Log redaction now covers RetroAchievements key and `client_secret` shapes in addition to tokens, passwords, and authorization headers.
- A local-only diagnostic report packager (`/api/diagnostic`) bundles redacted logs, system facts, and the version for pasting into issues.

#### Frontend

- `index.html` shrank from 3,117 lines to a 485-line shell; the JS and CSS live in `static/app.js` and `static/app.css`, served over `/static/*` with ETag caching and a filename whitelist. The server injects the token into the asset URLs so script and stylesheet loads authenticate.
- All 30 browser state globals moved into one `AppState` object; browser-only preferences (library view, image group, badge visibility, sidebar sections) persist through `localStorage` with a versioned key.
- Server errors surface in a persistent, dismissible banner with a "Copy details" action that includes the request id, and `window.onunhandledrejection` routes internal errors there.
- The `api()` helper maps 45 stable routes to `/api/v1` through a single `API_V1` map, so a future v2 rename is a one-object change.
- Accessibility: every dialog is `aria-modal`, toasts and lifecycle messages are live regions, the label floor rose from 11px to 12px, and the library heading leads the workspace.
- The interface language selector now ships English-only with an honest note; the five partial translations were removed until real localization lands.
- `scripts/ui_smoke.sh` boots a real server and drives the grid with puppeteer, asserting the grid renders, selection works, and no page errors fire.

#### Release and supply chain

- `scripts/gen_sbom.py` produces a CycloneDX 1.4 SBOM of the runtime modules, bundled data files, and the bundled Python stdlib.
- `scripts/sign_release.py` (Ed25519, maintainer-only) and `scripts/verify_release.py` (pure-stdlib RFC 8032 verification) sign and check release artifacts; `test_release_signing.py` proves the round trip and tamper detection.
- `scripts/release.sh` chains version sync, the make check gate, AppImage build, SBOM, checksum, optional signing, and a release notes draft, stopping before the human publish step.
- `scripts/gen_api_docs.py` generates the API v1 contract page from the live route tables.

#### Documentation

- `docs/reliability.md`: a 23-scenario edge case catalog (truncated state, full disk, orphaned sessions, wrong credentials, huge archives, broken symlinks, 20k-game libraries) with expected behavior and verification status per row.
- `SUPPORT.md`: the platform and runtime matrix plus reporting guidance.
- `TRIAGE.md`: response targets and the triage flow.

### Fixed

- Duplicate media cleanup now scans every media field, not just covers and backgrounds.
- Latent undefined names in `web_app.py` that would have crashed their code paths on first use: `automation.DEFAULT_ATTEMPTS`/`DEFAULT_TIMEOUT` (module referenced instead of the imported names) and `contained_path`/`read_limited` (used but not imported from `backend_io`).
- A stale `Request` import in the media catalog downloader.
- Lint debt across the gate rule set: default-argument calls (`home=Path.home()`), loop-variable closures, unused variables, lambda assignments, missing `check=` on `subprocess.run`, shebangs, and import placement.

### Verification

- Ran `./run_all_tests.sh`: 45 test files, 0 failures.
- Ran `make check`: lint, compile, tests, and coverage gates all pass (56% total, 44% `web_app.py`, against the then-current floors).
- UI smoke test (`scripts/ui_smoke.sh`) boots a real server and drives the grid with no page errors.
- `python3 scripts/check_version_sync.py` passes at 0.9.0.
- Perf bench at 5,000 games: gzip library 1.9ms / 638KB vs 13.7ms / 13.8MB plain (see `docs/development/PERF.md`).

## [0.8.2] - 2026-08-12

### Added

- Added Web UI surfaces for the persistent play queue, normalized game tags, Notification Center, and signed webhook settings.
- Added `/api/queue`, `/api/tags`, `/api/notifications`, and `/api/webhooks` contracts with bounded state, secret redaction, and destination validation.

### Fixed

- Box art now keeps its natural aspect ratio in the library grid, Big Box Stage, and CoverFlow views instead of being force-cropped into a single ratio, so games with non-standard artwork (for example SNES titles) display uncropped. Title-only covers keep the standard portrait box.

### Verification

- Ran `./run_all_tests.sh`: 39 test files, 0 failures.

## [0.8.1] - 2026-08-09

### Fixed

- Launching a game with no launch command and no matching platform profile now fails with a clear error before anything runs, instead of silently spawning a process that exits on the spot and reporting a normal session end. Games whose file is not executable get the same message.
- The web UI now shows the real outcome of a failed session. An immediate exit with a non-zero code reports "Session failed" with the exit code and a hint to check the launch command and emulator install, instead of the generic "Play time and history were saved" toast.
- Emulator installs no longer re-add the Flathub remote when it already exists, which previously made `flatpak remote-add --user` exit non-zero and abort the install. When a remote add or install does fail, the error now includes flatpak's own message instead of a bare non-zero status.

### Verification

- Added regression coverage for the emulator install path and ran the full suite.
- Ran `./run_all_tests.sh`: 36 test files, 0 failures.

## [0.8.0] - 2026-08-07

### Added

- Handheld performance profiles: per launch-profile TDP limits applied via `ryzenadj` at launch, with an optional restore limit when the session ends, gated by an `Apply handheld performance limits` setting (auto / always / off). `auto` applies only on Steam Deck / Bazzite game mode and battery-powered handhelds; a missing `ryzenadj` or permission error logs a warning and never blocks a launch.

## [0.7.0] - 2026-08-02

### Fixed

- Backup restore now merges archived settings back into `library.json` instead of a sidecar file the app never reads, so settings survive a restore.
- Restoring an older backup over a newer library is refused unless explicitly forced, and restore re-validates symlink parents after `mkdir` to close a zip-slip window.
- Save backups resolve relative `save_paths` against the game instead of the process working directory, and reject symlinked backup directories.
- Cloud sync propagates local deletions and resolves per-game conflicts by `last_played` instead of a stale global timestamp, so newer progress, ratings, and favorites win.
- Big Box exit no longer runs the app-exit `shutdown_commands`; only entering Big Box runs its configured commands.
- The media audit endpoint tolerates null media fields instead of returning a 500.
- Plugin updates are atomic with rollback on failure, and reinstalling a removed plugin no longer comes back disabled.
- The plugin `library` hook is TTL-cached so `/api/library` no longer blocks up to 5 seconds per plugin per request.
- Storefront catalog launch commands substitute their real identifiers (`{lutris_id}`, Steam, and Heroic).
- EmuMovies media searches URL-encode their query parameters.
- Bezel downloads extract into staging and swap atomically, so a corrupt archive no longer destroys the working bezel set.
- Emulator scan folders with `auto_update` enabled are re-scanned by the auto-import worker.
- `read_limited` rejects negative or huge `Content-Length` headers up front.
- Replaced backend jobs clean up their futures so the job manager does not grow unbounded.
- The state-store backup is written from the temp file before `os.replace`, so a crash cannot pair a fresh primary with a stale backup.
- Pre-release and build-suffixed release tags parse cleanly and are never treated as available updates.
- `.env` files strip inline comments while preserving `#` inside unquoted values.
- `openbox://` deeplinks reject foreign hosts and fail clearly when no server port is known instead of silently hitting a dead port.
- Folder-based session tracking matches path boundaries so `MyGame2` no longer matches `MyGame`.
- The native UI launches games detached from the launcher's process session.
- `rom_quality_score` no longer crashes on a missing or unreadable ROM.
- Duplicate-media cleanup prefers keeping the copy inside the allowed media roots.
- The metadata database temp zip is cleaned up when the download fails.
- User edits to stock themes are preserved instead of being reverted on every Themes dialog open.
- Gamescope guest detection also recognizes `STEAM_GAMESCOPE_RESTRICTED` sessions.
- IGDB token failures and Gameyfin provider fallbacks now surface readable errors.
- Flatpak packages include the diagnostic logging module.

### Changed

- The test runner now continues past failures and reports a per-file pass/fail summary instead of stopping at the first error.
- Tests no longer leak environment variables (`GITHUB_TOKEN`, `RA_*`, `OPENBOX_DATA_DIR`) into the shell or a real home directory.
- Documented `OPENBOX_DATA_DIR` and the RetroAchievements and EmuMovies environment variables in the README and `.env.example`.
- Refreshed user-facing documentation, package metadata, and installation guidance.

### Verification

- Added regression tests for every fix in this release.
- Ran `./run_all_tests.sh`: 32 test files, 0 failures.

## [0.6.0] - 2026-07-30

### Added

- LaunchBox-style advanced search in the Web UI, including field terms, quoted values, status filters, and negative terms.
- Ordered manual playlists with parent grouping, notes, membership editing, and keyboard-friendly reorder controls, alongside existing filter playlists.
- Game context actions, Ctrl/Shift multi-selection, configurable status badges, richer platform/category/playlist detail panes, related-game reasons, artwork galleries, and per-game launch profile overrides.
- Backup archive listing, manifest summaries, restore actions, expanded artwork groups, and metadata fields for controller support, disc count, portable games, and broken entries.

### Changed

- State persistence now uses schema migrations, stable game identities with legacy aliases, last-known-good recovery, process-safe transactions, atomic writes, and corruption preservation.
- Long-running backend jobs now expose bounded state, retries, cancellation, durations, and replacement protection. Request bodies, downloads, archives, media responses, save restores, backup restores, and plugin execution use bounded and validated paths.
- Packaging uses the runtime module manifest and stricter import and artifact checks. Flatpak support documentation and release validation were refreshed.

### Verification

- Added focused API and launch-profile regression tests.
- Ran `./run_all_tests.sh`, Python compilation, JavaScript syntax checks, diff validation, and a Chromium smoke test covering the new search, selection, context, playlist, backup, settings, media, and detail workflows.

## [0.5.0] - 2026-07-30

### Added

- Steam Game Mode guest support for Steam Deck, Bazzite, and similar gamescope sessions. Big Box opens fullscreen while Steam retains Input, Quick Access Menu, and TDP controls.
- Settings can remove all Steam-imported library entries at once. This keeps game files and media on disk.
- Local rotating diagnostic logs with a Settings copy button. Request and auto-import failures include timestamps, uncaught crashes include stack traces, and tokens and passwords are redacted.

### Fixed

- Session playtime and Gameyfin installs now use stable library identities after deletes or reorders. Gameyfin downloads stage safely and stream to disk.
- Storefront and update failures now return readable errors instead of dropped connections or uncaught errors.
- AppImage desktop launches now work through Gear Lever and desktop menus, and the AppImage instructions show the correct `--native` command for the Tk interface.
- Artwork downloads now use the active LaunchBox CDN instead of the retired image URL that returns a redirect loop.

## [0.4.10] - 2026-07-30

### Fixed

- AppImage desktop launches via Gear Lever and similar integrators: stop leaking bundled `LD_LIBRARY_PATH` into host `xdg-open`/browsers, open the UI with a clean-env `xdg-open`, use a unique `io.openbox.GameLauncher` desktop/icon id, and let `openbox://` start fall through to a normal server boot when no instance is running

### In case you missed it

If you jumped from an older build and skipped the last two releases:

- **0.4.8 — Steam Game Mode guest:** `--game-mode` opens Big Box fullscreen under gamescope on Steam Deck, Bazzite, and similar handheld images. Guest sessions are detected automatically, Big Box opens without a manual deeplink, and Steam keeps Input, QAM, and TDP while OpenBox tags its UI and non-Steam launches for Steam's overlay path.
- **0.4.9 — library reliability:** session playtime and Gameyfin installs update the correct library entry after deletes or reorders, Gameyfin downloads stage then replace and stream to disk, Lutris CLI failures return JSON errors, and empty release checksum files fail cleanly.

## [0.4.9] - 2026-07-30

### Fixed

- Session completion now credits playtime and history by stable game identity, so deleting another library entry while a game is running no longer updates the wrong title
- Gameyfin installs resolve library updates by Gameyfin ID instead of a stale array index, keep existing installs until a download succeeds, and stream downloads to disk instead of buffering whole files in memory
- Gameyfin provider lists ignore malformed non-object entries; empty passwords on connection tests no longer overwrite a stored credential for the probe
- Lutris import and storefront catalog routes return JSON errors when the Lutris CLI fails or times out, instead of dropping the HTTP connection
- Empty release checksum files raise a clear update error instead of an IndexError

## [0.4.8] - 2026-07-30

### Added

- Steam Game Mode guest support: `--game-mode` opens Big Box fullscreen under gamescope on Steam Deck, Bazzite, and similar handheld images, detects guest sessions, and best-effort sets `STEAM_GAME` window props on the OpenBox UI and non-Steam launches while leaving Steam Input, QAM, and TDP controls with Steam
- `parity_gamescope.py` module with portable gamescope detection, kiosk browser launching, and window tagging helpers
- Deck/Bazzite nested gamescope emulation harness (`scripts/emulate_deck_gamemode.sh`, `test_gamescope_deck_emu.py`) for verifying guest behavior on desktop hosts

### Changed

- Big Box mode now opens automatically when running under a gamescope session, no manual deeplink needed

## [0.4.7] - 2026-07-28

### Fixed

- AppImage desktop integration now starts the bundled application through `AppRun`
- GitHub update checks, plugin catalog downloads, AppImage zsync metadata, and repository links now use the canonical `vindeckyy/OpenBoxGL` location after the repository rename

## [0.4.6] - 2026-07-26

### Fixed

- Authenticated POST API requests now reject non-object JSON and request-shape type errors with JSON `400` responses instead of dropping the connection

### Changed

- Public identity, support, trademark, and notice documentation consistently distinguishes OpenBox Game Launcher from the Openbox window manager
- The repository default branch, CI triggers, issue links, and contributor documentation now use `master`

### Tests

- Added real-HTTP API boundary regressions for authorization, validation, exception mapping, partial settings updates, secret sanitization, and lifecycle errors

## [0.4.5] - 2026-07-24

### Added

- Filter presets, explorer facets, Big Box quick-switch presets, and import exclusions
- `openbox://` deep links, keyboard launcher support, granular library backups, and restore rotation
- Process tracking modes, optional IGDB metadata search, and YAML emulator definition packs

### Fixed

- Session restart handling, launcher menu formatting, ROM paths containing spaces, malformed tracking values, and unsafe backup archive paths
- Responsive and keyboard-accessible library controls, lazy media loading, and reduced-motion behavior

## [0.4.4] - 2026-07-24

### Fixed

- Settings persistence on partial saves, storefront-only POSTs, JSON error responses on catalog routes, Gameyfin install recovery, premium route auth, and session polling guards

## [0.4.3] - 2026-07-24

### Fixed

- Settings save merges omitted keys from existing state. Partial storefront POSTs no longer wipe watch folders or storefront auto-import flags.
- Storefront save posts only storefront fields instead of spreading empty Settings form values
- GET `/api/storefront/catalog` and `/api/gameyfin/providers` return JSON errors instead of dropping the connection
- Gameyfin install worker reports error state on invalid `library_id`; UI times out after ~60s instead of polling forever
- Premium GET routes require authorization; `/api/update` catches malformed release JSON
- Session poll no longer overlaps `refresh()`; `openReader` guards missing documents

## [0.4.2] - 2026-07-24

### Fixed

- Gameyfin installs run in a background worker; the UI polls `/api/gameyfin/install/status` instead of blocking the server
- Storefront Gameyfin settings use dedicated `storefront*` form fields; saving Settings no longer touches Gameyfin credentials

## [0.4.1] - 2026-07-24

### Fixed

- Update check no longer fails when a release omits a separate `.sha256` file; GitHub asset digests are used instead
- Settings update check returns readable errors instead of a browser network failure
- Top bar and library header scale cleanly at any browser zoom level

## [0.4.0] - 2026-07-24

### Added

- Gameyfin storefront integration: browse owned library, import, install/uninstall on demand in desktop and Big Box
- Library and Big Box filters for installed-only vs all owned games
- Ludusavi and Hoard save-tool hooks from the game detail pane (when installed on PATH)

## [0.3.0] - 2026-07-24

### Added

- LaunchBox Premium-equivalent features without a subscription: custom fields, ESRB metadata and filters, list view, platform categories, and bulk edit wizard
- Drag-and-drop import zone with multi-emulator install chooser and ROM version ranking
- Steam trailer and GOG media auto-download, RetroAchievements 7z scanning, and richer achievement stats
- Big Box hybrid scoped search, attract mode, startup video, bundled media packs, and controller prompt packs
- Localization for English, Spanish, German, French, and Portuguese
- Xbox 360, loose arcade, and Vita3K title resolution import helpers
- `parity_premium.py` module and premium API routes

### Changed

- Expanded PARITY.md to mark premium workflows as done and free
- AppImage, Makefile, Flatpak manifest, and packaging tests include `parity_premium.py`

## [0.2.0] - 2026-07-24

### Added

- Storefront Manager with catalog browse, uninstalled import, and startup auto-import
- Game Discovery Center with curated local discovery lists
- Big Box Stage, Hybrid, and CoverFlow layouts with gamepad mapping, pause overlay, and screensaver
- Parity modules for import, media hygiene, saves, integrations, and storefront workflows
- ScummVM, RPCS3, and Vita3K dedicated import endpoints
- RetroAchievements Big Box filters, pause access, and emulator launch injection
- EmuMovies and Bezel Project integration hooks
- OBS recording auto-attach on session close
- MAME community high score export and import
- Platform documents pane and sidebar section management
- Searchable settings, welcome wizard, and library health audit
- Expanded API and parity integration test coverage

### Changed

- Expanded LaunchBox parity matrix with Linux equivalents for premium workflows
- AppImage and Makefile packaging updated for new modules

## [0.1.0] - 2026-07-23

### Added

- Initial public release
- Web UI and native Tk UI
- Steam, Heroic, and Lutris import
- LaunchBox Games Database sync and media scraping
- Emulator profiles with Flathub auto-install
- RetroAchievements integration
- Save discovery and versioned backups
- Session tracking and plugin hooks
- AppImage, Flatpak manifest, and Makefile install targets

[Unreleased]: https://github.com/vindeckyy/OpenBoxGL/compare/v3.2.1...HEAD
[3.2.1]: https://github.com/vindeckyy/OpenBoxGL/compare/v3.2.0...v3.2.1
[3.2.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v3.1.0...v3.2.0
[3.1.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v3.0.0...v3.1.0
[3.0.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v2.1.0...v3.0.0
[2.1.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v2.0.0...v2.1.0
[2.0.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.19.1...v2.0.0
[1.19.1]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.19.0...v1.19.1
[1.19.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.18.0...v1.19.0
[1.18.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.17.0...v1.18.0
[1.17.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.16.1...v1.17.0
[1.16.1]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.16.0...v1.16.1
[1.16.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.15.0...v1.16.0
[1.15.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.14.0...v1.15.0
[1.14.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.13.1...v1.14.0
[1.13.1]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.13.0...v1.13.1
[1.13.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.12.1...v1.13.0
[1.12.1]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.12.0...v1.12.1
[1.12.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.11.0...v1.12.0
[1.11.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.10.0...v1.11.0
[1.10.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.9.0...v1.10.0
[1.9.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.8.0...v1.9.0
[1.8.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.7.2...v1.8.0
[1.7.2]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.7.1...v1.7.2
[1.7.1]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.7.0...v1.7.1
[1.7.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.6.0...v1.7.0
[1.6.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.5.1...v1.6.0
[1.5.1]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.5.0...v1.5.1
[1.5.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.4.0...v1.5.0
[1.4.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.0.1...v1.1.0
[1.0.1]: https://github.com/vindeckyy/OpenBoxGL/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v1.0.0
[0.9.0]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.9.0
[0.8.2]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.8.2
[0.8.1]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.8.1
[0.8.0]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.8.0
[0.7.0]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.7.0
[0.6.0]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.6.0
[0.5.0]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.5.0
[0.4.10]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.4.10
[0.4.9]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.4.9
[0.4.8]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.4.8
[0.4.7]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.4.7
[0.4.6]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.4.6
[0.4.5]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.4.5
[0.4.4]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.4.4
[0.4.3]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.4.3
[0.4.2]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.4.2
[0.4.1]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.4.1
[0.4.0]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.4.0
[0.3.0]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.3.0
[0.2.0]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.2.0
[0.1.0]: https://github.com/vindeckyy/OpenBoxGL/releases/tag/v0.1.0
