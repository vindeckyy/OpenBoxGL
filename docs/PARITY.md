# OpenBox Parity Matrix

OpenBox tracks LaunchBox feature parity for Linux, Windows, and macOS environments. For contribution and release workflow, see [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md). The latest release is **v3.2.1** (patch hardening for **v3.2.0** "Pick Up & Play"), adding the Continue shelf (up to 3 pinned games and up to 6 shelf entries total with bookmarks across desktop and Big Box), completing real process-boundary session tracking, privacy parity, native Rust Quick Resume capture/load for supported RetroArch and MAME profiles, on-close Save Vault and ZIP save protection with trustworthy partial-restore reporting, direct LaunchBox/ES-DE imports with compact token-verified apply, and whole-library batched metadata matching—while retaining the source-level Python fallback and differential oracle through 3.2 (ADR 0118), keeping library schema 7 unchanged without migration on open and formal scale at 50,000 games (ADR 0116). The previous lines were **v3.1.0** (Rust server hardening and ADR 0117 layout consolidation), **v3.0.0** ("The Rust-y Box", migrating the backend to Rust and adding Save Vault, Achievement Trail, Deal Radar, Player's Log, and Backlog Itinerary), **v2.1.0** ("the 2.0 contracts made permanent"), **v2.0.0** ("Stable contracts"), 1.19.1 ("Platform parity"), 1.19.0 ("Now on macOS"), 1.18.0 ("Clearer, deeper library"), 1.17.0 ("Every Launcher"), and 1.16.0/1.16.1 ("Make it true" and its fix release).

> **Legal disclaimer:** OpenBox is an independent open-source project and is NOT affiliated, associated, authorized, endorsed by, or in any way officially connected with LaunchBox or Unbroken Software, LLC. Reference to LaunchBox features is solely for software compatibility tracking and open-source parity comparison.

Acceptance source: [LaunchBox product overview](https://www.launchbox-app.com/about), [Windows changelog](https://www.launchbox-app.com/about/changelog), and [plugin overview](https://feedback.launchbox-app.com/help/articles/1605395-plugins-overview).

`done` means the workflow is usable end to end on Linux. `partial` means a deliberate Linux equivalent exists but LaunchBox’s Windows/premium surface is broader or unavailable. `missing` means no usable equivalent yet.

> **Platform note:** since [ADR 0048](adr/0048-windows-port.md) OpenBox also runs on Windows (signed portable install, WebView2 window), and since [ADR 0085](adr/0085-macos-support.md) on macOS 11+ (signed universal app bundle, WKWebView window). The rows below describe **Linux** behavior; the Windows and macOS channels have their own sections below. Rows that name Linux-only machinery — AppImage/Flatpak packaging, gamescope/Game Mode, XDG desktop entries, Flathub emulator management — remain Linux-only and are marked so in the Windows and macOS sections. Since 1.19.1 one server-computed capability contract ([ADR 0086](adr/0086-platform-capability-contract.md)) decides which of those controls each host shows, so a control cannot appear on a platform that cannot run it.

## 2.0 platform changes

These are the capabilities 2.0 adds on top of the matrix below. They are listed here because
they change what a user can do on every platform, not because LaunchBox has them.

| Capability | Linux | Windows | macOS | Notes |
|---|---|---|---|---|
| Portable library | done | done | done | Game paths under one folder are stored as tokens, so the folder can move between drives and machines (ADR 0090) |
| Library format 7 with rollback | done | done | done | The library upgrades on first start, keeps a byte-identical copy of the old file, and rolls back on request (ADR 0089) |
| Integrity check and media manifest | done | done | done | Missing, unreadable, and outside-folder paths, plus media changed behind the app's back (ADR 0090) |
| Compatibility report | done | done | done | Themes, backups, settings keys, plugins, API, and sync folder, each with a disposition |
| Versioned public API and host channel | done | done | done | `/api/v2` for clients, `/api/host` for the native window, with an OpenAPI document (ADR 0091) |
| Plugin API v2 | done | done | done | Versioned manifests, the JSON Lines runner, and versioned read-only host services (ADR 0092) |
| Backup format 2 | done | done | done | Per-file SHA-256 manifest, a per-member restore report, and a 1.19-compatible export (ADR 0093) |
| macOS notarization | n/a | n/a | conditional | A notarized bundle ships when the Developer ID secrets are available; otherwise the bundle stays ad-hoc (ADR 0094) |
| Windows ARM64 artifact | n/a | done | n/a | The `windows-11-arm` release lane publishes `OpenBox-arm64-windows.zip` and `OpenBox-arm64-windows-native-host.exe`, signed and attested like x86_64; the installer and updater select the artifact by CPU (ADR 0095) |
| Flatpak submission | conditional | n/a | n/a | Submission-ready; the submission itself is a maintainer decision (ADR 0013) |

## 3.0 platform changes

These are the capabilities 3.0 adds on top of the matrix below.

| Capability | Linux | Windows | macOS | Notes |
|---|---|---|---|---|
| Native Rust backend and 50,000-game scale | done | done | done | `openbox-server` ships in every package with zero bundled CPython; formal scale is 50,000 games (ADR 0115, ADR 0116); source-level Python fallback and differential oracle are retained through 3.2 (ADR 0118) |
| Continue shelf, pins, and bookmarks | done | done | done | Up to 3 pinned games (`MAX_CONTINUE_PINS = 3`) alongside recent titles (up to 6 shelf entries total) and Moment bookmarks (`moment_id`) in `ui_state.continue_shelf` (`POST /api/v2/library/pins`), shared across desktop and Big Box (Stage, Hybrid, CoverFlow), 3.1 schema-7 round-trip safe (3.2.0) |

## Capability matrix

| Capability | Status | Acceptance check |
|---|---|---|
| Local library, metadata editing, search, filters, favorites | done | Changes persist and remain searchable |
| Platform and collection navigation | done | Counts and filters update from real games |
| Local executable and ROM import | done | Multi-disc M3U generation, multi-platform folder import, and emulator recommendations on import work |
| Steam installed-game import | done | Manifests are discovered across Steam libraries |
| Steam metadata and artwork | done | Selected game downloads real store data and media |
| SteamGridDB artwork provider | done | Optional `STEAMGRIDDB_API_KEY` provider searches, previews, applies, and bulk-matches cover, background, clear-logo, icon, and banner artwork with a local cache (1.11.0) |
| Steam launching | done | Imported App ID launches through Steam or its URI |
| Epic, GOG, and Amazon imports through Heroic | done | Installed manifests import and launch through Heroic |
| EA, Ubisoft, and Xbox imports | partial | Windows imports installed GOG, EA app, and Ubisoft Connect games natively; on Linux, Lutris/Heroic catalog import provides EA, Ubisoft, and Xbox/Game Pass tagging. Native Xbox PC package scanning remains unavailable on Linux (1.17.0) |
| MAME and FinalBurn full-set imports | done | DAT/XML metadata classifies and imports merged, split, and non-merged sets |
| LaunchBox Games Database matching | done | Official daily database sync, local matching, selected metadata/media downloads, and `scope: "library"` whole-library batched matching (`POST /api/v2/metadata/matches/preview`, < 64 KiB request) work (3.2.0) |
| Full LaunchBox media catalog | done | Box backs, spines, 3D boxes, clear logos, fanart, banners, title screens, carts, discs, and advertisement flyers download from the database alongside covers, backgrounds, and screenshots; manuals are user-supplied paths because the LaunchBox metadata feed ships no manual images |
| Media manager and image groups | done | Grid image groups, extended artwork groups, audits, bulk downloads, duplicate cleanup, region priority, and download limits work |
| Media automation queue | done | Auto-import enqueues poster, square, screenshot, video, music, and manual downloads into a durable queue with pause/resume/cancel/retry, per-item errors, global and per-group limits, provider priority, and LaunchBox media content validation (1.18) |
| Emulator profiles and per-game commands | done | Commands launch without a shell |
| Emulator installation and automatic configuration | done | Install, Update All, open emulator, recommend-on-import, and dependency checks work |
| Emulator settings and versions | done | Manage Emulators displays installed versions and update availability, supports an opt-out, and edits managed/global/per-platform settings; MAME and RetroArch settings render launch arguments and `--appendconfig` (1.18) |
| Archive extraction before launch | done | ZIP uses safe built-in extraction; 7z/RAR use installed 7z |
| Startup and shutdown screens | done | Screens follow the launched process from start through its actual exit |
| Play counts, time, and session history | done | Sessions persist with duration and exit status |
| Additional apps, versions, and documents | done | Extras launch from each game's detail pane |
| Manuals and reader | done | Reader toolbar supports page navigation, spread layout, light/dark themes, persisted appearance, remappable keys/controller buttons, and a system-viewer fallback |
| Save management | done | Discover, scan, retention limits, versioned backups, backup-on-close, hashed manifests, previewed selective restore, and an enable/disable toggle work |
| RetroAchievements | done | Optional account integration provides matching, progress, badges, Big Box filters, pause access, and emulator injection; it is separate from OpenBox launcher trophies |
| OpenBox launcher trophies | done | Deterministic local trophy rules evaluate library and history, persist award dates, and render the trophy case (1.11.0) |
| Video, music, and screenshot playback | done | Multi-category videos, library BGM, video/BGM mix, capture, and gallery work |
| Playlists, auto-filters, and saved filters | done | Platform, view, search rules, ordered manual members, parent playlists, and notes save, apply, update, and delete |
| Big Box controller-first navigation | done | Stage, hybrid, and CoverFlow layouts; filter/sort/RA filters; pause overlay; screensaver launch |
| Steam Game Mode / gamescope guest | done | `--game-mode` opens Big Box; guest detection; Steam launches keep Input; non-Steam windows get best-effort STEAM_GAME props |
| Gamescope presets | done | 8 deck/display profiles (Steam Deck, HD, 1080p, 1440p, 4K, integer, stretch, borderless) selectable from Settings → Controller (1.7.2) |
| MangoHud performance overlay | done | Optional on-screen performance overlay via `MANGOHUD=1` env on launch; toggle in Settings → Controller (1.7.2) |
| Themes and per-platform themes | done | Six stock CSS themes ship with the Web UI (five styled themes plus a WCAG-AAA High Contrast theme that proves the token contract); import, persist, apply live, and open-folder access work |
| Plugin manager and extension API | done | Local packages install and run hooks with checksum-bound trust, sandboxing, per-plugin settings, capability manifests, data/credential stores, storefront/metadata/media/stats/emulator/discovery providers, localized notifications, and bounded host services; curated community catalog is bundled (1.18) |
| Backups and restore | done | The web UI lists archives, shows manifests, restores selected archives, and creates a pre-restore safety copy. Backup diff API (`GET /api/v2/backup/diff`) compares current library against archives (1.7.2) |
| Library audit and missing-file checks | done | Files, provider-aware duplicates, media, extras, saves, and emulator configuration are audited |
| Linux packaging and updates | done | AppImage build, Flatpak manifest, Makefile install/uninstall, desktop entry, and verified update mechanism |
| Welcome wizard and first-run setup | done | Setup Center stepper with a six-step quick path and optional advanced steps, preview-before-commit imports, emulator readiness, metadata match review, and Launch check batch preflight |
| Durable background operations | done | Activity drawer with SSE progress, cancellation, retry/resume, and `operations.json` persistence |
| Launch readiness preflight | done | Launch Doctor validates paths, adapters, Flatpak/native executables, BIOS/firmware, and tokenized arguments before launch. BIOS SHA1 drift detection reports `BIOS_SHA1_DRIFT` when a BIOS file exists but its hash doesn't match the expected value (1.7.2) |
| Play Insights local analytics | done | Local 366-day playtime heatmap (levels 0–4), streaks, momentum, top platforms/genres with zero telemetry |
| Optional SQLite read model | done | `OPENBOX_ENABLE_SQLITE_READ=1` enables FTS5 search, indexed queries, and GROUP BY facets for libraries beyond the JSON path; the read model also self-enables at 5,000+ games unless explicitly opted out (1.12.0, ADR 0047). JSON remains source of truth. 10k/20k remain blocking CI gates and the 50,000-game run is the release verification run (ADR 0116) |
| Visual chip builder for collections | done | Filter presets render as visual chips via `rules_to_chips`/`chips_to_rules` round-trip conversion (1.7.2) |
| Searchable settings pages | done | Settings dialog filters fields by name and related terms |
| Session history toggle and viewer | done | Play sessions can be disabled and are browsable from the History menu |
| Arrange-by scrollbar | done | Large sorted views expose a jump bar with group markers |
| Delete media on game removal | done | Removing a game can optionally delete its associated media files |
| Save backup on session close | done | Automatic Save Vault snapshots (`save_vault_on_close`) and ZIP backups (`backup_on_close`) run natively on confirmed clean session closes and report explicit `off`, `skipped`, `running`, `saved`, `no_saves`, `partial`, `failed`, `cancelled`, or `unknown` outcomes in the session recap (3.2.0) |
| Game progress automation | done | Playing and paused progress values can be updated from play time and idle days |
| Open emulator and install all | done | Installed emulators can be launched directly and bulk-installed from Flathub |
| Shutdown progress and force close | done | Exiting with running games shows shutdown status and supports force close |
| Ctrl+, settings shortcut | done | Opens Settings from the keyboard |
| Platform documents | done | Platform detail pane and document storage API work per platform |
| Sidebar filter section management | done | Hidden sidebar sections apply live from Settings |
| CoverFlow / 3D box models | done | CoverFlow layout plus CSS 3D box, jewel, long-jewel, double-jewel, and cassette models with rotation lock, per-platform cassette back/case style, and per-game/per-platform selection; the selected CoverFlow card renders the model |
| Game Discovery Center | done | Curated local discovery lists launch from the Discovery menu |
| EmuMovies / Bezel Project | done | Bezel downloads and EmuMovies credential/download work with licensed accounts; EmuMovies is also a queue provider for covers, box backs/spines/3D boxes, screenshots, title screens, marquees, cart fronts/backs, discs, clear logos, theme and snap videos, manuals, and music |
| Storefront Manager / uninstalled auto-import | done | Unified storefront dialog, catalog browse, uninstalled import, per-source platform/only-new options, and startup auto-import with per-source progress and a 30-second budget work; plugin storefronts share the same flow |
| Gameyfin self-hosted library | done | Catalog import, background install with status polling, install/uninstall on demand, desktop + Big Box owned/installed filters |
| Ludusavi / Hoard save tools | done | Optional CLI hooks from game detail when binaries are on PATH |
| ScummVM / RPCS3 / Vita3K library import | done | Dedicated import endpoints scan common emulator libraries; RPCS3 also reads external folders and ISOs from `games.yml` and `config.yml` |
| PICO-8, MSU-1, and WHDLoad imports | done | Dedicated source buttons and definitions import PICO-8 carts, MSU-1 patches, and Amiga WHDLoad folders (1.18) |
| MAME community high scores | done | Local high-score discovery parses MAME tables, renders a searchable table, and exports/imports sharing bundles |
| Steam achievements and playtime | done | Optional Steam Web API credentials import per-app achievements and playtime; provider tabs merge plugin/built-in achievement sources, and playtime/last-played merges never lower local values (1.18) |
| RetroArch netplay browser | done | Tools > Netplay lobby and the Big Box menu list RetroArch's public lobby through a cached backend proxy; no account is required (1.18) |
| OBS recording attach | done | Latest OBS recording auto-attaches on session close; manual attach remains available |
| Local-first library synchronization | done | Mounted-folder statistics sync remains available; opt-in causal catalog sync adds validated events, conflict review, tombstones, and recovery while unsafe legacy routes fail closed before mutation. No vendor cloud account is involved (ADRs 0038–0039) |
| Custom fields and bulk metadata wizard | done | Define custom fields in Settings, edit per game, and bulk update selected games |
| ESRB ratings filter and metadata | done | ESRB from LaunchBox database imports, sidebar filter, list view column, and bulk edit |
| List view and library columns | done | Grid/list toggle with sortable list columns including ESRB and progress |
| Drag-and-drop import wizard | done | Drop zone prompts for folder path with multi-emulator install chooser |
| Platform categories | done | Sidebar category navigation groups platforms by family |
| ROM version ranking on import | done | Duplicate ROM groups rank USA/world releases and skip betas on import |
| Steam trailer and GOG media download | done | Detail pane downloads Steam trailers and Heroic GOG artwork automatically |
| RetroAchievements 7z scanning and rich profile | done | ZIP and 7z ROM hashing, M3U/CHD/RVZ/WiiWare WAD matching, plus beaten/mastered stats in the achievement pane |
| Big Box hybrid scoped search | done | Hybrid mode exposes platform-scoped search while browsing |
| Attract mode and startup video | done | Separate attract delay, optional Big Box startup video, and screensaver launch |
| Bundled media packs (free) | done | Platform logos, controller prompts, and badge packs apply without a subscription |
| Localization | done | Locale catalogs and translated `data-i18n`/`t()` surfaces cover English, Spanish, German, French, and Portuguese; some operational/browser fallback labels remain English |
| Big Box shutdown apps on mode switch | done | Configurable commands run when leaving Big Box or shutting down, not when entering |
| Xbox 360 and loose arcade import | done | default.xex folder scan and Hypseus/Singe loose file import |
| Vita3K title resolution | done | Title IDs resolve to readable game names on import |
| Advanced search syntax | done | Field terms such as `platform:PC`, quoted values, status terms, and negative terms filter the live grid |
| Context actions and multi-selection | done | Right-click actions plus Ctrl/Shift range selection expose launch, favorite, progress, playlist, edit, and remove actions |
| Configurable status badges | done | Settings controls favorite, install, media, save, progress, storefront, achievement, rating, and hardware badges |
| Collection and related details | done | Platform, category, and playlist detail panes show stats, quick actions, rich related-game reasons, and artwork galleries |
| Per-game launch profile overrides | done | A game can select an installed emulator profile without changing the platform default |
| Persistent play queue | done | Queue controls add, remove, advance, reorder, and resolve missing games |
| Game tags and tag filtering | done | Tags normalize, count, filter, and bulk-edit through the Web UI |
| Notification Center | done | Persistent deduplicated notifications expose unread state and read/clear controls |
| Signed webhook automation | done | Event subscriptions, HTTPS validation, bounded retries, test delivery, and secret redaction work locally |
| Edit Game modal next/previous navigation | done | Previous and Next navigation controls in Game Edit modal rapidly cycle through active filtered library |
| Platform-scoped media cleanup | done | Scoped duplicate media detection and cleanup for single platforms or entire library |
| Reset play statistics | done | Context menu and bulk edit actions reset play count, play time, and last played date |
| Smart capability playlist rules | done | Filter presets and playlists filter by save files, RetroAchievements, and missing media status |
| Desktop random game shortcut | done | Ctrl+Alt+Q and Ctrl+Alt+R select and focus a random game in the desktop grid or list |
| Acronym search matching | done | Search queries match game title initials and acronyms (e.g. oot, mgs, sotn, ff) |
| Dynamic launch variables | done | Template expansion for {ImagePath}, {dir}, {file}, {stem}, {Platform}, {EmulatorDir}, and {DataDir} |
| Window resolution CLI options | done | --fullscreen-width, --fullscreen-height, and --resolution flags control viewport sizing |
| Proton and Wine prefix manager | done | Discover Proton runtimes, custom wine prefixes, and manage Windows runner profiles |
| Faugus launcher scan and import | done | Discover UMU configs and wine prefixes, and import Faugus games |
| Eden Nintendo Switch emulator | done | YAML emulator definition and profile support for Eden Switch emulator |
| Canonical identity deduplication | done | Cross-storefront canonical identification and deduplication |
| Keyboard and gamepad library navigation | done | Grid and list navigation with arrows/Home/End/Page, favorite, clear, and a configurable controller map (ADR 0021) |
| Hash routing | done | Refresh and shared links restore platform/playlist/preset/query/selection/sort (ADR 0021) |
| ScreenScraper per-ROM-hash scraping | done | Metadata and media scraping with credentials in ~/.env, 1 req/s throttle, 30-day cache (ADR 0022) |
| Custom gamescope presets | done | User-defined presets with per-game override, completing ADR 0016 |
| Library export | done | JSON/CSV export with platform/playlist scopes and automatic rotation (ADR 0023) |
| ARM64 (aarch64) AppImage | done | Release-gated aarch64 artifact alongside x86_64 with architecture-aware self-update (ADR 0024) |
| Adaptive cover theming (Mood Match) | done | Selecting a game tints accents from its cover palette via --mood-* tokens; off by default (1.9.0, ADR 0026) |
| Play assistant ("What should I play?") | done | Scored recommendations by time, mood, familiarity, and players via POST /api/v2/library/pick (1.9.0, ADR 0028) |
| Library relationship graph | done | Pan/zoomable Constellation canvas of series/developer/genre/co-play edges via GET /api/v2/library/constellation (1.9.0, ADR 0027) |
| Year-in-review report and session timeline | done | Printable Wrapped aggregates via GET /api/v2/insights/wrapped plus a History Timeline tab (1.9.0, ADR 0029) |
| Mastery completionist dashboard | done | Per-platform/decade progress bars with RetroAchievements cache columns via GET /api/v2/insights/mastery (1.9.0, ADR 0030) |
| Big Box party mode (Game Night) | done | Couch-multiplayer queue builder, spinning wheel, up-next strip, gamepad/keyboard control, persistent rounds (1.9.0, ADR 0031) |
| LaunchBox XML library migration | done | Direct **Add games → Import from LaunchBox** and `Ctrl/Cmd+K` (`>`) entry points, 50-row paginated review, and compact token-verified `POST /api/v2/import/launchbox/preview` and `/apply` supporting plans larger than 64 KiB with stale-plan protection (1.9.0, 3.2.0, ADR 0033, ADR 0040) |
| Big Box video snaps | done | Stage mode shows looping gameplay videos with debounce, BGM duck, reduced-motion support (1.9.0, ADR 0034) |
| Full library catalog sync | done | Opt-in causal catalog transport records validated events, tombstones, outbox acknowledgements, recovery snapshots, and independently selectable conflicts; legacy routes fail closed before mutation. Launch paths, commands, credentials, and media remain local (ADRs 0038–0039) |
| Manual/shelf entries | done | Create, edit, filter, export, and explicit conversion for games without local files through the `/api/v2/library/manual-entry*` routes (1.10.0, ADR 0036) |
| Quick Resume and Moments | done | Verified native Rust capture/load loop for RetroArch (isolated `--appendconfig`, unsafe legacy `-s` refused) and MAME (clean boot vs explicit slot load, nested `**/*.sta`), pinned Moment checkpoints exempt from eviction, session recaps with privacy parity, and a per-game Moments timeline; non-certified emulators and native PC games never silently claim checkpoint support (1.11.0, 3.2.0) |
| Library Time Machine | done | Journal-backed event history supports bounded timeline, as-of inspection, and safe revert previews (1.11.0, ADR 0044) |
| Backlog Radio and natural query | done | Habit-aware backlog recommendations, explainable query chips, and the Ctrl/Cmd-K command palette are local and deterministic (1.11.0, ADR 0043, ADR 0045) |
| Arcade Room and Museum mode | done | Controller-friendly platform room, museum facts, reduced-motion rendering, and optional local kiosk convenience boundary (1.11.0) |
| Household challenges and leaderboard | partial | Opt-in local records converge through the sync folder; no accounts or hosted multiplayer service (1.11.0) |
| Record That clips and reels | done | Replay-buffer or fail-safe screenshot capture plus bounded, deterministic highlight reels (1.11.0) |
| Steam Bridge shortcuts | done | Preview/apply/remove `shortcuts.vdf` entries and launch an OpenBox game with `openbox --play <id>` (1.11.0) |
| ES-DE gamelist import | done | Direct **Add games → Import from ES-DE** and `Ctrl/Cmd+K` (`>`) entry points, 50-row paginated review, and compact token-verified `gamelist.xml` preview/apply supporting plans larger than 64 KiB with stale-plan and source-digest protection (1.11.0, 3.2.0) |
| Smart collections | done | Named Backlog Radio queries persist as live sidebar shelves evaluated at read time via `GET/POST /api/v2/collections` and `POST /api/v2/collections/delete` (1.12.0, ADR 0047) |
| Per-game Game Story | done | Detail-pane Story tab narrates added/first-played/milestone/moment history via `GET /api/v2/story` (1.12.0, ADR 0047) |
| Per-game launch environment and confirm | done | `launch_env` KEY=value overrides merge over the launch environment and `launch_confirm` asks before preflight, per game (1.12.0, ADR 0047) |
| Scheduled library backups | done | Opt-in weekly automatic backups with retention and a last-run line via `auto_backup_due()` (1.12.0, ADR 0047) |
| Library health score | done | A 0–100 score across five weighted dimensions (file integrity, duplicates, artwork, metadata, launch readiness) with a "Fix all" queue (dry-run preview first, every fix undoable), a Big Box health tile, and a scheduled rescan (1.14.0, ADR 0053) |
| Artwork Doctor | done | Bulk SteamGridDB artwork hygiene report with safe fix/undo helpers via `parity_artwork_hygiene.py` (1.14.0) |
| Missing-file repair wizard | done | Missing-path reports become fixable: relink games and media after a move, with candidate matching and review before apply (1.14.0, ADR 0051) |
| Duplicate game-record merge | done | Duplicate detection with reviewable merge plans that consolidate duplicate game records (1.14.0, ADR 0051) |
| Game DNA offline search | done | Title \| Smart toggle on the search box; Smart mode runs BM25 plus a curated 151-concept lexicon (English, German, Spanish, French, Portuguese) with "why" explanation chips and "More like this", fully offline (1.14.0, ADR 0052) |
| Backlog management | done | Every game carries a personal backlog layer: `progress:unplayed`, `my 4 stars`, `unrated by me` in smart queries; personal `user_rating` star widgets, "My rating" sort/bulk field, manual playtime logs, and dated notes through `/api/v2/library/playtime/*`, `/api/v2/library/notes/*`, `/api/v2/library/progress/set`, and `/api/v2/library/rating/set` (1.14.0, ADRs 0054, 0058) |
| Effortless metadata auto-scrape | done | One post-import `POST /api/v2/metadata/auto-scrape` queues a match pass and a media pass; all providers off by default, each opt-in through `GET`/`POST /api/v2/metadata/scrape-settings` and configurable in the Setup Center Options step (1.14.0) |
| ScreenScraper ROM-hash confidence | done | Independent MD5-only and CRC32-only matches must agree on the same ScreenScraper id before auto-apply; `POST /api/v2/screenscraper/match` accepts `apply_confident` for bulk runs, weaker evidence stays review-only (1.14.0, ADR 0059) |
| Thumbnail chooser | done | Every LaunchBox, SteamGridDB, and ScreenScraper result offers a Thumbnails button opening a chooser grouped by media kind; picking one applies exactly that image via `media_urls` (server-validated against provider candidates), and `GET /api/v2/metadata/media-candidates` lists LaunchBox candidates (1.14.0) |
| Story PNG export | done | The per-game Story card exports a PNG rendered client-side on a canvas; no new endpoint and no dependency (1.15.0) |
| Time Machine Compare | done | The Time Machine Compare tab picks one date or two and diffs the library read-only via `GET /api/v2/library/time-machine/compare` (`after=`, optional `before=`/`fields=`/`limit=`), listing added, removed, and per-field changed games with true totals even when the page truncates and warning when the start date predates the kept history (1.15.0) |
| Signed emulator-definition updates | done | A verified community definition pack installs into the per-user data directory and shadows the bundled set without overwriting it, verified against the release Ed25519 key via `updates.verify_artifact`; `GET /api/v2/emulators/defs/status`, `GET`/`POST /api/v2/emulators/defs/update`, and `POST /api/v2/emulators/defs/rollback` install, update, and roll back, local edits always win, and a signature failure raises a security notification (1.15.0, ADR 0061) |
| Emulator definitions panel | done | Tools > Emulators checks for, installs, and rolls back the signed community pack, lists locally edited definitions that are never overwritten, and states plainly when no pack has been published; `scripts/build_defs_pack.py` builds the byte-deterministic archive and index (1.15.0, ADR 0061) |
| High Contrast stock theme | done | A sixth stock theme redeclares every `:root` token with a maximum-contrast palette (21:1 body text, AAA foregrounds), proving the token contract holds end to end; every theme is checked by a contrast matrix (1.15.0) |
| Motion and reduced-motion contract | done | Every duration and easing is a motion token and one block zeroes them so reduced motion cannot regress by omission; dialogs play an exit, the toast is a single top-layer queue, and a live theme switch cross-fades (1.15.0, ADR 0063) |
| Settings > About | done | Reports version, platform, data folder, and whether OpenBox is in its native window or a browser tab, from the capabilities response (which gained `version`, `platform`, and `data_dir`) (1.15.0) |
| Launch Readiness | done | `POST /api/v2/launch/audit/scan` runs the Launch Doctor over every game in a cancellable job; `GET /api/v2/launch/audit` serves ready/warning/blocked totals, one row per root cause, and paginated member lists. Same check codes as the single-game Doctor; `flatpak` probes cached per app id (1.16.0) |
| Readiness badges on the grid | done | After a Launch Audit, games it found blocked or needing attention show a badge; the badges are withheld when the audit no longer matches the library (1.16.1, `GET /api/v2/launch/audit/status`). The scheduled health rescan also refreshes the audit |
| RetroArch under Flatpak | done | Cores load from the sandbox's cores directory, which the Doctor checks; a native launch keeps the system path (1.16.1, ADR 0067) |
| Flatpak folder access | done | The Launch Doctor offers Grant access when a Flatpak emulator cannot read a game's folder: read-only, after confirmation, with Remove access to undo it for the session (1.16.1, `POST /api/v2/launch/grant` and `/grant/undo`, ADR 0069) |
| Launch readiness group fixes and scoped relink | done | One Grant access or Install button covers a group that shares the fix; Find moved files opens the repair wizard limited to a missing-file group's games (1.16.1, ADR 0072) |
| Per-game RetroArch core | done | Choose core lists the installed cores and sets the core one game launches with; Use the default core restores the definition's (1.16.1, ADR 0072, ADR 0061 addendum) |
| Disc image platform choice | done | A .bin, .cue or .iso file several systems share waits for a platform choice in the import wizard and is not guessed (1.16.1, ADR 0072) |
| Launch check change notice | done | A change in the blocked or warning totals adds one notice to the feed (1.16.1, ADR 0072) |
| Native window first paint | done | Both native hosts paint the active theme's background before the page loads (Windows compiled in CI, not on the release machine; 1.16.1, ADR 0071) |
| Signed definition pack release | partial | The release workflow builds, signs and verifies the emulator-definition pack for each tag; the first signed pack needs a tagged CI run with the release key (1.16.1, ADR 0061 addendum) |
| System coverage: Genesis, Master System, Game Gear, Sega CD, PC Engine, Neo Geo Pocket, Atari 2600/7800/Lynx/Jaguar, WonderSwan, Virtual Boy, C64, MSX, Amiga, Dreamcast, 3DS, MS-DOS | done | Definitions for each (RetroArch cores by buildbot name; Flycast, Azahar and DOSBox Staging by Flathub id). Installing them still needs the emulator (1.16.1) |
| Restore Preview | done | Selecting a backup shows what the restore would remove, bring back, and overwrite (per-field), with true totals and a settings line; the restore button exists only after a successful diff (1.16.0) |
| Native Windows storefront imports | done | GOG Galaxy, EA app, and Ubisoft Connect games installed on Windows are discovered read-only from the registry and launcher manifests, merged by a stable provider id, and launched directly or through the launcher's URI (1.17.0, ADR 0073) |
| Game Night decks | done | A named deck stores players, minutes, and a filter query; building returns an 8-character seed, and the same seed and library reproduce the same draw (1.17.0, ADR 0074) |
| Price paid and cost per hour | done | A game records price paid and currency; Play Insights shows totals per currency and cost per hour for played, priced games; no conversion is performed (1.17.0, ADR 0075) |
| Translated server notices | done | Cloud sync, launch-check, definition, and webhook notices carry translation keys and parameters and render in all five locales, with the stored English text as fallback (1.17.0, ADR 0076) |
| Big Box pointer, wheel, trackball, and spinner navigation | done | Pointer drag, wheel ticks, and Shift+wheel page turns move the Big Box selection with configurable spinner sensitivity and wheel speed; a drag suppresses the synthetic click that would launch a game, and Back-hold opens the menu |
| Big Box battery and display filters | done | The battery indicator reads the Linux sysfs battery through `GET /api/v2/native/battery` and falls back to the browser battery API; platforms, categories, and playlists can be hidden from Big Box |
| Remappable keyboard and controller input | done | Settings > Controller records keyboard shortcuts, clears controller buttons, warns when a D-pad button is reused, and asks before swapping a duplicate assignment; the same mappings drive the desktop and Big Box |
| Filter exclusions and richer smart rules | done | Platform, category, source, and smart filters cycle include → exclude → clear; presets and playlists accept source, achievement-source, region, `contains_any`/`not_contains_any`, and exclusion rules; exclusions survive refresh in the hash route |
| Configurable progress whitelist | done | Progress automation and the game editor use the enabled labels from Settings; the API rejects labels outside the whitelist |
| Sidebar section ordering | done | Settings can reorder search, view, filters, platforms, playlists, and Explorer, and hide Explorer like the other sections; legacy section ids are preserved on save |
| Discovery achievements shelf | done | The Discovery Center lists games with RetroAchievements or provider achievement totals, sorted by completion percentage then title |
| Platform rename and delete | done | Renaming migrates games, profiles, playlists, settings, and opt-in platform media; deleting requires the platform name and moves games to Trash (1.18.0) |
| Storefront missing and repair | done | Steam imports record install-folder presence, show Missing instead of a play button, and hand Install/Verify to Steam (1.18.0) |
| Per-provider integration tokens | done | Five optional providers store tokens locally; the settings API returns only masked values (1.18.0) |
| Save manifests and selective restore | done | Backups carry file hashes and metadata; a version-history dialog previews every older backup, restore previews contents, supports dry run, and restores selected files (1.18.0) |
| Bulk find and replace | done | Literal preview-and-apply over one metadata field for selected games (1.18.0) |
| Controller types and per-platform emulator overrides | done | Controller types are user-defined; platforms can override adapter, RetroArch core, and extra arguments (1.18.0) |
| Tray recent games | done | Linux, Windows, and macOS tray menus launch one of the eight most recent games (1.18.0; macOS from 1.19.0) |
| Save Vault save-file snapshots | done | Indexed, SHA-256-verified save snapshots (manual, native on-close, scheduled) with symlink/traversal checks, shared-root auto exclusion, `pre-restore` safety snapshots, per-game serialization (`409 SAVE_OPERATION_IN_PROGRESS`), hash pre-checks, honest partial-restore reporting (`counts.error > 0`, bounded >64 KiB truncation), dry-run diff preview, and self-healing `index.json` via `/api/v2/saves/vault*` (3.0.0, 3.2.0, ADR 0109) |
| Achievement Trail offline analytics | done | Signature-keyed `cache/trail.json` computes 8-week ISO velocity, confidence-rated ETAs, streaks, 100-pt milestones, and cheapest-first next-up queues offline from `cache/retroachievements/` with cancellable refresh jobs via `/api/v2/ra/trail*` (3.0.0, ADR 0110) |
| Deal Radar (opt-in price watch) | done | Off by default (`deals_enabled=false`); opt-in watchlist & manual entries with `https://store.steampowered.com` request+redirect allowlist and durable `last_notified_price_cents` drop alerts via `/api/v2/deals*` (3.0.0, ADR 0111) |
| Player's Log (Time Capsules & Milestones) | done | Server-redacted `time_capsules` unlocking once at local midnight and 9 deterministic milestone kinds with offline 1200×630 PNG export via `/api/v2/capsules*` and `/api/v2/insights/milestones` (3.0.0, ADR 0112) |
| Backlog Itinerary multi-week planner | done | Capacity-bounded weekly backlog schedules (`quick-wins`, `comeback`, `raided`) using IGDB (concurrency-2 job), own-history medians (`>=3` samples), and labeled defaults refined by RA% via `/api/v2/itinerary*` (3.0.0, ADR 0113) |

All LaunchBox Premium-equivalent workflows above are included in OpenBox without a subscription. OpenBox sets `premium_features_free: true` in settings and ships bundled media packs without a license gate.

## Windows channel (x86_64 and ARM64)

Since [ADR 0048](adr/0048-windows-port.md) the same source tree, the same tests, and
the same gates run on Windows. These rows record what is true on that channel
specifically; the matrix above is Linux behavior. `partial` means the Windows
build has a deliberate, documented narrower surface.

| Capability | Status | Acceptance check |
|---|---|---|
| Native window | done | `native/native_host_win.c` (WebView2) renders the same UI in a real window, with remembered geometry, tray/minimize-to-tray, `openbox://` deeplinks, and one instance per data directory via a named pipe (1.13.0) |
| Portable install and verified update | done | `scripts/install.ps1` verifies the release key anchor, the SHA-256 sidecar, and the Ed25519 signature before extracting to `%LOCALAPPDATA%\OpenBox\share\openbox`, keeps `share\openbox.previous`, and registers Start Menu plus the `openbox://` handler; the in-app updater refuses to replace anything that is not an installed copy (1.13.0) |
| Compiled host without a toolchain | done | The release job builds, attests, and signs `native_host.exe` into the zip and publishes it standalone as `OpenBox-x86_64-windows-native-host.exe`; a source checkout can save it beside `web_app.py` and get the native window with no MSVC or WebView2 SDK (1.13.0) |
| Launcher ladder | done | `openbox.cmd` / `openbox.ps1` / `openbox-native.ps1` mirror the shell scripts: native host, else browser app window, else a plain tab; `openbox --web` forces the browser (1.13.0) |
| Emulator detection and launch | done | Every bundled definition carries `native_exe_windows`, enforced by `scripts/check_emulator_defs.py`, so adapter prefix detection, resume state, and Launch Doctor work with Windows builds (1.13.0, ADR 0060) |
| Library data location | done | `%LOCALAPPDATA%\openbox-game-launcher`; `OPENBOX_DATA_DIR` overrides everything and stored relative references keep POSIX separators so a library moves between platforms (1.13.0) |
| Reliability catalog | done | Windows-specific failure modes are catalogued in `docs/reliability.md` with the same Tested/Manual discipline as the shared rows (1.15, ADR 0062) |
| Windows uninstall | done | `scripts/uninstall.ps1` removes exactly what `install.ps1` creates — the install tree and its `share\openbox.previous` rollback copy, the user PATH entry, the Start Menu shortcut, and the `openbox://` registration — and never touches the library or settings in the data folder; `-WhatIf` previews it (1.15.0, ADR 0062) |
| Native storefront imports | done | GOG Galaxy, EA app, and Ubisoft Connect games installed on Windows import from the registry and launcher manifests, with provider ids for re-import matching (1.17.0, ADR 0073) |
| Epic and Heroic imports | done | Heroic ships on Windows, so its Epic, GOG, and Amazon entries import and open the same way they do on Linux (1.19.1, ADR 0086) |
| Battery status | done | `/api/v2/native/battery` reads `GetSystemPowerStatus`: a desktop reports no battery, a laptop reports percentage and charging state, and the reading is cached for 30 seconds (1.19.1) |
| Lutris and Faugus imports | not applicable | Both launchers are Linux-only; their import sources are hidden on Windows, while Epic and Heroic still import through Heroic (1.19.1, ADR 0086) |
| Wine/Proton prefix manager | not applicable | Wine management is a Linux surface; the panel is hidden on Windows and `/api/v2/wine/*` reports `available: false` (1.19.1, ADR 0086) |
| AppImage / Flatpak packaging | not applicable | Linux-only channels; the Windows artifact is the signed portable zip (ADR 0013) |
| gamescope / Steam Game Mode presets | not applicable | Linux-only; the gamescope preset, MangoHud, and handheld-performance controls are hidden on Windows, a stored preset is ignored at launch, and `--game-mode` exits with the Linux-only message (1.19.1, ADR 0086) |
| XDG desktop entry | not applicable | Replaced by the Start Menu shortcut and `HKCU` protocol registration |
| Flathub emulator management | not applicable | Flathub is a Linux store; Windows emulators are installed by the user, the install and folder-grant controls are hidden, and the grant route refuses the request (1.19.1, ADR 0086) |
| ARM64 Windows build | done | The `windows-11-arm` release lane publishes `OpenBox-arm64-windows.zip` and `OpenBox-arm64-windows-native-host.exe`, signed and attested like x86_64; the installer and updater select by CPU (2.0.0, ADR 0095). Linux also ships an aarch64 AppImage (ADR 0024) |
| Cross-platform launch-command round-trip | partial | Stored commands use platform quoting rules (`shlex` on POSIX, MSVCRT on Windows), so a command written on one platform may not round-trip byte-for-byte to the other. Documented limitation, not a bug (ADR 0048) |


## macOS channel (macOS 11+, arm64 and x86_64)

Since [ADR 0085](adr/0085-macos-support.md) the same source tree, tests, and
gates run on macOS. These rows record what is true on that channel
specifically; the matrix above is Linux behavior.

| Capability | Status | Acceptance check |
|---|---|---|
| Native window | done | `native/native_host_mac.m` (WKWebView) renders the same UI in a real window, with remembered geometry, `NSStatusItem` tray/minimize-to-tray, `openbox://` deeplinks, and one instance per data directory via an `AF_UNIX` socket with the 104-byte `sun_path` limit checked before binding (1.19.0) |
| Universal install and verified update | done | `OpenBox-macos.zip` carries arm64 and x86_64 hosts and the universal `openbox-server`; `scripts/install-macos.sh` verifies the release key anchor, SHA-256 sidecar, and Ed25519 signature before installing `OpenBox.app`; the in-app updater swaps the bundle after the server exits and keeps `OpenBox.app.previous` (1.19.0) |
| No-install app | done | The 3.0 bundle ships the universal Rust `openbox-server` and the WKWebView host with zero bundled CPython, so the app runs without Python installed. `scripts/install-macos.sh` needs `python3` 3.11+ to verify the release (1.19.0; zero-CPython bundle ADR 0115) |
| Emulator detection and launch | done | Every bundled definition carries `native_exe_macos`; an app bundle resolves through `Contents/Info.plist`, and an explicit empty value means "no verified macOS build" and is reported as not installed (1.19.0) |
| Library data location | done | `~/Library/Application Support/openbox-game-launcher`; `OPENBOX_DATA_DIR` overrides everything, and stored references keep POSIX separators so a library moves between platforms (1.19.0) |
| macOS saves | done | Save discovery covers Steam Cloud plus the documented macOS folders for PPSSPP, RPCS3, Dolphin, and RetroArch (1.19.0) |
| Notarization | missing | The bundle is ad-hoc signed in 2.0; the first launch needs System Settings > Privacy & Security > Open Anyway. Notarization ships when Developer ID secrets are available; the machinery (entitlements, `notarytool`, stapling) is in the tree (1.19.0, ADR 0085; decision ADR 0094). The release signature is verified by the installer and updater |
| AppImage / Flatpak packaging | not applicable | Linux-only channels; the macOS artifact is the signed universal zip (ADR 0013) |
| gamescope / Steam Game Mode presets | not applicable | Linux-only; the preset, MangoHud, and handheld-performance controls are hidden on macOS and `openbox-server --game-mode` exits with a clear message (1.19.0, capability-gated by ADR 0086) |
| Wine/Proton prefix manager | not applicable | Wine management is a Linux surface; the panel is hidden on macOS and `/api/v2/wine/*` reports `available: false` (1.19.1, ADR 0086) |
| Flathub emulator management | not applicable | Flathub is a Linux store; macOS emulators are installed by the user, and the install and folder-grant controls are hidden (1.19.1, ADR 0086) |
| Plugin sandbox | not applicable | macOS has no bubblewrap; the documented no-bwrap rule applies |


## Intentionally not replicated on Linux

These LaunchBox features have no practical Linux equivalent and are documented rather than emulated:

| LaunchBox feature | OpenBox decision |
|---|---|
| Windows shell replacement | Not applicable on Linux desktop environments |
| LEDBlinky / cabinet LED control | Use external Linux arcade I/O tools instead |
| Teknoparrot arcade launcher | Use Lutris/Wine launch profiles for supported titles |
| Native Xbox PC package scanning | Use Heroic/Lutris/Xbox Cloud entries instead |
| Bundled proprietary media packs | Replaced by free bundled media packs in OpenBox |
| LaunchBox Premium account cloud library | Replaced by OpenBox's own mounted-folder sync plus local backups (no LaunchBox account involved; "cloud sync" rows above mean your folder, not their service) |
| LaunchBox online theme storefront | Replaced by local CSS theme import and open-folder workflow |
| Unbroken account sign-in, vendor cloud stats, online MAME leaderboards, media-store likes | No vendor account. Local library sync, local high-score tables, and the household leaderboard are the equivalents |
| XAML marquee screens, wall-view templates, theme option files, theme demos | OpenBox themes are CSS token overrides. Theme music and navigation sounds cover the sidecar-audio part; marquee and wall templates have no matching surface |
| Android export, 32-bit builds, Windows .NET runtime changes | No Android target. x86_64/aarch64 Linux, x86_64/ARM64 Windows, and universal macOS are the supported channels |
| Paid trial, Beta Spotlight, saved-theme trial behavior | No paywall or beta channel. What's New covers release notes |
| Keyboard automation that injects keystrokes into emulators | Windows input injection. Use launch arguments, environment variables, and emulator configuration instead |
| Scraping Steam media for non-Steam Windows games | Requires a Steam app id. SteamGridDB covers artwork for non-Steam games |
| Automatic MAME version downloads | Flathub and the AppImage are the supported channels; a custom emulator profile can point at any local MAME build |
| RetroArch online lobby as a hosted service | OpenBox only browses RetroArch's public lobby and copies a room address; it does not host or launch rooms |
