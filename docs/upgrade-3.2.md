# Upgrading to OpenBox 3.2

OpenBox 3.2 ("Pick Up & Play") keeps library schema 7, sessions mirror format 1, backup format 2, sync format 3, plugin API 2, and `/api/v2`. Upgrading from OpenBox 3.1, 3.0, 2.1, or 2.0 is a drop-in install with **zero migration and zero re-scraping**.

Coming from OpenBox 1.19 (schema 6) or earlier? Read [`docs/upgrade-3.0.md`](upgrade-3.0.md) first: schema 6 still requires `openbox --migrate-library`, and schema 1 through 5 must be opened once on OpenBox 2.1 before upgrading to 3.x.

## Before you upgrade

- **Test on a disposable copy if you rely on custom emulator profiles or large saves:** Copy your data directory (and keep a separate copy of live save roots, `resume_states/`, and `save-vault/`) if you plan to evaluate 3.2 side by side with 3.1.
- **Check local RetroArch overrides and signed definition packs:** OpenBox 3.2 refuses legacy RetroArch `state.template` / `state.capture` entries containing `-s {state_path}` (which pointed battery SRAM at savestates) before launching (`400`). Bundled `emulator_defs/retroarch-*.yaml` files already use safe `--appendconfig {state_config}`. If you maintain a local override under `<data_dir>/emulator_defs/` or an older installed definition pack, update it or roll back the pack under **Tools → Emulators → Emulator definitions**.
- **Review on-close save settings under Settings → Sessions:** In 3.2, `openbox-server` executes both `save_vault_on_close` and ZIP `backup_on_close` natively on clean session exit. If both switches are enabled, OpenBox writes both formats and consumes disk space twice—leave only the method(s) you want enabled.
- **Check where capture files live:** Quick Resume checkpoints are written under `<data_dir>/resume_states/` and Save Vault snapshots under `<data_dir>/save-vault/`. Both can be toggled off under **Settings → Sessions**.

## Upgrade

1. Quit OpenBox (and confirm no game session is currently active).
2. Install 3.2.1 over 3.2.0, 3.1, 3.0, or 2.x (AppImage, Flatpak, Windows portable zip / `install.ps1`, or macOS `install-macos.sh --replace`).
3. Start OpenBox. `GET /api/v2/version` reports `version` `3.2.1`, `api_version` `2`, `state_schema` `7`, `plugin_api_version` `2`, `backup_format` `2`, and `sync_format` `3`.

## Compatibility and round-trip with 3.1

- **Schema 7 and Continue shelf pins:** Pinned games and bookmark references are stored in `ui_state.continue_shelf` inside `library.json` (schema 7). OpenBox 3.1 preserves `ui_state.continue_shelf` and unrelated fields across a read/write round trip without error; reopening on 3.2 prunes any stale references cleanly on the next pin mutation.
- **Existing Quick Resume states:** Existing `resume_states/` metadata stays readable where valid. OpenBox 3.2 performs no in-place bulk conversion of older state files; invalid, corrupt, or stale states are reported honestly rather than loaded silently.
- **Python source fallback retained (ADR 0118):** Shipped 3.2.1 release packages remain Rust-only (`openbox-server`, zero bundled Python). Source checkouts continue to support `OPENBOX_BACKEND=python` and `scripts/diff_oracle.py` through the 3.2.x cycle while cross-host lifecycle verification completes on Linux, macOS, and Windows.

## What did not change

- Library schema 7 (`library.json` remains canonical) and sessions mirror format 1 (`sessions.json`).
- Backup format 2 (format 1 archives still restore; format 1 writes stay retired).
- Sync format 3, plugin API 2 (v1 stays removed), and `/api/host` channel 2.
- The SQLite read model remains derived; deleting `sqlite_readmodel.db` loses nothing and rebuilds automatically.
- `KNOWN_SETTINGS` stays at 161 keys with no destructive retirements.
- The AppImage glibc floor (`GLIBC_2.35` on Ubuntu 22.04) and GNOME 51 Flatpak runtime.

## Rolling back safely

1. **Roll back the application binary and emulator-definition pack independently:** Reinstall the previous 3.1.0 release artifact (or swap back `OpenBox.app.previous` / `share\openbox.previous`), and separately roll back any installed definition pack via **Tools → Emulators → Emulator definitions → Roll back** if needed.
2. **Never roll live game saves back merely because you downgraded OpenBox:** Downgrading the launcher binary does not require touching your emulator or PC save folders. Leave live save directories, `resume_states/`, and `save-vault/` intact unless you intentionally inspect and restore a specific snapshot.
3. **If you encounter a save or checkpoint integrity issue:** Stop using the affected capture switch under **Settings → Sessions**, keep the existing `save-vault/` safety snapshots and `resume_states/` files untouched for evidence, and file a report using **Settings → Advanced → Copy diagnostic log**.
