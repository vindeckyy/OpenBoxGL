# OpenBox 3.2.0: Pick Up & Play

**Pick up the right game, right where you meant to. OpenBox 3.2.0 puts your active rotation at the top of your library with a pinned Continue shelf and quit reminders, brings real session tracking, verified Quick Resume checkpoints, and on-close Save Vault protection natively to `openbox-server`, makes LaunchBox and ES-DE migrations a two-click workflow even at 50,000 games, and keeps your 3.1, 3.0, and 2.x library 100% drop-in compatible.**

Whether you launch modern PC games through Steam, Heroic, and Lutris, bounce between RetroArch and MAME classics, kick back in Big Box with a controller or handheld, or bring over a decades-old LaunchBox or ES-DE collection, 3.2.0 removes the friction between opening OpenBox and actually playing—and tells you the exact truth about what happened to your saves when you quit.

> [!TIP]
> **Zero-friction drop-in upgrade for OpenBox 3.1, 3.0, and 2.x users:** Install 3.2.0 over your existing copy and open it. Your `library.json` (schema 7), box art, saves, Save Vault snapshots, settings, themes, and playlists load untouched with **zero migration and zero re-scraping**.

Full changelog: [CHANGELOG.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/CHANGELOG.md) | Code diff: [v3.1.0...v3.2.0](https://github.com/vindeckyy/OpenBoxGL/compare/v3.1.0...v3.2.0) | Upgrade guide: [upgrade-3.2.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/upgrade-3.2.md) | Coming from 1.x? Read [upgrade-3.0.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/upgrade-3.0.md)

## At a Glance: What Changed in 3.2.0

- **Your active rotation at the top (Desktop & Big Box):** Pin up to **3** current games alongside recent plays (up to **6** titles total) on the new **Continue** shelf above the library grid and in **Big Box** (Stage, Hybrid, and CoverFlow). Attach a quick quit reminder or a Moment bookmark to any game—works just as smoothly for native PC games as for emulators.
- **Built for controllers, couches, and handhelds:** Navigate the Continue shelf across desktop and Big Box using keyboard or your remapped controller bindings, return cleanly to your previous focus after closing a game, and scroll without per-row probe storms.
- **Sessions that actually wait for your game:** `openbox-server` now tracks the real game process past early-exiting launchers and URI openers (`steam://`, `heroic://`, `xdg-open`, `open`, `cmd /c start`), rejects PID reuse with start tokens, refuses to fabricate playtime or backups on unobserved timeouts, and honors `track_session_history` / `session_recap_enabled` everywhere.
- **Truthful on-close save protection & safer restores:** Configured on-close **Save Vault** snapshots (`save_vault_on_close`) and **ZIP save backups** (`backup_on_close`) now run natively in `openbox-server` when your session closes cleanly, display explicit per-method outcomes in the post-session recap, serialize conflicting save operations per game, pre-check every snapshot hash before touching live saves, and report partial multi-file restores honestly instead of claiming success.
- **Verified Quick Resume for RetroArch & MAME:** Normal Play arms safe isolated capture (`--appendconfig` across all 23 bundled RetroArch definitions, `-autosave` on MAME), clean exits promote SHA-256-verified rolling checkpoints, and Resume loads the exact checkpoint you selected—or refuses cleanly with zero silent fallback.
- **Two-click LaunchBox & ES-DE migration + whole-library matching:** Open **Add games → Import from LaunchBox** or **Import from ES-DE** (or press `Ctrl/Cmd+K` and type `>`), review large collections 50 rows at a time, apply plans larger than `64 KiB` cleanly via compact token-verified Apply, and run **Match entire library** across up to **50,000 games** in resumable batches.
- **Up to 15x–24x faster 50,000-game edits and nearly half the peak RAM:** Decoupling the background SQLite FTS5 read-model rebuild lock brings 50,000-game favorite writes from `8,210.6 ms` down to **`556.9 ms` p95** (**14.7x faster**), bulk edits from `8,446.7 ms` down to **`345.6 ms` p95** (**24.4x faster**), and peak benchmark RSS from `1,460.5 MB` down to **`758.5 MB`**.
- **Python source fallback retained through 3.2 (ADR 0118):** Shipped release packages remain Rust-only with zero bundled Python, while source checkouts retain `OPENBOX_BACKEND=python` and `scripts/diff_oracle.py` until one full stable cycle completes cross-host lifecycle verification on Linux, macOS, and Windows.

## Pick Up Right Where You Left Off: Continue Shelf, Pins & Bookmarks

Stop scrolling through hundreds or thousands of covers just to find the three games you are actively playing this week:

- **Pin your active rotation (`POST /api/v2/library/pins`):** Keep up to **3** pinned titles alongside recent plays (up to **6** Continue shelf entries total; a 4th pin returns `409 PINS_FULL` unless replacing an existing pin). Everything stores cleanly in `ui_state.continue_shelf` inside schema 7 with optimistic concurrency (`expected_revision`) so multi-tab edits never clobber each other, and hidden games can never leak onto the shelf.
- **Leave yourself a breadcrumb—even for native PC games:** Attach a note-only quit reminder (e.g., *"Finished Act II—talk to the blacksmith before entering the crypt"*) or a Moment checkpoint to any pinned title. Launches always target stable game IDs so duplicate titles, active filters, or reordered views never launch the wrong copy.
- **Desktop and Big Box controller parity:** One shared shelf selector powers both the desktop Continue strip and Big Box (**Stage**, **Hybrid**, and **CoverFlow**), working seamlessly with your existing gamepad loop and remapped controller bindings while restoring focus after every session.
- **Protected Moment bookmarks:** Pinning a Moment exempts it from rolling Quick Resume eviction and keeps an independent checkpoint copy, so rotating or clearing rolling states never breaks a bookmarked spot. Deleting a pinned Moment cleanly downgrades the pin back to a normal game pin without touching live saves or screenshots.

## Sessions & Saves You Can Actually Trust

Playtime logs, post-session recaps, and automatic save backups are only useful when they match what actually happened on disk:

- **Follows the game, not just the launcher:** `crates/openbox-emulators/src/launch_engine.rs` honors configured `original_process`, `process`, `folder`, and `process_name` tracking modes. When a URI opener or wrapper exits early (`steam://`, `heroic://`, `xdg-open`, `open`, `cmd /c start`), OpenBox watches for newly launched processes under the game's actual install directory (excluding the opener's own directory) and waits for the real game to finish before recording playtime or running save backups.
- **No phantom playtime, no premature kills:** Start-token matching rejects PID reuse and pre-existing processes, `process_name` mode never terminates unrelated processes by name, and bounded discovery timeouts are separated from clean closes so unobserved sessions never record phantom playtime, trigger auto-backups, promote checkpoints, or close storefront clients.
- **Exactly-once finalization & strict recap privacy:** Atomic stable-ID launch reservations hold through preparation, supervisor threads synchronize with start persistence before publishing completion, and one finalizer owns each `launch_id` across normal exits, immediate exits, signals, reattached watchers, and server shutdown. Turning off `track_session_history` or `session_recap_enabled` invalidates cached recaps and suppresses SSE and polling recovery (`404`)—while still running explicit on-close save backups when configured.
- **On-close Save Vault & ZIP backups natively in `openbox-server`:** Clean tracked session exits now run configured **Save Vault** snapshots (`save_vault_on_close`) and **ZIP save backups** (`backup_on_close`) through one unified post-session hook and display truthful per-method outcomes (`off`, `skipped`, `running`, `saved`, `no_saves`, `partial`, `failed`, `cancelled`, `unknown`) right in your session recap.
- **Safer, more honest restores (read before relying on restores):**
  - **Mandatory pre-restore safety copy:** Save Vault restores always take a `trigger: "pre-restore"` safety snapshot (exempt from auto-pruning) before touching live files; if that safety copy fails, the restore aborts (`VAULT_SAFETY_SNAPSHOT_FAILED`) with live saves untouched.
  - **Multi-file restores are not filesystem-atomic:** OpenBox verifies every snapshot member's SHA-256 hash before writing earlier files so corrupt payloads abort cleanly before modifying anything. If an OS I/O error still occurs mid-write on a multi-file save set, earlier written files are not rolled back automatically; instead, OpenBox preserves the pre-restore safety snapshot and surfaces a clear **partial failure** (`counts.error > 0`, failed path sample, and `safety_snapshot_id`) rather than a success toast. Oversized restore reports (`> 64 KiB`) preserve summary counts, failure samples, `safety_snapshot_id`, and `truncated: true`.
  - **Vault bounds & concurrency guards:** Snapshots stay bounded to `512 MiB` and `5,000` files, shared emulator save roots are excluded from automatic discovery unless explicitly listed in a game's `save_paths`, and overlapping launch/backup/restore actions on the same game are blocked cleanly with `409 SAVE_OPERATION_IN_PROGRESS`.
  - **Double-backup storage note:** Enabling both `save_vault_on_close` and ZIP `backup_on_close` under **Settings → Sessions** writes both formats on close and uses twice the disk space.

## Verified Quick Resume for RetroArch & MAME

OpenBox Quick Resume coordinates emulator-managed savestates for supported profiles so you can jump back into a classic game without worrying about corrupted or mismatched states. It is **not** universal OS-level process suspension for arbitrary PC games, does **not** sync saves across devices, and does **not** guarantee recovery after every crash or power loss.

| Target / Emulator | 3.2.0 Quick Resume Support | Verification Evidence on This Release |
|---|---|---|
| **RetroArch** (23 bundled `retroarch-*.yaml` definitions) | Supported via isolated `--appendconfig {state_config}` (normal Play captures on exit; Resume stages and auto-loads exact checkpoint; unsafe legacy `-s {state_path}` overrides refused before launch with `400`) | **Linux x86_64:** Verified with controlled RetroArch end-to-end lifecycle tests (`resume_lifecycle.rs`, `test_parity_resume.py`, `test_resume_http.py`) plus real Flatpak `org.libretro.RetroArch 1.22.2` CLI/flag probe. **Unverified** with live `*_libretro.so` cores on this build host (0 cores installed) and **unverified** hands-on on Windows and macOS. |
| **MAME** (`mame-arcade.yaml`) | Supported via clean normal Play (`-autosave -state_directory {state_dir}`) vs explicit Resume load (`-state {state_name}`), nested `**/*.sta` collection with bounded depth/size, and thumbnail/symlink rejection | **Linux x86_64:** Verified with controlled MAME end-to-end lifecycle tests (`resume_lifecycle.rs`, `test_parity_resume.py`) plus real Flatpak `org.mamedev.MAME 0.289` `-showconfig` probe. **Unverified** hands-on with live ROM sets and **unverified** hands-on on Windows and macOS. |
| **Other bundled emulators** (Dolphin, PCSX2, PPSSPP, DuckStation, RPCS3, Cemu, ScummVM, Flycast, Azahar, etc.) | Not certified for automatic Quick Resume capture/load (`unsupported` / manual emulator saves only); normal launch, bookmarks/notes, session tracking, and Save Vault / ZIP save protection work normally | Explicit refusal and capability reporting verified in unit/HTTP tests; no silent fallback to normal boot when Resume is requested. |
| **Native PC & storefront games** (Steam, Heroic, Lutris, GOG, EA, Ubisoft, local executables) | Not applicable (no OS process freeze); use Continue shelf pins, quit reminders, and Save Vault / ZIP backups | End-to-end session boundary, wrapper tracking, recap, and Save Vault tests verified on Linux x86_64. |

Quick Resume safety guarantees enforced in code:
- **RetroAchievements Hardcore protection:** Hardcore mode blocks both automatic capture and Resume (`409`), and session recaps report `resume_state_available: false`.
- **Zero silent fallback:** Unclean exits, forced kills, corrupt hashes, stale cores/adapters, or mismatched `expected_capture_id` never promote partial states, never report `resume_state_available: true`, and never silently boot a clean launch or a different checkpoint.
- **Explicit clean Play stays default:** Normal Play never loads a rolling checkpoint unless you explicitly choose Resume.

## Effortless Large-Library Imports, Matching & 50,000-Game Speed

Moving an established collection from LaunchBox or ES-DE—or editing a massive library—is dramatically smoother in 3.2.0:

- **Two-click LaunchBox & ES-DE entry points:** Go straight to **Add games → Import from LaunchBox** or **Add games → Import from ES-DE**, or open the command palette (`Ctrl/Cmd+K`) and type `>` with localized terms for migration, LaunchBox, XML, ES-DE, or gamelist. The existing **Tools → Artwork & details** path stays right where you expect it.
- **Paginated review & compact token-verified Apply:** Review massive import plans **50 rows at a time** with action filters (filtering the preview table never silently narrows what Apply imports) and clear separation of malformed rows, exclusions, and skipped duplicates. Apply now transmits only the file path, reviewed options, preview token, and source digest—so plans larger than `64 KiB` apply cleanly while any file, library, option, or exclusion drift is refused with `409`.
- **Match entire library (`scope: "library"`):** `POST /api/v2/metadata/matches/preview` accepts explicit `scope: "library"` (mutually exclusive with `game_ids` and `import_batch_id`), resolving target IDs server-side in a tiny request even across 50,000 games. Exact matches commit in bounded batches after rechecking identity, platform, and bindings (keeping completed batches if cancelled), and bulk review acceptance advances cleanly past 200 items.
- **50,000-game writes up to 15x–24x faster (`openbox-server`):** Decoupling the SQLite FTS5 read-model rebuild worker from write locks—and extracting compact index rows before acquiring the DB mutex so background rebuilds never stall HTTP mutations or pin copy-on-write state clones—restores snappy writes and cuts memory at formal 50,000-game scale (verified via `scripts/perf_bench.py --sizes 10000,20000,50000 --runs 5 --memory`):
  - **50,000-game favorite write p95:** **`556.9 ms`** (down from `8,210.6 ms` — **14.7x faster**, budget `<= 1,500 ms`)
  - **50,000-game bulk write p95:** **`345.6 ms`** (down from `8,446.7 ms` — **24.4x faster**, budget `<= 1,500 ms`)
  - **50,000-game peak RSS:** **`758.5 MB`** (down from `1,460.5 MB` — nearly half the RAM, budget `<= 1,500 MB`)
  - **Everyday browsing latency:** `10k` write `112.2 ms` p95, `20k` write `231.4 ms` p95, `50k` paginated library `1.3 ms` p95, `50k` gzipped library transfer `5.3 ms` p95.

## Corrections to 3.1.0

Per [ADR 0064](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/adr/0064-changelog-truth-contract.md), confirmed defects in 3.1.0 that are fixed in 3.2.0 are documented explicitly under **Corrections to 3.1.0** in [CHANGELOG.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/CHANGELOG.md):

- Native Rust Quick Resume capture loop was not wired into normal launches, and bundled RetroArch YAML `-s {state_path}` templates pointed battery SRAM at the savestate file instead of using isolated `--appendconfig`.
- Native Rust launch supervisor waited only on direct children, ending sessions prematurely when URI openers or wrapper scripts exited early.
- Native Rust session close did not invoke configured on-close Save Vault snapshots or ZIP backups.
- Partial Save Vault restores (`counts.error > 0`) previously displayed a success toast in the UI.
- Native Rust session recap producer bypassed `track_session_history` / `session_recap_enabled` privacy toggles.
- Python no-plan LaunchBox/ES-DE apply passed a freshly computed token to itself instead of validating the client-submitted preview token.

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
