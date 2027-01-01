# OpenBox 3.2.1: Reliability, Parity & Security Hardening

**OpenBox 3.2.1 is a large bug-fix update with no new features—just ironing out the kinks. It hardens security, tightens Rust/Python parity, and fixes defects across emulators, importers, the UI, themes, launchers, and packaging while staying 100% drop-in compatible with 3.2.0, 3.1, 3.0, and 2.x.**

> [!TIP]
> **Zero-friction drop-in upgrade for OpenBox 3.2.0, 3.1, 3.0, and 2.x users:** Install 3.2.1 over your existing copy and open it. Your `library.json` (schema 7), box art, saves, Save Vault snapshots, settings, themes, and playlists load untouched with **zero migration and zero re-scraping**.

Full changelog: [CHANGELOG.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/CHANGELOG.md) | Code diff: [v3.2.0...v3.2.1](https://github.com/vindeckyy/OpenBoxGL/compare/v3.2.0...v3.2.1) | Previous notes: [3.2.0 Release Notes](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/archive/release-notes-3.2.0.md) | Upgrade guide: [upgrade-3.2.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/upgrade-3.2.md) | Coming from 1.x? Read [upgrade-3.0.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/upgrade-3.0.md)

## What Was Fixed

For the exhaustive item-by-item breakdown, see [CHANGELOG.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/CHANGELOG.md) and the [v3.2.0...v3.2.1](https://github.com/vindeckyy/OpenBoxGL/compare/v3.2.0...v3.2.1) diff.

### Security & Safety
- **Paths & symlinks:** Closed symlink, traversal, and export escapes (incl. Linux ARM64 `O_NOFOLLOW`), and rejected Windows drive roots as media roots.
- **Media & artwork:** Confined music, videos, documents, previews, GOG/Steam art, and artwork-hygiene undo to approved roots and Steam userdata.
- **Plugins & sandbox:** Validated plugin IDs, manifests, network grants, and launch allowlists (blocking bypasses and recursion); masked only existing Bubblewrap mounts.
- **Launch env & CLI:** Scrubbed tokens, API keys, and linker vars from child game environments, and rejected option-like/control-char titles in `hoard`.
- **Network, XML & archives:** Pinned redirects, scrubbed HTTP error URLs, locked OBS to loopback, blocked non-finite JSON and credential-swap tests, resolved XML entities, and rejected unsafe/unsized `7z` entries.
- **Bridges & signatures:** Checked exact localhost origin (no userinfo) in macOS `WKWebView`, required drive-qualified Windows `file://` targets, pinned the macOS verifier SHA-256, and rejected small-order Ed25519 points.

### Backend, Parity & API
- **API & Big Box music:** Added missing fields to streaming library pages, stripped `?token=` from errors, and added `GET /api/v2/bigbox/music` solely to fix Big Box track 404s.
- **Scans & SQLite:** Aligned health-scan, Launch Audit, and job-event projections with deterministic artwork deductions; fixed SQLite reader reuse and empty-library startup rescans.
- **Sync, backups & Quick Resume:** Honored `backup_auto_keep` (`1..=52`), kept sync credentials and clean merges intact, preserved `null` blocks, and promoted Quick Resume only from clean sessions.
- **Importers & subsystems:** Fixed bulk-edit validation, locale round-trips, Steam `shortcuts.vdf` terminators, RetroAchievements INIs, EmuMovies downloads, duplicate-media cleanup, household history, and LaunchBox/ES-DE UTF-8/XML edge cases.
- **Cross-platform runtime:** Added Windows hardlink identity and 8.3 Save Vault canonicalization, kept drive prefixes in YAML/path checks, handled cross-drive reel `file://` URIs, and fixed macOS `sysctl` zombie detection.

### UI, Themes & Workflows
- **Setup & Match Review:** Kept setup sources across revalidation, handled `.p8.png` and Heroic/Gameyfin/plugin imports, cleaned up Match Review, wired job polling, and saved only changed Deals/Setup flags.
- **Views, dialogs & gamepad:** Added the missing-files view, enforced `[hidden]`, fixed toast clipping/stacking over dialogs, blocked background gamepad input, and fixed Big Box video dismissal and Cancel/Escape/focus handling.
- **Editors, playlists & SSE:** Fixed playlist notes, Game Editor navigation, Command Palette close timing, Details pop-out scrolling, Time Machine reverts, `game_id` casing, `openSessions` replay, SSE updates, and listener cleanup.
- **All 6 themes:** Fixed Harbor Light and Launch Doctor contrast failures and updated all 6 themes with accessible status, danger, mood-ink, and control-border colors.

### Launchers, Emulators & Packaging
- **5 launchers & macOS shim:** Routed `--bigbox` and leading `--web` consistently across all 5 launchers, kept the macOS symlink shim anchored inside the bundle for CLI flags, and checked numeric deep-link IDs.
- **Native hosts & installers:** Bumped `NATIVE_HOST_VERSION` from `1.13.1` to `3.2.1` (macOS/Windows), fixed Windows pipe shutdown races and `-All` interpreter discovery, and dropped trailing slashes on empty macOS `openbox://` URIs.
- **6 emulator defs:** Added `.wua` (`cemu`), narrowed Quick Resume to `*.sav` (`duckstation`) and carts to `p8.png` (`pico8`), unified `retroarch-amiga` as `Amiga` (legacy name kept mapped), dropped hardcoded `core_path` (`retroarch-nes`), and removed impossible directory `firmware_sha1` (`rpcs3`).
- **Pack updates & RetroArch:** Added rollback and retracted-file cleanup on definition updates, and fixed RetroArch `screen_effect`, monitor, `-maximize`, and `--appendconfig` generation.
- **Packaging, SBOM & license:** Fixed macOS installer fallback, renamed AppImage metadata to `io.openbox.GameLauncher.metainfo.xml`, inventoried full macOS `.app` binaries in SBOMs, pinned the plugin catalog/LF endings, fixed Cargo license to `AGPL-3.0-only`, and updated npm dev deps for `npm audit`.
- **CI & test stability:** Stabilized timing, platform-gated, and diff-oracle tests—including keeping `test_insights.py` malformed-history dates inside one calendar year across Jan 1–2 rollovers.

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

```bash
VERSION=3.2.1
curl --proto '=https' --tlsv1.2 --fail --location \
  --output install.sh \
  "https://github.com/vindeckyy/OpenBoxGL/releases/download/v${VERSION}/install.sh"
less install.sh
OPENBOX_RELEASE_TAG="v${VERSION}" bash install.sh
```

Or run `OpenBox-x86_64.AppImage` / `OpenBox-aarch64.AppImage` directly (`chmod +x`), or install the Flatpak with `flatpak install --user OpenBox-x86_64.flatpak`.

### macOS

Pass `--replace` on the last line when replacing an existing `OpenBox.app`:

```bash
VERSION=3.2.1
curl --proto '=https' --tlsv1.2 --fail --location \
  --output install-macos.sh \
  "https://github.com/vindeckyy/OpenBoxGL/releases/download/v${VERSION}/install-macos.sh"
less install-macos.sh
OPENBOX_RELEASE_TAG="v${VERSION}" bash install-macos.sh
```

### Windows

Extract `OpenBox-x86_64-windows.zip` (or `OpenBox-arm64-windows.zip`):

- **Portable launch (no Python required):** Run `OpenBox\openbox.cmd`.
- **Full verified install:** Run `powershell -ExecutionPolicy Bypass -File .\OpenBox\scripts\install.ps1 -Tag "v3.2.1"` (requires Python 3.11+ to verify the Ed25519 signature; installs to `%LOCALAPPDATA%\OpenBox`).
- **Source checkouts:** Standalone `OpenBox-x86_64-windows-native-host.exe` and `OpenBox-arm64-windows-native-host.exe` (`.sha256` / `.sig`) are also attached.

## Compatibility and Contract Notes

> [!NOTE]
> **Upgrading from OpenBox 3.2.0, 3.1, 3.0, 2.1, or 2.0?** Nothing breaks. Schema 7 opens unchanged, `ui_state.continue_shelf` survives a 3.1 round trip, and deleting `sqlite_readmodel.db` loses nothing (it rebuilds from `library.json`). See [upgrade-3.2.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/upgrade-3.2.md) for rollback guidance.

- **From 1.19 (schema 6) or earlier:** Run `openbox --migrate-library` first (writes `library.v6.backup.json`). Schema 1–5 requires opening once on OpenBox 2.1. See [upgrade-3.0.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/upgrade-3.0.md).
- **Unchanged removals:** `openbox --rollback-library` remains removed (exits 4); plugin API v1 remains removed (use `"api_version": 2`).
- **Runtimes:** Prebuilt packages need no Python. Source fallback (`OPENBOX_BACKEND=python`, retained per ADR 0118) and `.py` v2 plugins require Python 3.11+; building `openbox-server` requires Rust 1.92+.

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

- Binary sizes for `v3.2.1` are published with the release artifacts on GitHub Releases.
- Quick Resume is verified on Linux x86_64 against RetroArch/MAME harnesses and Flatpak CLI probes; live libretro core gameplay and Windows/macOS Quick Resume are not yet verified.
- Quick Resume does not freeze arbitrary PC processes, sync saves across devices, or guarantee crash/power-loss recovery; multi-file Save Vault restores keep a safety snapshot but are not OS-atomic across files.
- The macOS bundle is ad-hoc signed (`System Settings > Privacy & Security > Open Anyway` on first launch).
- Linux-only features (Gamescope, Flatpak, Wine/Proton, Faugus) stay hidden on Windows and macOS; OpenBox 1.19 cannot read schema 7; Windows paths over 260 chars require OS opt-in; Flathub is tracked separately.
