# OpenBox 3.2.1: Reliability, Parity & Security Hardening

**OpenBox 3.2.1 is a large bug-fix update with no new features—just ironing out the kinks. It sweeps through every post-3.2.0 security, containment, Rust/Python parity, importer, emulator, frontend, launcher, native-host, cross-platform, and packaging defect while staying 100% drop-in compatible with 3.2.0, 3.1, 3.0, and 2.x.**

This patch release focuses strictly on stability, safety, and correctness across what shipped in 3.2.0 and earlier—no new user-facing features are added, no library migration runs on open, and existing settings, themes, saves, Save Vault snapshots, backups, and plugins carry straight over untouched.

> [!TIP]
> **Zero-friction drop-in upgrade for OpenBox 3.2.0, 3.1, 3.0, and 2.x users:** Install 3.2.1 over your existing copy and open it. Your `library.json` (schema 7), box art, saves, Save Vault snapshots, settings, themes, and playlists load untouched with **zero migration and zero re-scraping**.

Full changelog: [CHANGELOG.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/CHANGELOG.md) | Code diff: [v3.2.0...v3.2.1](https://github.com/vindeckyy/OpenBoxGL/compare/v3.2.0...v3.2.1) | Previous notes: [3.2.0 Release Notes](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/archive/release-notes-3.2.0.md) | Upgrade guide: [upgrade-3.2.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/upgrade-3.2.md) | Coming from 1.x? Read [upgrade-3.0.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/upgrade-3.0.md)

## At a Glance: What Changed in 3.2.1

- **No new features—just ironing out the kinks:** A comprehensive bug-fix and hardening pass across `openbox-server`, the Python fallback, the frontend, launchers, native hosts, cross-platform runtime helpers, and release workflows, leaving existing workflows and data formats unchanged.
- **Deep security & containment hardening:** Closes symlink, path-traversal, and drive-root escapes; validates plugin IDs, manifests, launch allowlists, network grants, and sandbox mount points; pins webhook, provider, and Deal Radar redirects; scrubs server tokens, API keys, and linker variables from child launch environments; hardens 7z, XML, `hoard`, OBS, Gameyfin, and Save Vault boundaries; and verifies macOS bridge origin and installer verifier pins.
- **Tighter Rust / Python parity & cross-platform runtime correctness:** Aligns streaming `GET /api/v2/library` payloads, error envelopes, job events, artwork/Launch Audit results, Quick Resume clean-session promotion, sync credentials/DAG merges, Steam/RetroAchievements/EmuMovies/household handling, and adds Windows hardlink file identity, 8.3 Save Vault root canonicalization, drive-path YAML splitting, and corrected macOS `sysctl` zombie detection.
- **Smoother importers, emulators, metadata & frontend polish:** Adds rollback and retracted-file cleanup on emulator definition updates, fixes RetroArch flag/`--appendconfig` generation, adds `GET /api/v2/bigbox/music` solely to fix Big Box background-track 404s (`FE-20`), implements the missing-files view, fixes dialog/focus/Escape/backdrop/gamepad/toast/contrast/SSE bugs, and avoids clobbering settings on Deals opt-in and Setup finish.
- **Cleaner launchers, native hosts, licensing & packaging:** Routes `--bigbox` and leading `--web` consistently across launchers, fixes macOS empty-value `openbox://` URIs and Windows pipe shutdown races, honors `backup_auto_keep`, corrects the Cargo workspace license to `AGPL-3.0-only`, enforces LF endings on hash-pinned files, hardens release-workflow installer/SBOM artifacts, and updates npm dev dependencies for `npm audit`.
- **Same data formats & drop-in compatibility:** `library.json` (schema 7), `sessions.json` (format 1), backup format 2 (read 1 and 2), sync format 3, plugin API 2, `KNOWN_SETTINGS` (161), and the reliability catalog (194 scenarios) are unchanged. The sole route count change (`414` → `415`) is `GET /api/v2/bigbox/music`, added strictly to fix `FE-20` background-track 404s.

## Security & Containment Hardening

Path, symlink, plugin, launch-environment, redirect, archive, and native-bridge boundaries are tightened across both `openbox-server` and the Python fallback (`crates/openbox-plugins`, `crates/openbox-http`, `crates/openbox-emulators`, `crates/openbox-platform`, `crates/openbox-runtime`, `crates/openbox-sync`, `app/plugins.py`, `app/archives.py`, `pkg/parity/`, `native/native_host_mac.m`, `native/native_host_win.c`):

- **Symlink, non-strict path & export containment:**
  - Replaced divergent path resolvers with one hop-capped, component-walking `resolve_non_strict` shared by `openbox-platform` and `openbox-sync` to dereference symlinks before collapsing `..` and catch broken-link escapes (`RC-01`).
  - Switched `openbox-sync` from a hardcoded x86_64 `0x20000` flag to platform `libc::O_NOFOLLOW` (with `libc` locked in Cargo) so Linux ARM64 and other Unix targets retain symlink protection (`RC-05`), and rejected symlinked files in `approved_export_file` (`RC-06`).
  - Added symlink/escape guards across Save Vault, library sync, Flatpak grants, and exports, including non-following `delete_platform` walks that unlink links instead of recursing, same-inode `_move_file` guards so case-only renames/hardlinks never delete the kept file, and realpath-resolved storefront `_inside` checks (`RH-08`, `PP-07`/`PP-16`/`PP-17`).
  - Validated Save Vault snapshot index components and canonical containment, rejected symlinked vault paths, and deleted the full removal list on restore instead of reusing the 200-row preview cap (`PP-01`, `PP-05`).
- **Media, document, Steam & artwork containment:**
  - Validated `library_music`, `bigbox_startup_video`, and `platform_videos` on write in Rust (`crates/openbox-http`), and confined document, startup/platform video, and library music serving plus manual-entry, manual-entry/update, and documents lists to approved media roots via `approved_media_path` / `MEDIA_PATH_FIELDS` (rejecting symlinks on manual-entry convert; `RH-01`, `RH-02`, `PC-02`).
  - Rejected Windows drive roots (such as `C:\` / `\\?\C:\`) as approved media roots in `MediaProbeService::resolve_media_root`.
  - Confined preview IDs (`safe_identifier` + `contained_path`, surfaced as `PreviewNotFound`) and validated GOG media app IDs/slugs inside `media/gog` (with `gog_id` fallback and protocol-relative image URL normalization to `https`; `PC-04`, `PP-18`).
  - Rejected client-supplied Steam `shortcuts.vdf` paths that do not canonicalize to detected Steam userdata candidates, and required grid art copies to come from approved media files (`PC-03`, `PP-13`).
  - Contained artwork hygiene undo inside batch directories and approved media roots, sanitized snapshot names, removed batch-created files on undo, and marked journals consumed so Undo cannot replay (`PP-21`).
- **Plugin isolation, IDs, launch allowlists & sandboxing:**
  - Contained `plugin_checksum` and `_legacy_plugin_checksum` to the plugins root without bypassing symlink, traversal, or reserved-ID checks (`crates/openbox-plugins`, `app/plugins.py`).
  - Validated plugin IDs, reserved IDs, symlink rejection, containment, and manifest ID equality across every by-id API and handler, requiring an enabled plugin for `emulators/settings` (`PC-01`, `RH-03`, `RH-06`).
  - Hardened plugin `library_source` launch allowlists against shell, interpreter, script, system-binary, and URI-opener bypasses—checking both lexical and symlink-resolved paths so distro-symlinked coreutils cannot bypass checks and handling `.exe` URI-opener stems (`RH-04`, `RH-05`, `PP-14`).
  - Required explicit plugin network grants for metadata/media services, blocked nested service re-entrancy with a thread-local depth guard to stop `metadata.search` fork bombs (`PP-15`), routed `/api/v2/metadata/candidates/apply` plugin candidates through their hook, and re-verified plugin manifests and network grants at media download time (`PP-19`).
  - Masked only sandbox mount points (`/home`, `/tmp`, `/run`, `/mnt`, `/media`) that exist on the host root so Bubblewrap no longer fails trying to create missing directories on read-only `/`.
- **Child launch environment & CLI safety:**
  - Built an explicit launch environment in `launch_env` that scrubs `OPENBOX_TOKEN`, webhook secrets, provider API keys, and secret/linker variables (`LD_PRELOAD`, `LD_AUDIT`, `DYLD_*`) while keeping `PATH`, `HOME`, `DISPLAY`, `XDG`, Wayland, and locale variables intact (`RH-07`).
  - Passed `--` before game names in `hoard` calls and rejected option-like or control-character titles in both backends (`PP-04`).
- **HTTP, SSRF, redirects, credentials & archive hardening:**
  - Pinned webhook dials against `http.client` `_create_connection` clobbering (`PC-05`), strictly parsed `Host`/port headers, and removed query strings from RFC 9457 problem `instance` URIs so `?token=` never leaks into error bodies (`PC-08`).
  - Restricted OBS WebSocket endpoints to loopback, rejecting non-loopback hosts, invalid ports, query strings, and control/space characters (`PP-12`).
  - Stripped URLs from `reqwest` errors via `without_url` so provider passwords and API keys never leak to API bodies or logs (`RH-11`, `PP-11`), rejected HTTPS-to-HTTP redirect downgrades and IPv6 site-local ranges, routed provider calls through an HTTPS-only same-origin opener, pinned Deal Radar redirects to `https://store.steampowered.com` (`RH-13`), refused non-finite JSON (`NaN`/`Infinity`) before it can corrupt `library.json`, and tightened Gameyfin redirect cookie capture.
  - Refused `/api/v2/gameyfin/test` when the payload changes the origin or username from saved settings unless a password is explicitly supplied (`PP-06`).
  - Enforced XML general-entity resolution across importers, and validated every `7z -slt` archive member unconditionally even when `Size` is missing—rejecting unsized non-directory entries, leading `/` or `\`, NULs, drive prefixes, traversal, and link attributes (`PC-06`).
- **Native bridge origin & Windows `file://` checks:**
  - Verified the exact booted `http://127.0.0.1:<port>` origin for macOS `WKWebView` bridge messages and rejected RFC 3986 userinfo (`user:password@host`) in URLs (`native/native_host_mac.m`).
  - Tightened Windows local `file://` target checks to require explicit drive-qualified paths (`C:\...`, including `native/native_host_win.c`).
  - Pinned `VERIFIER_SHA256` in `scripts/install-macos.sh` before executing the downloaded `verify_release.py` (enforced by `scripts/check_macos_release.py`), and rejected order-8 small-order Ed25519 points (`_SMALL_ORDER_Y`) in `scripts/verify_release.py` to match `app/updates.py`.

## Rust / Python Parity & API Consistency

A wide pass removes subtle behavioral drift between native `openbox-server`, the Python fallback, and cross-platform OS helpers (`crates/openbox-http`, `crates/openbox-discovery`, `crates/openbox-sync`, `crates/openbox-emulators`, `crates/openbox-platform`, `crates/openbox-metadata`, `crates/openbox-cli`, `web_app.py`, `handlers/`, `app/`, `pkg/parity/`, `pkg/state/`):

- **Streaming, route & problem-envelope parity:**
  - Added `continue_shelf`, `discovery`, `smart_collections`, and `ra_hardcore` to streaming `GET /api/v2/library` pages.
  - Mapped missing-game `GET /api/v2/memories` to `404 GAME_NOT_FOUND`, aligned `POST /api/v2/obs/attach` empty-body validation, emitted node index `i` in Constellation when `id` is null, and standardized `403`/`429` `UNAUTHORIZED` / `request_id` envelopes and query-less RFC 9457 problem `instance` paths.
  - Added `GET /api/v2/bigbox/music`—the single route count change from 414 to 415—solely to stream configured `library_music` through approved-media checks instead of pointing an `Audio` element at a raw filesystem path that always returned 404 (`FE-20`).
  - Drained up to `1 MiB` of oversized `Content-Length` bodies in Python (`web_app.py`) before replying `400` so clients read the error instead of hitting `EPIPE`/`ECONNRESET`.
- **Job events, health scans, Launch Audit & SQLite lifecycle:**
  - Mapped `library-health-scan` to `library.health_scan` and `trail-rebuild` to `metadata.apply` consistently across Rust, Python, and SSE listeners; sorted artwork health deductions deterministically across both backends; and aligned Launch Audit job projection, progress counts, and missing-default-adapter detection.
  - Fixed `get_db_connection()` mutating `journal_mode` on cached SQLite readers, updated Python `pkg/state/sqlite_readmodel.py` (`SqliteReadModel.close()`) to reset `_closing` instead of permanently latching `_closed` when singletons are reused, and skipped scheduled health rescans on empty libraries at startup in both Python (`web_app.py`) and Rust (`crates/openbox-cli/src/main.rs`) while queueing due daily/weekly rescans immediately on startup.
- **Sync, backups, Quick Resume & state integrity:**
  - Honored `backup_auto_keep` (clamped `1..=52`) for scheduled backups in Rust instead of always using `AUTO_BACKUP_KEEP`.
  - Preserved sync credentials from `library.json["settings"]` (updating `library.json` on settings-only restores; `RC-02`, `PP-02`), dropped causal ancestors from parent IDs to stop fast-forward merge churn (`RC-03`, `PP-03`), and normalized game IDs inside `transact_state` before post-commit hooks (`RC-04`).
  - Preserved explicit `null` additive blocks on the Python state repair path (`app/state_store.py`) and synced `docs/api-v2.md`.
  - Promoted Quick Resume checkpoints only from confirmed clean sessions (`session_confirmed=False` on timeouts or non-zero exits), cleaning armed staging scratch and armed entries on aborted launches (`PP-24`).
- **Bulk edit, settings, defs, readiness & subsystem parity:**
  - Resolved UI array IDs and validated find-and-replace fields in bulk edit (`crates/openbox-imports/src/bulk_edit.rs`, `pkg/parity/parity_bulk_edit.py`).
  - Fixed settings round-trips for library root, presets, progress values, and badges across both backends and all 5 locales, and normalized Setup readiness `by_platform` across both backends.
  - Sent missing Python `defs` HTTP responses and aligned Rust emulator-definition update shapes (`handlers/defs.py`, `crates/openbox-emulators/src/defs_update.rs`).
  - Fixed Steam `shortcuts.vdf` parsing/encoding for Valve's root `0x08` terminator (`PP-08`), RetroAchievements section-scoped INI writes (Dolphin `[Achievements]` `ApiToken`, skipping uninstalled emulators, rejecting newline/quote injection; `PP-10`), EmuMovies media-type alias mapping and single binary download (`RH-12`, `PP-09`), duplicate media cleanup by file identity with reference remapping (`PP-20`, `RH-96`), and household derived views computed over full record history instead of head-only DAG rows (`PP-23`).
  - Increased `parity_dna` atomic-replace retries (`_REPLACE_ATTEMPTS = 20`), resolved Flatpak fixed/host roots in `parity_launch_doctor`, checked leading `/` on browser command paths in `parity_gamescope`, and fell back to `file://` URIs in `parity_reels` when Windows media and reel sit on different drives.
- **Cross-platform Windows & macOS runtime fixes:**
  - Added shared `openbox_platform::file_identity_key` using zero-initialized `GetFileInformationByHandle` volume serial + file index on Windows so hardlink aliases collapse identically to Unix device/inode (`crates/openbox-platform/src/paths.rs`, `crates/openbox-metadata/src/media.rs`).
  - Canonicalized Save Vault root keys so Windows 8.3 short paths (e.g. `RUNNER~1`) match canonical manifest roots (`crates/openbox-sync/src/save_vault.rs`).
  - Preserved Windows drive prefixes (`C:\` / `C:/`) when splitting YAML mappings in both Rust and Python, allowed `{EmulatorDir}` / `\`, `/`, and absolute core paths in `core_path_from_startup_args` and Launch Doctor, accepted drive-letter colons while rejecting Flatpak's permission delimiter `:` on every platform, and trimmed both `/` and `\` trailing separators in path identity.
  - Fixed macOS zombie child detection via `sysctl` `kinfo_proc` without disturbing paused processes—fixing `mib` pointer mutability and correcting 64-bit offsets (`p_stat` at byte 36, `p_pid` at byte 40) verified against a live zombie record.

## UI, Dialogs, Accessibility & Workflows

### Importers, Emulators, Media Queue & Metadata Reliability

(`crates/openbox-emulators`, `crates/openbox-imports`, `crates/openbox-metadata`, `crates/openbox-http`, `emulator_defs/`, `pkg/parity/`)

- **Safer emulator definition updates, bundled YAML fixes & RetroArch launch generation:** Added rollback and retracted-file cleanup on emulator definition pack updates, and fixed RetroArch `screen_effect` / monitor / `-maximize` / `--appendconfig` generation. Fixed 6 bundled definitions: `cemu-wiiu.yaml` (added `.wua` compressed Wii U archives), `duckstation-psx.yaml` (narrowed Quick Resume `glob` from `"*"` to `"*.sav"` so memory cards/textures/stray files are never treated as resume states), `pico8-pico8.yaml` (narrowed `png` to `p8.png` so covers/screenshots are not imported as cartridges), `retroarch-amiga.yaml` (renamed `platform` from `Commodore Amiga` to `Amiga`, matching `amiga-whdload.yaml`, while `pkg/parity/parity_constellation.py` keeps the old spelling mapped, adds `Microsoft MS-DOS`, `WiiWare`, `Virtual Boy`, `Nintendo Switch`, and `Neo Geo Pocket`, and normalizes platform-family lookups by case/whitespace), `retroarch-nes.yaml` (removed hardcoded Linux-only `core_path: /usr/lib/libretro/fceumm_libretro.so`), and `rpcs3-ps3.yaml` (removed impossible `firmware_sha1` on the `~/.config/rpcs3/dev_flash` directory).
- **Setup Wizard & storefront import fixes:** Kept `_request_sources` across setup revalidation, switched Setup Wizard `files` source matching to multi-suffix helpers (`.p8.png`), unwrapped Heroic nested library arrays, fixed Gameyfin/plugin storefront scan and import routing, decoded XML `GeneralRef` named and numeric entity references in LaunchBox sync (`RH-10`), and stopped UTF-8 boundary panics on non-ASCII ES-DE/LaunchBox path keys and mapped-root stripping (`RH-09`).
- **Metadata, media queue & subsystem edge cases:** Fixed metadata match/media job drop guards and `replace_existing` format-2 safety backups, and fixed `tray_recent`, `time_machine`, `repair`, `export`, `radio`, `picker`, `deals`, `netplay`, `deeplinks`, and `household` edge cases.

### Frontend Workflows, Dialogs & Accessibility

(`static/`, `themes/*.css`, `themes/Harbor Light.css`, `index.html`)

- **Match Review, async jobs & targeted settings saves:** Removed unsupported `media_allow_list` checkboxes/payload from Match Review (`FE-35`), sent `choose` on `possible` matches (`FE-36`), wired async `202` `waitForJob` across Setup/Settings/Metadata (`FE-30`, `FE-31`, `FE-34`, `FE-37`), updated `FACADE_ACTIVE` and `update_all` watching (`FE-38`), and changed Deals opt-in and Setup finish to POST only `{ deals_enabled: true }` / `{ welcome_completed: true }` instead of spreading all of `AppState.appSettings`.
- **Views, dialogs, Big Box, gamepad & toasts:** Implemented the missing-files library view (`static/state.js`), enforced `[hidden]` globally (`static/app.css`), unclipped toast popovers and moved `.toast` to `position: fixed` with `--space-md` stacking above newly opened `<dialog>` elements without layout shifts (`FE-05`), kept Big Box modal hosts focusable and dismissed startup video on every path, stopped background gamepad input behind overlays and let Back exit fullscreen 3D models, guarded backdrop dismissal and honored dialog `cancel` handlers, preserved structured notes and saved broken/portable flags, fixed `promptInput` signatures and manual playlist note edits (`FE-39`), fixed Game Editor Prev/Next modal guard, multi-browse `Name | ` formatting, focus filtering, `cancel` listeners, Command Palette deferred close, and popped-out Details scrolling/geometry (`FE-42`–`FE-48`), and fixed ephemeral dialog cleanup (`FE-117`) and theme-switch listener cleanup (`FE-131`).
- **Contrast, themes, localization, SSE & view consistency:** Resolved Harbor Light and Launch Doctor contrast failures (`FE-49`, `FE-59`), updated all 6 themes (`themes/*.css`) for `FE-99` (switching `--mood-ink` from `--white` to `--on-active`, adding `--bigbox-status-fg`, `--bigbox-status-strong`, and `--danger-fg`, and updating `--border-control`), and fixed locale defaulting (`FE-50`), Time Machine `game_id` revert (`FE-51`), `game_id` casing (`FE-52`), health/DNA/activity SSE handling (`FE-53`–`FE-56`), `openSessions` replay (`FE-57`), fallback clip rendering (`FE-58`), and the `renderPlatformDetails` race (`FE-63`).

## Launchers, Native Hosts, Packaging & Cross-Platform Reliability

(`openbox.sh`, `openbox-native.sh`, `openbox.ps1`, `openbox-native.ps1`, `scripts/openbox-launcher.sh`, `scripts/install.ps1`, `scripts/build_appimage.sh`, `scripts/build_macos_app.sh`, `scripts/macos_bundle_smoke.py`, `scripts/verify_release.py`, `scripts/check_plugin_catalog.py`, `scripts/verify_sbom_artifacts.py`, `scripts/diff_oracle.py`, `native/native_host_mac.m`, `native/native_host_win.c`, `.github/workflows/release.yml`, `.gitattributes`, `Cargo.toml`, `deny.toml`, `scripts/package-lock.json`, `tests/`)

- **Consistent launcher flag routing, macOS symlink shim & deep-link IDs:** Routed `--bigbox` and leading `--web` consistently across all 5 launchers (`openbox.sh`, `openbox-native.sh`, `openbox.ps1`, `openbox-native.ps1`, and `scripts/build_macos_app.sh`); updated the macOS CLI shim to walk symlink chains (Bash 3.2-safe, no `readlink -f`) so `~/.local/bin/openbox` stays anchored inside the bundle and bypass the GUI host for `--help`/`-h`/`--backup`/`--restore-backup`/`--launcher` (covered by `scripts/macos_bundle_smoke.py`); and checked `value.isascii() and value.isdigit()` in `scripts/openbox-launcher.sh` before treating deep-link IDs as numeric.
- **Windows & macOS native hosts and installer fixes:** Updated stale `NATIVE_HOST_VERSION` from `1.13.1` to `3.2.1` in both `native/native_host_mac.m` and `native/native_host_win.c` (now gated in `scripts/check_version_sync.py`; `IN-37`), added `-All` to Windows `Get-Command` interpreter discovery (`scripts/install.ps1`), fixed `pipe_server_thread` shutdown handoff with `InterlockedExchangePointer` (`native/native_host_win.c`), and omitted the trailing slash on empty-value macOS `openbox://` URIs such as `openbox://bigbox` (`native/native_host_mac.m`).
- **Release workflow, AppStream, SBOM, catalog, license & dev-dependency hygiene:** Fixed the macOS release installer artifact fallback by publishing `OpenBox-macos-install.sh` from the macOS build artifact (keeping `NOTARIZED_BUILD=1` on signed builds with a checkout fallback to `scripts/install-macos.sh` for unsigned builds), installed AppImage metadata as `io.openbox.GameLauncher.metainfo.xml` instead of `openbox.appdata.xml` for `appstreamcli`/AppImageHub compliance (`scripts/build_appimage.sh`), generated macOS SBOMs over the full `.app` bundle (so `Contents/MacOS/OpenBox` and `Contents/MacOS/openbox-server` are inventoried and hashed) verified by new gate `scripts/verify_sbom_artifacts.py`, added `scripts/check_plugin_catalog.py` to keep the online catalog pin aligned with bundled `plugins/catalog.json`, sanitized branch slashes in SBOM filenames for `workflow_dispatch` runs (`.github/workflows/release.yml`), added `.gitattributes` enforcing LF endings on hash-pinned `plugins/catalog.json`, `scripts/verify_release.py`, and `scripts/install-macos.sh`, corrected the Cargo workspace license metadata from `MIT` to `AGPL-3.0-only`, enabled `[licenses.private]` in `deny.toml`, and bumped npm dev dependencies (`@isaacs/nonrecursive-glob-match` `1.1.14`, `brace-expansion` `5.1.6`, `minimatch` `11.0.31`, `ws` `8.23.4`) in `scripts/package-lock.json` to clear `npm audit` findings.
- **Test-suite & CI-only stabilization (no runtime behavior change):** Restored POSIX/Linux decorators on `test_staged_install_locale_endpoints`, restored the executable bit on `scripts/diff_oracle.py`, normalized `computed_at` / `library_page` / `jobs_list` and seeded non-due auto-backup state in `scripts/diff_oracle.py`, aligned the Windows suite timeout in `scripts/run_windows_tests.py`, gated Unix/Linux-only symlink/Wine/bubblewrap tests cleanly, fixed `ui_smoke.cjs` host matching, widened the folder-tracking discovery window on slow CI runners, and hardened timing-sensitive tests in both Python and Rust (`tests/`), including keeping `tests/test_insights.py` malformed-history dates inside one calendar year across Jan 1–2 rollovers.

## Upgrade in Under a Minute

Every release package ships the native Rust `openbox-server` binary directly with zero bundled Python runtime. AppImage, Windows, and macOS downloads include SHA-256 checksums and Ed25519 signatures verified by the installers and in-app updater.

| Platform | Download | What's Inside |
|---|---|---|
| **Linux x86_64** | [`OpenBox-x86_64.AppImage`](https://github.com/vindeckyy/OpenBoxGL/releases/download/v3.2.1/OpenBox-x86_64.AppImage) | Native Rust `openbox-server`, WebKitGTK host, zero bundled Python, `GLIBC_2.35` floor, zsync delta updates, `.sha256` / `.sig` / CycloneDX SBOM |
| **Linux aarch64** | [`OpenBox-aarch64.AppImage`](https://github.com/vindeckyy/OpenBoxGL/releases/download/v3.2.1/OpenBox-aarch64.AppImage) | Native Rust `openbox-server`, WebKitGTK host, zero bundled Python, `GLIBC_2.35` floor, zsync delta updates, `.sha256` / `.sig` / CycloneDX SBOM |
| **Linux Flatpak** | [`OpenBox-x86_64.flatpak`](https://github.com/vindeckyy/OpenBoxGL/releases/download/v3.2.1/OpenBox-x86_64.flatpak) | Native Rust `openbox-server` + WebKitGTK host bundled directly; GNOME 51 runtime |
| **Windows x86_64** | [`OpenBox-x86_64-windows.zip`](https://github.com/vindeckyy/OpenBoxGL/releases/download/v3.2.1/OpenBox-x86_64-windows.zip) | Standalone `openbox-server.exe` + WebView2 `native_host.exe` (no Python needed to launch), `.sha256` / `.sig` |
| **Windows ARM64** | [`OpenBox-arm64-windows.zip`](https://github.com/vindeckyy/OpenBoxGL/releases/download/v3.2.1/OpenBox-arm64-windows.zip) | Standalone ARM64 `openbox-server.exe` + ARM64 WebView2 `native_host.exe` (no Python needed to launch), `.sha256` / `.sig` / CycloneDX SBOM |
| **macOS (Universal)** | [`OpenBox-macos.zip`](https://github.com/vindeckyy/OpenBoxGL/releases/download/v3.2.1/OpenBox-macos.zip) | Universal `arm64` + `x86_64` `OpenBox.app` (WKWebView) + `openbox-server`; ad-hoc signed, `.sha256` / `.sig` / CycloneDX SBOM |

### Linux

Use the signed AppImage installer (auto-detects `x86_64` or `aarch64`, verifies the key pin, SHA-256 checksum, and Ed25519 signature, and installs to `~/.local/bin`):

```bash
VERSION=3.2.1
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
VERSION=3.2.1
curl --proto '=https' --tlsv1.2 --fail --location \
  --output install-macos.sh \
  "https://github.com/vindeckyy/OpenBoxGL/releases/download/v${VERSION}/install-macos.sh"
less install-macos.sh
OPENBOX_RELEASE_TAG="v${VERSION}" bash install-macos.sh
```

### Windows

Download and extract `OpenBox-x86_64-windows.zip` (or `OpenBox-arm64-windows.zip`):

- **Portable launch (no Python required):** Run `OpenBox\openbox.cmd` directly from the extracted folder.
- **Full verified install (Start Menu + `openbox://` links + PATH):** Run `powershell -ExecutionPolicy Bypass -File .\OpenBox\scripts\install.ps1 -Tag "v3.2.1"` from PowerShell (verifies the Ed25519 signature using Python 3.11+ via `app\updates.py` and installs to `%LOCALAPPDATA%\OpenBox`).
- **Source checkouts:** Standalone `OpenBox-x86_64-windows-native-host.exe` and `OpenBox-arm64-windows-native-host.exe` binaries (with `.sha256` and `.sig`) are also attached to the release for placing alongside a locally built `openbox-server.exe` as `native_host.exe`.

## Compatibility and Contract Notes

> [!NOTE]
> **Upgrading from OpenBox 3.2.0, 3.1, 3.0, 2.1, or 2.0?** Nothing breaks. Schema 7 opens unchanged, `ui_state.continue_shelf` continues to survive a 3.1 read/write round trip, and deleting `sqlite_readmodel.db` still loses nothing (the search projection rebuilds automatically from `library.json`). See [docs/upgrade-3.2.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/upgrade-3.2.md) for rollback guidance.

- **Coming from 1.19 (schema 6) or earlier:** Opening a library does not migrate it automatically. Schema 6 waits for `openbox --migrate-library` (writing `library.v6.backup.json` first). Schema 1 through 5 requires opening once on OpenBox 2.1 before upgrading to 3.x. See [docs/upgrade-3.0.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/upgrade-3.0.md).
- **Removed legacy surfaces (unchanged from 3.0.0):** `openbox --rollback-library` remains removed (exits 4 without touching files; use OpenBox 2.1.0 to restore `library.v6.backup.json`). Plugin API v1 remains removed; plugins must declare `"api_version": 2`.
- **Python source fallback retained through 3.2 (ADR 0118):** Shipped release packages remain Rust-only with zero bundled Python runtime. Source checkouts retain `OPENBOX_BACKEND=python` and `scripts/diff_oracle.py` until one full stable cycle completes cross-host lifecycle verification on Linux, macOS, and Windows.
- **Python 3.11+ only for source runs and Python plugins:** Prebuilt release packages run natively on `openbox-server` without Python. Running from Python source (`OPENBOX_BACKEND=python`) or executing `.py` v2 plugins requires Python 3.11 or newer. Building `openbox-server` from source requires Rust 1.92+ (Edition 2024; `rust-toolchain.toml` pins `1.99.1`).

<details>
<summary><strong>Technical contract matrix (3.2.0 vs 3.2.1)</strong></summary>

| Contract | 3.2.0 | 3.2.1 |
|---|---|---|
| Server backend | Native Rust (`openbox-server`; source fallback retained per ADR 0118) | Native Rust (`openbox-server`; source fallback retained per ADR 0118) |
| Formal scale | 50,000 games | 50,000 games |
| Public API | `/api/v2` (414 routes) | `/api/v2` (415 routes; adds `GET /api/v2/bigbox/music` solely to fix `FE-20` background-track 404s) |
| Native host channel | `/api/host` (4 routes) | `/api/host` (4 routes) |
| `KNOWN_SETTINGS` | 161 | 161 |
| Library schema | 7 (no migration on open) | 7 (no migration on open) |
| Sessions mirror format | 1 (`sessions.json`) | 1 (`sessions.json`) |
| Backup format | Write 2, read 1 and 2 | Write 2, read 1 and 2 |
| Plugin API | 2 only | 2 only |
| Sync format | 3 | 3 |
| Canonical store | `library.json` | `library.json` |
| Reliability catalog | 194 scenarios | 194 scenarios |

</details>

## Known Limits

- Binary sizes for `v3.2.1` are published with the release build artifacts on GitHub Releases rather than hardcoded ahead of CI packaging.
- Quick Resume remains verified on Linux x86_64 against controlled RetroArch and MAME harnesses plus Flatpak `org.libretro.RetroArch 1.22.2` and `org.mamedev.MAME 0.289` CLI probes; hands-on gameplay sessions with live libretro cores and Quick Resume on Windows and macOS are not yet verified.
- Quick Resume does not suspend arbitrary native PC processes, does not sync saves across devices, and cannot guarantee recovery after an unexpected crash or power loss.
- Multi-file Save Vault restores pre-check hashes before writing and keep a mandatory pre-restore safety snapshot, but cannot guarantee OS-level atomicity across multiple destination files if a mid-restore disk/permission error occurs.
- The macOS bundle is ad-hoc signed, so first launch and ad-hoc updates require Privacy & Security confirmation (`System Settings > Privacy & Security > Open Anyway`).
- Linux-only features (such as Steam Game Mode / Gamescope, Flatpak management, Wine/Proton, and Faugus) remain hidden on Windows and macOS by design via the server capability contract.
- OpenBox 1.19 cannot read a schema 7 library.
- Windows paths longer than 260 characters depend on the system long-path opt-in.
- Flathub submission is tracked separately.
