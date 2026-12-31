# Documentation

The user-facing documentation site is a separate repository: `openboxgl.github.io` (Next.js static export, deployed to GitHub Pages at https://openboxgl.github.io). The marketing home page lives in `app/page.tsx` with its section components in `components/`, and user documentation lives under `content/docs/`.

The files under this `docs/` folder are engineering, process, and release documents that accompany the repo:

## Reference

- `reliability.md` — edge case catalog of failure modes and expected behavior
- `native-host-contract.md` — contract between the page and the native hosts (WebKitGTK on Linux, WebView2 on Windows, WKWebView on macOS)
- `PARITY.md` — feature parity tracker against LaunchBox
- `api-v2.md` — v2 REST API reference, generated from `routes.py` and `routes/registry.py`; regenerate with `python3 scripts/gen_api_docs.py`, do not edit by hand
- `openapi.json` — the machine-readable public API contract (paths, problem-detail errors, and typed schemas), generated and checked by `scripts/check_openapi.py`
- `plugin-api.md` — plugin API v1 reference: manifest, hooks, sandbox, trust, catalog (frozen per ADR 0050)
- `plugin-api-v2.md` — plugin API v2 reference: manifest fields, the JSON Lines runner, versioned host services, and how to port a v1 plugin (ADR 0092)
- `state-format.md` — the library state format, its envelope, migration, and rollback rules
- `portable-library.md` — portable paths: what moves, the move flow, and the integrity check
- `backups.md` — backup formats, the restore report, and which archive restores where
- `api-deprecations.md` — the deprecation ledger: what is retired, when, and in which version
- `flathub-checklist.md` — Flatpak submission readiness and the steps that stay with the maintainer
- `upgrade-2.0.md` — what changes for a user upgrading from 1.19, and how to roll back
- `upgrade-2.1.md` — what changes for a user upgrading from 2.0, the API migration table, and the backup-format window
- `upgrade-3.0.md` — what changes for a user upgrading from 2.1: schema 6 is explicit, plugin API v1 is gone, and Python 3.11 is the floor
- `upgrade-3.2.md` — drop-in upgrade from 3.1/3.0/2.x, Continue shelf 3.1 round-trip compatibility, ADR 0118 Python fallback retention, and independent binary/pack rollback without touching live saves
- `development/REPRODUCIBILITY.md` — the reproducible-build report for the macOS bundle
- `development/SETTINGS-AUDIT.md` — the settings retirement audit for 2.0
- `development/` — development conventions: `DESIGN.md` (design system: colors, typography, components), `HANDLER_CONVENTIONS.md`, `PERF.md` (performance budgets and measurements)
- `adr/` — Architectural Decision Records (ADR 0001 through 0118) covering native host, repository layout, parity shims, theme tokens, cache hierarchy, gate completion, lock ordering, state decomposition, namespace migration, setup preview, durable operations, emulator registry, artifact gates, SQLite read model, i18n system, gamescope presets, controller settings UI, BIOS SHA1 drift detection, backup diff API, smart collection chips, hash routing, ScreenScraper, library export, aarch64 artifacts, changed-line coverage, mood-match theming, library constellation, picker, wrapped timeline, mastery map, game night, SQLite read-model graduation, LaunchBox XML migration, Big Box video snaps, mounted-folder library sync, manual shelf entries, plugin capabilities and bounded services, managed emulator settings, causal sync safety, reviewable LaunchBox source identity, the docs archive layout, perf-gate warm-up with trimmed p95, the Library Time Machine journal contract, the deterministic query grammar contract, the Every Second Counts local-first surfaces, the Living Library additions (smart collections, Game Story, per-game launch options, scheduled backups, SQLite auto-enable, CSP framing gate), the Windows port, Windows installer rollback, the plugin API freeze, library repair and duplicate-merge contracts, Game DNA search, the library health score, the backlog progress enum, artwork hygiene, the plugin trust model, the plugin events hook, dated-notes migration, ROM-hash match auto-scrape, the feature-regression ratchets, the emulator-definition update channel, the Windows reliability contract, the motion and reduced-motion contract, the changelog-truth contract, Windows native storefront imports, Game Night decks, price paid/cost per hour, translated server notices, the GUI clarity and colour system, the durable media queue, save manifests and selective restore, platform rename and delete, native tray, deeplink, and battery, storefront auto-import policy, macOS support, the platform capability contract, and the state-machine registry.

The 2.0, 2.1, and 3.x records follow: 0087 the 2.0 compatibility policy, 0088 the storage direction, 0089 the
library format v7, 0090 the portable library, 0091 the API v2 and host channel, 0092 the plugin
API v2, 0093 the backup format v2, 0094 macOS notarization, 0095 the Windows ARM64 channel, 0096
Flathub submission readiness, 0097 reproducible builds, 0098 the scale policy, 0099 the
deprecation ledger, 0100 the maintenance and 2.1 plan, 0101 the SQLite read-model rebuild, 0102 the 2.1 compatibility policy, 0103 the API v2-only surface, 0104 the backup write policy, 0105 the Python 3.10 deprecation, 0106 the Flatpak runtime policy, 0107 the state-machine registry, 0108 JSON canonical at 50,000 games, 0109 Save Vault, 0110 Achievement Trail, 0111 Deal Radar, 0112 Player's Log Time Capsules and Milestone Cards, 0113 Backlog Itinerary, 0114 household loans deferred to 2.3, 0115 the Rust backend migration, 0116 the 50,000-game scale graduation, 0117 the repository layout consolidation, and 0118 retaining the Python source fallback and differential oracle through 3.2.

## Gates

`make check` runs the full gate. The feature-regression ratchets (ADR 0060)
can also be run alone with `make ratchets`, and their frozen contracts are
regenerated with `make contracts` after an intentional surface change.

- `scripts/contracts/` — the frozen baselines. Every one is a **ratchet**: a
  surface may grow freely, and may only shrink by moving an entry to a
  `retired` ledger with a reason. Each baseline is itself ratcheted against
  git, so deleting an entry to hide a removal also fails.
- `check_routes_contract.py` — the dispatched HTTP surface: public `/api/v2`,
  `/api/host`, and the app routes. Private unversioned base paths are excluded;
  the retired list records their removal.
- `check_api_contract.py` — the public and host operation contract, with a
  retired ledger and a git reference layer.
- `check_deprecations.py` — every deprecated surface has an owner, a version,
  and a removal, and a removed surface is no longer live.
- `check_plugin_catalog.py` — the pinned remote plugin catalog's SHA-256 matches
  the bundled `plugins/catalog.json`, so online and offline users see the same
  catalog.
- `check_api_paths.py` — no bare unversioned API URL in the frontend; direct
  asset builders must name `/api/v2` or `/api/host`.
- `check_settings_contract.py` — the destructive `KNOWN_SETTINGS` allowlist;
  retiring a user-data key requires a named data-preservation migration.
- `check_emulator_defs.py` — every definition carries `native_exe_windows` (ADR 0048), `native_exe_macos` (ADR 0085), and the other required keys.
- `check_frontend_modules.py` — the ES module graph: no dangling imports, no
  orphaned modules.
- `check_reliability_catalog.py` — every `Tested` row in `reliability.md` names
  a test that exists.
- `check_clock_coupling.py` — no unmarked test pins a calendar date against a
  rolling `*_DAYS` window.


## Release

- `CHANGELOG.md` — versioned history of all notable changes (Keep a Changelog format)
- `RELEASE_NOTES.md` — release notes for the current version
- `flathub-checklist.md` — remaining steps toward Flathub store submission

The current shipped release is **v3.2.1** (patch hardening for **v3.2.0** "Pick Up & Play"), building on the 3.0 architecture recorded in ADR 0115, ADR 0116, ADR 0117, ADR 0118, `upgrade-3.0.md`, and `upgrade-3.2.md`:
JSON stays canonical, schema 6 loads only through `--migrate-library`, plugin
API v1 and `--rollback-library` are removed, the Python floor is 3.11, packaged
releases ship the Rust `openbox-server` with zero bundled Python, and the source
Python fallback and differential oracle remain through 3.2 (ADR 0118).
The formal scale is 50,000 games (ADR 0116).
The planning records below are historical archives.

## Process and policies

- `CONTRIBUTING.md` — development setup, test/gate workflow, coding conventions
- `TRIAGE.md` — issue triage process, severity labels, response targets
- `SUPPORT.md` — supported platforms, Python versions, data locations
- `SECURITY.md` — security policy and vulnerability reporting
- `CODE_OF_CONDUCT.md` — contributor covenant
- `DISCLAIMER.md` — legal disclaimer
- `TRADEMARKS.md` — trademark and naming policy

## Archive

- `archive/` — historical release notes kept for traceability: `release-notes-1.7.2.md`, `release-notes-1.8.0.md`, `release-notes-1.11.0.md`, `release-notes-1.12.x-1.13.x.md`, `release-notes-1.14.0.md`, `release-notes-1.15.0.md`, `release-notes-1.16.0.md`, `release-notes-1.16.1.md`, `release-notes-2.0.0.md`, `release-notes-2.1.0.md`, `release-notes-3.0.0.md`, `release-notes-3.1.0.md`, `release-notes-3.2.0.md`, and `v1_contracts.json` (the frozen v1 route list, retired per ADR 0099)

Do not add user-facing markdown here. Edit the docs site repo instead.
