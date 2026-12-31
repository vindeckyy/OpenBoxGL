# OpenBox 3.2.1: Reliability, Parity & Security Hardening

OpenBox 3.2.1 is a drop-in patch release for 3.2.0. It keeps `library.json` (schema 7), `/api/v2`, backup format 2, sync format 3, and plugin API 2 unchanged with zero migration on open.

Full changelog: [CHANGELOG.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/CHANGELOG.md) | Code diff: [v3.2.0...v3.2.1](https://github.com/vindeckyy/OpenBoxGL/compare/v3.2.0...v3.2.1) | Previous notes: [3.2.0 Release Notes](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/archive/release-notes-3.2.0.md) | Upgrade guide: [upgrade-3.2.md](https://github.com/vindeckyy/OpenBoxGL/blob/master/docs/upgrade-3.2.md)

## Highlights

- **Security & containment hardening:** Validated media-path settings on write in Rust, filtered dangerous/secret environment variables from `launch_env`, hardened `plugin_checksum` containment, required explicit drive-qualified local `file://` targets on Windows, added XML general-entity resolution across importers, tightened SSRF/allowlist error handling and Gameyfin redirect cookie handling, and added symlink/escape checks across Save Vault, sync, Flatpak grants, and exports.
- **Rust / Python parity & API consistency:** Aligned streaming `GET /api/v2/library` page payloads, missing-game `GET /api/v2/memories` (`404`), `POST /api/v2/obs/attach` validation, `403`/`429` `UNAUTHORIZED` / `request_id` envelopes and query-stripped RFC 9457 `instance` paths, Constellation node `id` fallback, `library.health_scan` / `metadata.apply` job event types, deterministic artwork deduction ordering, and Launch Audit job projection, progress counts, and missing-default-adapter detection.
- **Workflows, UI & accessibility:** Removed unsupported `media_allow_list` fields from Match Review, sent `choose` on `possible` matches, fixed async `202` job waiting across Setup/Settings/Metadata, fixed `promptInput` calls and manual playlist note editing, resolved dialog focus/Escape/palette/Details popup issues, corrected Harbor Light and Launch Doctor contrast failures, fixed `openSessions` replay and fallback image clips, and cleaned up SSE/theme listeners.
- **Launchers, native hosts & release packaging:** Routed `--bigbox` and `--web` consistently across all 5 launchers, added `-All` to Windows `Get-Command` lookup, fixed Windows single-instance pipe teardown races, fixed the macOS release installer artifact fallback, and stabilized timing-sensitive tests.
- **Download sizes:** Binary sizes for `v3.2.1` are published with the release build artifacts on GitHub Releases (not fabricated ahead of CI packaging).

## Upgrading

Install `3.2.1` over `3.2.0` (or `3.1`/`3.0`/`2.x`). No library migration is required.
