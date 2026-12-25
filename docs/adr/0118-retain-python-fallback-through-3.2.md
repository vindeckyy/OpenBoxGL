# ADR 0118: Retain Python Source Fallback and Differential Oracle Through 3.2

Status: Accepted (2026-12-25)
Supersedes: ADR 0115 §6 (3.2.0 Python retirement schedule)

## Context

ADR 0115 migrated OpenBox's backend to the Rust `openbox-server` workspace and
scheduled retiring the migrated Python server modules in `3.2.0` after the
`3.1.0` soak (ADR 0115 §6).

Source verification ahead of `3.2.0` established that end-to-end behavioral
parity between the Rust server and the Python reference implementation had not
yet been demonstrated across session lifecycle and save protection:

- The native Rust launch supervisor waited only on its direct child process
  instead of honoring wrapper, install-folder, and process-name tracking modes.
- The native Rust session finish path did not invoke on-close Save Vault
  snapshots or ZIP save backups, and did not complete the Quick Resume capture
  loop.
- Key session persistence, tracking, privacy, and save-protection tests ran
  only against the Python fallback rather than against the Rust server.

Retiring the Python reference implementation before cross-host parity is proven
would remove the differential oracle (`scripts/diff_oracle.py`) and source-level
rollback path (`OPENBOX_BACKEND=python`) at the exact moment lifecycle behavior
is being hardened.

## Decision

1. **Retain the Python source fallback and differential oracle through 3.2:**
   Keep the Python fallback server (`web_app.py`, `app/`, `handlers/`, `pkg/`,
   `routes/`) and differential test oracle (`scripts/diff_oracle.py`) in the
   source repository for the entire `3.2.x` cycle. Source installs continue to
   support `OPENBOX_BACKEND=python` for side-by-side comparison and regression
   diagnosis.
2. **Keep shipped release artifacts Rust-only:**
   All packaged releases (AppImage, Flatpak, macOS `.app`, Windows installer
   and portable builds) remain Rust-only (`openbox-server`), with no bundled
   Python runtime and no new runtime dependencies.
3. **Require one stable cross-host cycle before any removal decision:**
   Retiring the migrated Python fallback-server modules requires a separate,
   explicit follow-up ADR after **one full stable release cycle** in which the
   cross-platform lifecycle, tracking, Quick Resume, save-on-close, privacy, and
   differential oracle suites pass on all supported desktop hosts (Linux, macOS,
   and Windows).
4. **Clarify module scope (non-fallback Python tooling):**
   Python v2 plugin execution (`app/plugin_runner_v2.py`, running user `.py`
   plugins out-of-process on demand per ADR 0115 §4) and repository, CI, or
   installer verification tooling (`scripts/`, `tests/`) are **not**
   fallback-server modules and remain outside any future fallback-server
   retirement scope.

## Consequences

- `3.2.0` changes to shared HTTP contracts and persistence rules continue to be
  verified against both backends via `scripts/diff_oracle.py` and the ADR 0060
  ratchets.
- Source checkouts keep `make check` and `make rust-check` green side by side.
- End users installing `3.2.0` packages experience zero runtime dependency
  changes; the Rust binary remains the sole packaged backend.
- A future retirement ADR must cite passing cross-host lifecycle evidence on
  Linux, macOS, and Windows across a full stable cycle before removing the
  fallback server modules.
