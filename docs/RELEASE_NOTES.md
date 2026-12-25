# OpenBox 3.2.0: Pick Up & Play

> **Pick up the right game, right where you meant to.** Pin your current games above the library and leave a reminder when you quit. Keep a favorite checkpoint on supported emulators, or launch normally. The session recap shows which saves OpenBox backed up and which still need attention.

OpenBox 3.2.0 finishes the native Rust session lifecycle in `openbox-server` so play sessions, Quick Resume checkpoints, on-close save backups, and post-session recaps all line up with what actually happened on disk. It also adds a Continue shelf with pinned games and bookmarks across desktop and Big Box, and makes large LaunchBox/ES-DE imports and whole-library metadata matching practical without oversized HTTP requests.

> [!TIP]
> **Drop-in upgrade for OpenBox 3.1, 3.0, and 2.x users:** Install 3.2.0 over your existing copy and open it. Your `library.json` (schema 7), box art, saves, Save Vault snapshots, settings, themes, and playlists load untouched with **zero migration and zero re-scraping**.

Full changelog: [CHANGELOG.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/CHANGELOG.md) | Code diff: [v3.1.0...v3.2.0](https://github.com/vindeckyy/OpenBoxGL/compare/v3.1.0...v3.2.0) | Upgrade guide: [upgrade-3.2.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/upgrade-3.2.md) | Coming from 1.x? Read [upgrade-3.0.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/upgrade-3.0.md)

## At a Glance: What Changed in 3.2.0

- **Continue shelf, pins, and bookmarks (desktop & Big Box):** Keep up to **3** pinned games alongside recent titles (up to **6** shelf entries total) above the library grid and in Big Box (Stage, Hybrid, and CoverFlow), with note-only reminders and Moment checkpoints, stable-ID launch targeting, keyboard and remapped controller navigation, and hidden-game filtering. Works equally well for native PC games with no emulator required.
- **Real session boundary and privacy parity:** `openbox-server` now tracks the actual game process past early-exiting wrappers and URI openers (`xdg-open`, `open`, `cmd /c start`, `steam://`, `heroic://`), rejects PID reuse and pre-existing processes with start tokens, refuses to trigger backups or checkpoints on unobserved discovery timeouts, and enforces `track_session_history` / `session_recap_enabled` identically across cached recaps, SSE, and polling.
- **Verified Quick Resume loop in native Rust:** Normal launches arm safe capture, clean session exits promote SHA-256-verified rolling checkpoints with bounded generation retention, and Resume loads the exact requested checkpoint (`expected_capture_id`) or refuses cleanly (`409` / `400`) without silent fallback. RetroArch definitions use isolated `--appendconfig` configs (refusing unsafe legacy `-s` templates), and MAME boots cleanly on normal Play while loading explicit slots on Resume.
- **On-close Save Vault, ZIP backups, and trustworthy restore:** Native Rust session finalization now runs configured on-close Save Vault snapshots (`save_vault_on_close`) and ZIP save backups (`backup_on_close`), reports explicit per-method outcomes (`off`, `skipped`, `running`, `saved`, `no_saves`, `partial`, `failed`, `cancelled`, `unknown`) in the session recap, serializes conflicting save operations per game (`409 SAVE_OPERATION_IN_PROGRESS`), and reports partial multi-file restores honestly instead of claiming success.
- **Findable large-library imports & whole-library matching:** Added direct **Import from LaunchBox** and **Import from ES-DE** entries in **Add games** and `Ctrl/Cmd+K` (`>`), 50-row paginated review, compact token-verified Apply for plans larger than `64 KiB`, and **Match entire library** (`scope: "library"`) with bounded batched commits.
- **Python source fallback retained through 3.2 (ADR 0118):** Shipped release packages remain Rust-only with zero bundled Python, while the source checkout retains `OPENBOX_BACKEND=python` and `scripts/diff_oracle.py` until one full stable cycle passes cross-host lifecycle verification on Linux, macOS, and Windows.

## Continue Shelf, Pins, and Bookmarks

- **Up to 3 pinned titles on a 6-title Continue shelf (`POST /api/v2/library/pins`):** Pin up to 3 current games (alongside recent games up to 6 entries total; a 4th pin returns `409 PINS_FULL` unless replacing an existing pin) and optionally attach a Moment bookmark (`moment_id`), stored in `ui_state.continue_shelf` inside schema 7 (`expected_revision` optimistic concurrency prevents stale multi-tab overwrites; hidden games cannot be pinned and are omitted on read).
- **Works for PC-only and emulated libraries alike:** Any title can be pinned, carry a quit reminder (note-only Moment), show live backup outcomes in its post-session recap, and relaunch by stable game ID even when multiple titles share the same name or the library is filtered or reordered.
- **Desktop and Big Box parity:** Shared pure shelf selector drives both the desktop Continue strip and Big Box (Stage, Hybrid, and CoverFlow) using the existing gamepad loop and remappable controls, with focus restoration after launch and zero per-row probe storms on scroll.
- **Protected bookmarks:** Pinned Moments are exempt from rolling eviction and keep an independent checkpoint copy so rotating or clearing rolling Quick Resume never breaks a pinned bookmark. Deleting a pinned Moment downgrades the pin to a normal game pin without deleting live saves or screenshots.

## Real Session Tracking and Privacy Parity

- **Follows the game, not just the opener:** `crates/openbox-emulators/src/launch_engine.rs` honors configured `original_process`, `process`, `folder`, and `process_name` tracking modes. When a known URI opener or wrapper exits early, OpenBox watches for newly started processes under the game's actual install directory (excluding the opener's own directory) and waits for the child game to exit before finalizing playtime and save protection.
- **No false closes or phantom playtime:** Start-token matching rejects PID reuse and pre-existing processes, `process_name` mode never terminates unrelated processes by name, and bounded discovery timeouts are classified separately from clean closes so unobserved/ambiguous sessions do not record phantom playtime, trigger auto-backups, promote checkpoints, or close storefront clients.
- **Exactly-once finalization:** Atomic stable-ID launch reservations hold through preparation, supervisor threads synchronize with start persistence before publishing completion, and a single finalizer owns each `launch_id` across normal exits, immediate exits, signals, reattached watchers, and server shutdown.
- **Recap privacy parity:** Disabling `track_session_history` or `session_recap_enabled` invalidates cached recaps, suppresses SSE and polling recovery (`404`), deduplicates concurrent delivery by `launch_id`, and never serves an earlier game's recap after a newer stop—while still running explicit on-close save backups when configured.

## Quick Resume Compatibility and Honest Verification Scope

OpenBox Quick Resume coordinates emulator-managed savestates for supported profiles. It is **not** universal OS-level process suspension for arbitrary PC games, does **not** sync saves across devices, and does **not** guarantee recovery after every crash or power loss.

| Target / Emulator | 3.2.0 Quick Resume Support | Verification Evidence on This Release |
|---|---|---|
| **RetroArch** (23 bundled `retroarch-*.yaml` definitions) | Supported via isolated `--appendconfig {state_config}` (normal Play captures on exit; Resume stages and auto-loads exact checkpoint; unsafe legacy `-s {state_path}` overrides refused before launch with `400`) | **Linux x86_64:** Verified with controlled RetroArch end-to-end lifecycle tests (`resume_lifecycle.rs`, `test_parity_resume.py`, `test_resume_http.py`) plus real Flatpak `org.libretro.RetroArch 1.22.2` CLI/flag probe. **Unverified** with live `*_libretro.so` cores on this build host (0 cores installed) and **unverified** hands-on on Windows and macOS. |
| **MAME** (`mame-arcade.yaml`) | Supported via clean normal Play (`-autosave -state_directory {state_dir}`) vs explicit Resume load (`-state {state_name}`), nested `**/*.sta` collection with bounded depth/size, and thumbnail/symlink rejection | **Linux x86_64:** Verified with controlled MAME end-to-end lifecycle tests (`resume_lifecycle.rs`, `test_parity_resume.py`) plus real Flatpak `org.mamedev.MAME 0.289` `-showconfig` probe. **Unverified** hands-on with live ROM sets and **unverified** hands-on on Windows and macOS. |
| **Other bundled emulators** (Dolphin, PCSX2, PPSSPP, DuckStation, RPCS3, Cemu, ScummVM, Flycast, Azahar, etc.) | Not certified for automatic Quick Resume capture/load (`unsupported` / manual emulator saves only); normal launch, bookmarks/notes, session tracking, and Save Vault / ZIP save protection work normally | Explicit refusal and capability reporting verified in unit/HTTP tests; no silent fallback to normal boot when Resume is requested. |
| **Native PC & storefront games** (Steam, Heroic, Lutris, GOG, EA, Ubisoft, local executables) | Not applicable (no OS process freeze); use Continue shelf pins, quit reminders, and Save Vault / ZIP backups | End-to-end session boundary, wrapper tracking, recap, and Save Vault tests verified on Linux x86_64. |

Additional Quick Resume safety guarantees:
- **RetroAchievements Hardcore mode** blocks both automatic capture and Resume (`409`), and session recaps report `resume_state_available: false`.
- **Unclean exits, forced kills, corrupt hashes, stale cores/adapters, or mismatched `expected_capture_id`** never promote partial states, never report `resume_state_available: true`, and never silently fall back to a clean launch or a different checkpoint.
- **Explicit clean Play** remains the default launch path and never loads a rolling checkpoint unless you choose Resume.

## Save Protection and Restore Limitations

- **On-close protection wired natively in `openbox-server`:** When a tracked session closes cleanly, OpenBox runs Save Vault on-close snapshots (`save_vault_on_close`) and/or ZIP save backups (`backup_on_close`) through the unified post-session hook and reports structured outcomes (`off`, `skipped`, `running`, `saved`, `no_saves`, `partial`, `failed`, `cancelled`, `unknown`) in the session recap.
- **Explicit restore limitations (read before relying on restores):**
  - **Pre-restore safety copy required:** Save Vault restores always take a `trigger: "pre-restore"` safety snapshot (exempt from auto-pruning) before touching live files; if the safety snapshot fails, the restore aborts (`VAULT_SAFETY_SNAPSHOT_FAILED`) with live saves untouched.
  - **Multi-file restores are not filesystem-atomic:** OpenBox pre-checks every snapshot member's SHA-256 hash before writing earlier files, so corrupt payloads fail before modifying live saves. If an OS I/O error still occurs mid-write on a multi-file save set, earlier written files are not automatically rolled back; instead, the pre-restore safety snapshot is retained and OpenBox surfaces a **partial failure** (`counts.error > 0`, failed path sample, and `safety_snapshot_id`) rather than a success toast. Restores producing results larger than `64 KiB` preserve summary counts, failure samples, `safety_snapshot_id`, and `truncated: true`.
  - **Vault bounds and exclusions:** Individual Save Vault snapshots stay bounded to `512 MiB` and `5,000` files, shared emulator save roots are excluded from automatic discovery unless explicitly listed in a game's `save_paths`, and overlapping launch/backup/restore actions on the same game are refused with `409 SAVE_OPERATION_IN_PROGRESS`.
  - **Double-backup storage note:** Enabling both `save_vault_on_close` and ZIP `backup_on_close` under **Settings > Sessions** writes both formats and consumes disk space twice.

## Direct Large-Library Imports and Whole-Library Matching

- **Direct paths to LaunchBox and ES-DE:** Open **Add games → Import from LaunchBox** or **Add games → Import from ES-DE**, or press `Ctrl/Cmd+K` and type `>` with localized terms for migration, LaunchBox, XML, ES-DE, or gamelist. The existing **Tools → Artwork & details** path remains unchanged.
- **Full paginated review & compact Apply:** Import review pages operations in groups of **50** with action filters (filtering the view does not silently narrow Apply) and separates malformed rows, exclusions, and skipped duplicates. Apply now sends the file path, reviewed options, preview token, and source digest instead of re-posting the whole preview, so plans larger than `64 KiB` apply cleanly while any file, library, option, or exclusion change is rejected with `409` instead of falling through.
- **Match entire library (`scope: "library"`):** `POST /api/v2/metadata/matches/preview` accepts explicit `scope: "library"` (mutually exclusive with `game_ids` and `import_batch_id`), resolving target IDs server-side in a tiny request even on 50,000-game libraries. Exact matches commit in bounded batches after rechecking identity, platform, and bindings (preserving completed batches if cancelled), and bulk review acceptance advances cleanly past 200 items.

## Corrections to 3.1.0

Per ADR 0064, confirmed defects in 3.1.0 that are fixed in 3.2.0 are documented explicitly under **Corrections to 3.1.0** in [CHANGELOG.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/CHANGELOG.md), including:
- Native Rust Quick Resume capture loop not wired into normal launches and RetroArch YAML `-s` template pointing battery SRAM instead of isolated `--appendconfig`.
- Native Rust launch supervisor waiting only on direct children, ending sessions prematurely when URI openers or wrappers exited early.
- Native Rust session close not invoking configured on-close Save Vault snapshots or ZIP backups.
- Partial Save Vault restores (`counts.error > 0`) previously showing a success toast in the UI.
- Native Rust recap producer bypassing `track_session_history` / `session_recap_enabled` privacy toggles.
- Python no-plan LaunchBox/ES-DE apply passing a freshly computed token to itself instead of validating the client-submitted preview token.

## Python Source Fallback Retained Through 3.2 (ADR 0118)

[ADR 0118](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/adr/0118-retain-python-fallback-through-3.2.md) supersedes ADR 0115 §6's 3.2.0 Python retirement timeline:
- **Shipped release packages remain Rust-only** (`openbox-server`, zero bundled Python runtime, no new runtime dependencies).
- **Source checkouts retain `OPENBOX_BACKEND=python` and `scripts/diff_oracle.py` through 3.2** so regressions can be cross-checked side-by-side until one full stable release cycle completes with the lifecycle suite passing on Linux, macOS, and Windows.
- Python v2 plugin execution (`app/plugin_runner_v2.py`) and CI/installer verification scripts are outside any future fallback-server retirement scope.

## Upgrade in Under a Minute

Every release package ships the native Rust `openbox-server` binary directly with zero bundled Python runtime. AppImage, Windows, and macOS downloads include SHA-256 checksums and Ed25519 signatures verified by the installers and in-app updater.

| Platform | Download | What's Inside |
|---|---|---|
| **Linux x86_64** | [`OpenBox-x86_64.AppImage`](https://github.com/vindeckyy/OpenBoxGL/releases/download/v3.2.0/OpenBox-x86_64.AppImage) | Native Rust `openbox-server`, WebKitGTK host, zero bundled Python, `GLIBC_2.35` floor, zsync delta updates, `.sha256` / `.sig` / CycloneDX SBOM |
| **Linux aarch64** | [`OpenBox-aarch64.AppImage`](https://github.com/vindeckyy/OpenBoxGL/releases/download/v3.2.0/OpenBox-aarch64.AppImage) | Native Rust `openbox-server`, WebKitGTK host, zero bundled Python, `GLIBC_2.35` floor, zsync delta updates, `.sha256` / `.sig` / CycloneDX SBOM |
| **Linux Flatpak** | [`OpenBox-x86_64.flatpak`](https://github.com/vindeckyy/OpenBoxGL/releases/download/v3.2.0/OpenBox-x86_64.flatpak) | Native Rust `openbox-server` + WebKitGTK host bundled directly; GNOME 51 runtime |
| **Windows x86_64** | [`OpenBox-x86_64-windows.zip`](https://github.com/vindeckyy/OpenBoxGL/releases/download/v3.2.0/OpenBox-x86_64-windows.zip) | Standalone `openbox-server.exe` + WebView2 `native_host.exe` (no Python needed to launch), `.sha256` / `.sig` |
| **Windows ARM64** | [`OpenBox-arm64-windows.zip`](https://github.com/vindeckyy/OpenBoxGL/releases/download/v3.2.0/OpenBox-arm64-windows.zip) | Standalone ARM64 `openbox-server.exe` + ARM64 WebView2 `native_host.exe` (no Python needed to launch), `.sha256` / `.sig` / CycloneDX SBOM |
| **macOS (Universal)** | [`OpenBox-macos.zip`](https://github.com/vindeckyy/OpenBoxGL/releases/download/v3.2.0/OpenBox-macos.zip) | Universal `arm64` + `x86_64` `OpenBox.app` (WKWebView) + `openbox-server`; ad-hoc signed, `.sha256` / `.sig` / CycloneDX SBOM |

### Linux

Use the signed AppImage installer (auto-detects `x86_64` or `aarch64`, verifies the key pin, SHA-256 checksum, and Ed25519 signature, and installs to `~/.local/bin`):

```bash
VERSION=3.2.0
curl --proto '=https' --tlsv1.2 --fail --location \
  --output install.sh \
  "https://github.com/vindeckyy/OpenBoxGL/releases/download/v${VERSION}/install.sh"
less install.sh
OPENBOX_RELEASE_TAG="v${VERSION}" bash install.sh
```

Or download `OpenBox-x86_64.AppImage` / `OpenBox-aarch64.AppImage` directly (`chmod +x` and run), or install the Flatpak bundle with `flatpak install --user OpenBox-x86_64.flatpak`.

### macOS

Install or upgrade the universal `OpenBox.app` bundle with the signed installer (pass `--replace` on the last line when replacing an existing `OpenBox.app`):

```bash
VERSION=3.2.0
curl --proto '=https' --tlsv1.2 --fail --location \
  --output install-macos.sh \
  "https://github.com/vindeckyy/OpenBoxGL/releases/download/v${VERSION}/install-macos.sh"
less install-macos.sh
OPENBOX_RELEASE_TAG="v${VERSION}" bash install-macos.sh
```

### Windows

Download and extract `OpenBox-x86_64-windows.zip` (or `OpenBox-arm64-windows.zip`):

- **Portable launch (no Python required):** Run `OpenBox\openbox.cmd` directly from the extracted folder.
- **Full verified install (Start Menu + `openbox://` links + PATH):** Run `powershell -ExecutionPolicy Bypass -File .\OpenBox\scripts\install.ps1 -Tag "v3.2.0"` from PowerShell (verifies the Ed25519 signature using Python 3.11+ via `app\updates.py` and installs to `%LOCALAPPDATA%\OpenBox`).
- **Source checkouts:** Standalone `OpenBox-x86_64-windows-native-host.exe` and `OpenBox-arm64-windows-native-host.exe` binaries (with `.sha256` and `.sig`) are also attached to the release for placing alongside a locally built `openbox-server.exe` as `native_host.exe`.

## Compatibility and Contract Notes

> [!NOTE]
> **Upgrading from OpenBox 3.1, 3.0, 2.1, or 2.0?** Nothing breaks. Schema 7 opens unchanged, `ui_state.continue_shelf` survives a 3.1 read/write round trip, and deleting `sqlite_readmodel.db` still loses nothing (the search projection rebuilds automatically from `library.json`). See [docs/upgrade-3.2.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/upgrade-3.2.md) for rollback guidance.

- **Coming from 1.19 (schema 6) or earlier:** Opening a library does not migrate it automatically. Schema 6 waits for `openbox --migrate-library` (writing `library.v6.backup.json` first). Schema 1 through 5 requires opening once on OpenBox 2.1 before upgrading to 3.x. See [docs/upgrade-3.0.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/upgrade-3.0.md).
- **Removed legacy surfaces (unchanged from 3.0.0):** `openbox --rollback-library` remains removed (exits 4 without touching files; use OpenBox 2.1.0 to restore `library.v6.backup.json`). Plugin API v1 remains removed; plugins must declare `"api_version": 2`.
- **Python 3.11+ only for source runs and Python plugins:** Prebuilt release packages run natively on `openbox-server` without Python. Running from Python source (`OPENBOX_BACKEND=python`) or executing `.py` v2 plugins requires Python 3.11 or newer. Building `openbox-server` from source requires Rust 1.92+ (Edition 2024; `rust-toolchain.toml` pins `1.99.1`).

<details>
<summary><strong>Technical contract matrix (3.1.0 vs 3.2.0)</strong></summary>

| Contract | 3.1.0 | 3.2.0 |
|---|---|---|
| Server backend | Native Rust (`openbox-server`) | Native Rust (`openbox-server`; source fallback retained per ADR 0118) |
| Formal scale | 50,000 games | 50,000 games |
| Public API | `/api/v2` (413 routes) | `/api/v2` (414 routes; adds `POST /api/v2/library/pins`) |
| Native host channel | `/api/host` (4 routes) | `/api/host` (4 routes) |
| `KNOWN_SETTINGS` | 161 | 161 |
| Library schema | 7 (no migration on open) | 7 (no migration on open) |
| Sessions mirror format | 1 (`sessions.json`) | 1 (`sessions.json`) |
| Backup format | Write 2, read 1 and 2 | Write 2, read 1 and 2 |
| Plugin API | 2 only | 2 only |
| Sync format | 3 | 3 |
| Canonical store | `library.json` | `library.json` |
| Reliability catalog | 182 scenarios | 194 scenarios |

</details>

## Known Limits

- Quick Resume is verified on Linux x86_64 against controlled RetroArch and MAME harnesses plus Flatpak `org.libretro.RetroArch 1.22.2` and `org.mamedev.MAME 0.289` CLI probes; hands-on gameplay sessions with live libretro cores and Quick Resume on Windows and macOS are not yet verified in this release.
- Quick Resume does not suspend arbitrary native PC processes, does not sync saves across devices, and cannot guarantee recovery after an unexpected crash or power loss.
- Multi-file Save Vault restores pre-check hashes before writing and keep a mandatory pre-restore safety snapshot, but cannot guarantee OS-level atomicity across multiple destination files if a mid-restore disk/permission error occurs.
- The macOS bundle is ad-hoc signed, so first launch and ad-hoc updates require Privacy & Security confirmation (`System Settings > Privacy & Security > Open Anyway`).
- Linux-only features (such as Steam Game Mode / Gamescope, Flatpak management, Wine/Proton, and Faugus) remain hidden on Windows and macOS by design via the server capability contract.
- OpenBox 1.19 cannot read a schema 7 library.
- Windows paths longer than 260 characters depend on the system long-path opt-in.
- Flathub submission is tracked separately.
