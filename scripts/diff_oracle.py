#!/usr/bin/env python3
"""Differential HTTP and on-disk parity oracle: Python web_app.py vs Rust openbox-server.

Boots both servers against identical cloned OPENBOX_DATA_DIR fixtures, replays
identical HTTP requests (headers, bodies, query strings, error cases, security
guards, retired 410s, Range/ETag/304, 3.2 pins/moments/resume/compact-import/
whole-library-matching/lifecycle flows, and mutating routes), and compares:
  - HTTP status code
  - Security & framing headers (CSP, X-Frame-Options, X-Content-Type-Options, Referrer-Policy)
  - Normalized JSON/problem+json payloads (masking volatile request_id / IDs / timestamps
    while preserving presence vs absence)
  - Resulting on-disk state: library.json, sessions.json, resume_states/<key>/state.json
    + state file bytes, save-vault/index.json + snapshot.json (including launch_id presence)
    + mirrored save bytes, and operations.json terminal job outcomes.

Usage:
  python3 -B scripts/diff_oracle.py --self-test --suite all --verify-disk-state
  python3 -B scripts/diff_oracle.py --rust-bin target/release/openbox-server --suite all --verify-disk-state
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import http.client
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

VOLATILE_KEYS = frozenset({
    "request_id",
    "library_id",
    "job_id",
    "root_job_id",
    "device_id",
    "event_id",
    "written_at",
    "created_at",
    "computed_at",
    "updated_at",
    "started_at",
    "finished_at",
    "started",
    "stopped",
    "generated_at",
    "timestamp",
    "checked_at",
    "journal_compact_checked_at",
    "server_pid",
    "pid",
    "uptime_seconds",
    "launch_id",
    "snapshot_id",
    "capture_id",
    "moment_id",
    "preview_id",
    "captured_at",
    "expires_at",
    "stopped_at",
    "proc_start_time",
    "elapsed_seconds",
    "duration_seconds",
    "last_played",
    "last_auto_backup",
    "last_seen",
    "saved_at",
    "migrated_at",
    "synced_at",
    "seconds",
})

SECURITY_HEADERS = (
    "x-content-type-options",
    "referrer-policy",
    "content-security-policy",
    "x-frame-options",
)

SEED_GAMES = [
    {
        "name": "Quake",
        "platform": "PC",
        "genre": "FPS, Action",
        "year": "1996",
        "developer": "id Software",
        "publisher": "GT Interactive",
        "path": "/bin/true",
        "favorite": True,
        "rating": 5,
        "progress": "Beaten",
        "play_count": 12,
        "playtime_seconds": 5400,
        "last_played": "2026-10-18T20:15:00",
        "tags": ["classic", "shooter"],
    },
    {
        "name": "Chrono Trigger — クロノ・トリガー",
        "platform": "SNES",
        "genre": "RPG",
        "year": "1995",
        "developer": "Square",
        "path": "/bin/true",
        "rating": 5,
        "progress": "Mastered",
        "play_count": 4,
        "playtime_seconds": 18000,
        "tags": ["jrpg", "timetravel"],
    },
    {
        "name": "Hollow Knight",
        "platform": "PC",
        "genre": "Metroidvania",
        "year": "2017",
        "developer": "Team Cherry",
        "path": "/bin/true",
        "progress": "Playing",
        "play_count": 3,
        "playtime_seconds": 7200,
        "steam_app_id": "367520",
    },
]


def _mask_volatile(value: Any) -> Any:
    """Mask volatile values while preserving None / empty vs non-empty presence."""
    if value is None:
        return None
    if value == "":
        return ""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return "<VOLATILE_NUM>"
    return "<VOLATILE>"


def _normalize_vault_entry(entry: Any, data_dir: str) -> Any:
    """Normalize one Save Vault index/list entry or manifest while keeping file hashes & launch_id presence exact."""
    norm = normalize_json(entry, data_dir)
    if not isinstance(norm, dict):
        return norm
    if isinstance(norm.get("id"), str) and norm["id"].startswith("snap-"):
        norm["id"] = "<VOLATILE_SNAP_ID>"
    if isinstance(norm.get("folder"), str) and norm["folder"]:
        norm["folder"] = "<VOLATILE_FOLDER>"
    # Snapshot-level sha256 covers created_at/id/folder; per-file sha256 inside files[] stays exact!
    if isinstance(norm.get("sha256"), str) and len(norm["sha256"]) == 64:
        norm["sha256"] = "<MANIFEST_SHA256>"
    if isinstance(norm.get("files"), list):
        clean_files = []
        for fentry in norm["files"]:
            if isinstance(fentry, dict):
                fcopy = dict(fentry)
                for mk in ("mtime", "mtime_ns"):
                    if mk in fcopy and fcopy[mk] is not None:
                        fcopy[mk] = "<VOLATILE_NUM>"
                clean_files.append(fcopy)
            else:
                clean_files.append(fentry)
        clean_files.sort(key=lambda item: json.dumps(item, sort_keys=True))
        norm["files"] = clean_files
    return norm


def normalize_json(value: Any, data_dir: str = "") -> Any:
    if isinstance(value, str) and data_dir:
        return value.replace(data_dir, "<DATA_DIR>")
    if isinstance(value, dict):
        out = {}
        for k, v in sorted(value.items()):
            if k in VOLATILE_KEYS:
                out[k] = _mask_volatile(v)
            else:
                out[k] = normalize_json(v, data_dir)
        return out
    if isinstance(value, list):
        return [normalize_json(item, data_dir) for item in value]
    return value


class ManagedServer:
    def __init__(self, cmd: list[str], data_dir: Path, label: str):
        self.cmd = cmd
        self.data_dir = data_dir
        self.label = label
        self.proc: subprocess.Popen | None = None
        self.port: int = 0
        self.token: str = ""
        self._log = None

    def start(self) -> None:
        env = dict(os.environ)
        env["OPENBOX_DATA_DIR"] = str(self.data_dir)
        env["OPENBOX_DISABLE_EXTERNAL_OPEN"] = "1"
        env["OPENBOX_SAFE_MODE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        self._log = open(self.data_dir / f"{self.label}.log", "wb")
        self.proc = subprocess.Popen(
            self.cmd,
            cwd=ROOT,
            env=env,
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 30.0
        port_file = self.data_dir / "server.port"
        token_file = self.data_dir / "server.token"
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                break
            if port_file.is_file() and token_file.is_file():
                p_txt = port_file.read_text(encoding="utf-8").strip()
                t_txt = token_file.read_text(encoding="utf-8").strip()
                if p_txt.isdigit() and t_txt:
                    self.port = int(p_txt)
                    self.token = t_txt
                    return
            time.sleep(0.05)
        log_tail = (self.data_dir / f"{self.label}.log").read_text(errors="replace")[-2000:]
        self.stop()
        raise RuntimeError(f"{self.label} failed to start:\n{log_tail}")

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        auth: bool = True,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        req_headers = {"Host": f"127.0.0.1:{self.port}"}
        if auth:
            req_headers["X-OpenBox-Token"] = self.token
        if headers:
            req_headers.update(headers)
        raw_body = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        try:
            conn.request(method, path, body=raw_body, headers=req_headers)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self._log is not None:
            self._log.close()
            self._log = None


def seed_fixtures(fixtures_dir: Path) -> dict[str, Path]:
    """Create shared read-only fixture files so both servers compute identical IDs/digests."""
    fixtures_dir.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "app"))
    from metadata import build_database

    # 1. ROM fixture for Quick Resume status & stale expected_capture_id 409 check
    rom = fixtures_dir / "super_metroid.sfc"
    rom.write_bytes(b"ORACLE-SNES-ROM")

    # 2. Controlled executable that writes a deterministic save into the dir passed as $1
    launcher = fixtures_dir / "write_save.sh"
    launcher.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'mkdir -p "$1"\n'
        'printf "oracle-save-v1\\n" > "$1/slot1.sav"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    launcher.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)

    # 3. LaunchBox XML fixture (valid rows + duplicate + malformed row)
    lb_xml = fixtures_dir / "launchbox_oracle.xml"
    lb_xml.write_text(
        "<LaunchBox>"
        "<Game><ID>lb-ora-1</ID><Title>Super Castlevania IV</Title>"
        "<Platform>Super Nintendo Entertainment System</Platform>"
        "<ApplicationPath>/roms/scv4.sfc</ApplicationPath></Game>"
        "<Game><ID>lb-ora-1</ID><Title>Super Castlevania IV</Title>"
        "<Platform>Super Nintendo Entertainment System</Platform>"
        "<ApplicationPath>/roms/scv4.sfc</ApplicationPath></Game>"
        "<Game><ID>lb-ora-2</ID><Title>EarthBound</Title>"
        "<Platform>Super Nintendo Entertainment System</Platform>"
        "<ApplicationPath>/roms/eb.sfc</ApplicationPath></Game>"
        "<Game><Platform>SNES</Platform></Game>"
        "</LaunchBox>",
        encoding="utf-8",
    )

    # 4. ES-DE gamelist.xml fixture (valid rows + duplicate)
    esde_xml = fixtures_dir / "esde_oracle.xml"
    esde_xml.write_text(
        '<?xml version="1.0"?><gameList>'
        "<game><path>./roms/fzero.sfc</path><name>F-Zero</name><id>es-ora-1</id></game>"
        "<game><path>./roms/fzero.sfc</path><name>F-Zero Dup</name><id>es-ora-1</id></game>"
        "<game><path>./roms/starfox.sfc</path><name>Star Fox</name><id>es-ora-2</id></game>"
        "</gameList>",
        encoding="utf-8",
    )

    # 5. Tiny LaunchBox metadata SQLite DB for scope="library" match preview parity
    meta_zip = fixtures_dir / "metadata_seed.zip"
    meta_xml = (
        "<LaunchBox>"
        "<Game><DatabaseID>1001</DatabaseID><Name>Celeste</Name><Platform>Windows</Platform></Game>"
        "<Game><DatabaseID>1002</DatabaseID><Name>Super Metroid</Name>"
        "<Platform>Super Nintendo Entertainment System</Platform></Game>"
        "</LaunchBox>"
    )
    with zipfile.ZipFile(meta_zip, "w") as archive:
        archive.writestr("Metadata.xml", meta_xml)
    meta_db = fixtures_dir / "launchbox.db"
    build_database(meta_zip, meta_db)

    return {
        "rom": rom,
        "launcher": launcher,
        "lb_xml": lb_xml,
        "esde_xml": esde_xml,
        "meta_db": meta_db,
    }


def seed_data_dir(target: Path, fixtures: dict[str, Path]) -> None:
    target.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "app"))
    from pkg.parity import parity_emulator_defs as defs, parity_resume
    from state_store import JsonStateStore

    saves_dir = target / "oracle_saves"
    saves_dir.mkdir(parents=True, exist_ok=True)
    meta_dir = target / "metadata"
    meta_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(fixtures["meta_db"], meta_dir / "launchbox.db")

    games = copy.deepcopy(SEED_GAMES) + [
        {
            "name": "Celeste",
            "platform": "PC",
            "genre": "Platformer",
            "year": "2018",
            "path": "/bin/true",
            "play_count": 1,
        },
        {
            "name": "Hidden Gem",
            "platform": "PC",
            "genre": "Indie",
            "year": "2020",
            "path": "/bin/true",
            "hidden": True,
        },
        {
            "name": "Super Metroid",
            "platform": "SNES",
            "genre": "Metroidvania",
            "year": "1994",
            "path": str(fixtures["rom"]),
            "emulator_adapter_id": "retroarch-snes",
        },
        {
            "name": "Oracle Lifecycle Game",
            "platform": "PC",
            "genre": "Action",
            "year": "2026",
            "path": str(fixtures["launcher"]),
            "launch": f"{fixtures['launcher']} {saves_dir}",
            "save_paths": [str(saves_dir)],
        },
    ]

    store = JsonStateStore(target / "library.json")
    store.save({
        "games": games,
        "profiles": {},
        "history": [],
        "settings": {
            "theme": "Midnight Circuit",
            "locale": "en",
            "save_management_enabled": True,
            "save_vault_enabled": True,
            "save_vault_on_close": True,
            "track_session_history": True,
            "session_recap_enabled": True,
            # Not due for a week on either server: otherwise the startup
            # maintenance tick stamps last_auto_backup with each server's own
            # clock and every state-bound payload diverges by a second.
            "last_auto_backup": "2999-01-01T00:00:00Z",
        },
        "playlists": [{"id": "pl-1", "name": "Favorites", "game_ids": []}],
    })

    # Plant an identical Quick Resume capture for Super Metroid on both servers
    saved_state = store.load()
    metroid = next(g for g in saved_state["games"] if g["name"] == "Super Metroid")
    adapter = defs._registry()["by_adapter_id"]["retroarch-snes"]
    state_bytes = b"ORACLE-QUICK-RESUME-STATE-V1"
    sdir = parity_resume.state_dir_for(metroid, target)
    gen_rel = "generations/capture-oracle-1.state"
    gen_path = sdir / gen_rel
    gen_path.parent.mkdir(parents=True, exist_ok=True)
    gen_path.write_bytes(state_bytes)
    meta = {
        "schema_version": 2,
        "game_id": metroid["game_id"],
        "adapter_id": "retroarch-snes",
        "emulator_version": parity_resume.emulator_fingerprint(adapter),
        "kind": "retroarch",
        "slot": "",
        "capture_id": "capture-oracle-1",
        "file": gen_rel,
        "sha256": hashlib.sha256(state_bytes).hexdigest(),
        "size": len(state_bytes),
        "captured_at": "2026-09-12T00:00:00",
    }
    (sdir / "state.json").write_text(json.dumps(meta, indent=2, sort_keys=True), encoding="utf-8")


def build_cases(suite: str) -> list[dict[str, Any]]:
    security_cases = [
        {"name": "bad_host_dns_rebind", "method": "GET", "path": "/api/v2/version", "headers": {"Host": "evil.example.com:8080"}},
        {"name": "bad_host_ipv6_rebind", "method": "GET", "path": "/api/v2/version", "headers": {"Host": "[::1]evil"}, "cand_min_status": 403, "json": False},
        {"name": "bad_host_port_rebind", "method": "GET", "path": "/api/v2/version", "headers": {"Host": "localhost:evil"}, "cand_min_status": 403, "json": False},
        {"name": "unauthorized_api", "method": "GET", "path": "/api/v2/library", "auth": False},
        {"name": "retired_v1_410", "method": "GET", "path": "/api/v1/library"},
        {"name": "retired_host_channel_410", "method": "GET", "path": "/api/native/capabilities"},
        {"name": "unversioned_api_410", "method": "GET", "path": "/api/library"},
        {"name": "host_bad_api_version_409", "method": "GET", "path": "/api/host/capabilities", "headers": {"X-OpenBox-API-Version": "99"}},
        {"name": "unknown_route_404", "method": "GET", "path": "/api/v2/does-not-exist"},
        {"name": "public_index_html", "method": "GET", "path": "/", "auth": False, "json": False},
        {"name": "public_static_js", "method": "GET", "path": "/static/app.js", "auth": False, "json": False},
        {"name": "static_range_partial", "method": "GET", "path": "/static/app.js", "auth": False, "headers": {"Range": "bytes=0-15"}, "json": False},
        {"name": "static_range_malformed_400", "method": "GET", "path": "/static/app.js", "auth": False, "headers": {"Range": "bytes=-"}, "cand_min_status": 400, "json": False},
        {"name": "public_locale_en", "method": "GET", "path": "/locales/en.json", "auth": False, "json": False},
        {"name": "static_traversal_404", "method": "GET", "path": "/static/../openbox.py", "auth": False},
        {"name": "locale_backslash_404", "method": "GET", "path": r"/locales/..\library.json", "auth": False},
    ]
    core_cases = [
        {"name": "version", "method": "GET", "path": "/api/v2/version"},
        {"name": "host_capabilities", "method": "GET", "path": "/api/host/capabilities", "headers": {"X-OpenBox-API-Version": "2"}},
        {"name": "jobs_list", "method": "GET", "path": "/api/v2/jobs"},
        {"name": "notifications_get", "method": "GET", "path": "/api/v2/notifications"},
        {"name": "queue_get", "method": "GET", "path": "/api/v2/queue"},
        {"name": "webhooks_get", "method": "GET", "path": "/api/v2/webhooks"},
        {"name": "settings_get", "method": "GET", "path": "/api/v2/settings"},
        {"name": "library_page", "method": "GET", "path": "/api/v2/library?offset=0&limit=10"},
        {"name": "library_full_continue_shelf", "method": "GET", "path": "/api/v2/library"},
        {"name": "library_search", "method": "GET", "path": "/api/v2/library/search?q=chrono"},
        {"name": "explorer_facets", "method": "GET", "path": "/api/v2/explorer/facets?field=platform"},
        {"name": "themes_list", "method": "GET", "path": "/api/v2/themes"},
        {"name": "theme_asset_404", "method": "GET", "path": "/api/v2/theme-asset?name=none&path=click.ogg"},
        {"name": "emulators_defs", "method": "GET", "path": "/api/v2/emulators/definitions"},
        {"name": "emulators_recommend", "method": "GET", "path": "/api/v2/emulators/recommend?platform=SNES"},
        {"name": "emulators_deps", "method": "GET", "path": "/api/v2/emulators/dependencies?name=DuckStation"},
        {"name": "emulators_scan_configs", "method": "GET", "path": "/api/v2/emulators/scan-configs"},
        {"name": "emulators_registry", "method": "GET", "path": "/api/v2/emulators/registry"},
        {"name": "query_parse", "method": "POST", "path": "/api/v2/library/query/parse", "body": {"query": "unplayed retro rpg"}},
        {"name": "insights_summary", "method": "GET", "path": "/api/v2/insights/summary"},
        {"name": "insights_heatmap", "method": "GET", "path": "/api/v2/insights/heatmap"},
        {"name": "insights_milestones", "method": "GET", "path": "/api/v2/insights/milestones"},
        {"name": "insights_radar", "method": "GET", "path": "/api/v2/insights/radar"},
        {"name": "insights_radio", "method": "GET", "path": "/api/v2/insights/radio"},
        {"name": "insights_trophies", "method": "GET", "path": "/api/v2/insights/trophies"},
        {"name": "constellation", "method": "GET", "path": "/api/v2/library/constellation?limit=50"},
        {"name": "library_integrity", "method": "GET", "path": "/api/v2/library/integrity"},
        {"name": "library_duplicates", "method": "GET", "path": "/api/v2/library/duplicates"},
        {"name": "library_health", "method": "GET", "path": "/api/v2/library/health"},
        {"name": "library_trash", "method": "GET", "path": "/api/v2/library/trash"},
        {"name": "library_time_machine_events", "method": "GET", "path": "/api/v2/library/time-machine/events"},
        {"name": "compat_report", "method": "GET", "path": "/api/v2/compat/report"},
        {"name": "save_vault_list", "method": "GET", "path": "/api/v2/saves/vault"},
        {"name": "save_vault_status", "method": "GET", "path": "/api/v2/saves/vault/status"},
        {"name": "save_tools_status", "method": "GET", "path": "/api/v2/save-tools/status"},
        {"name": "saves_missing_game_404", "method": "GET", "path": "/api/v2/saves"},
        {"name": "saves_by_index", "method": "GET", "path": "/api/v2/saves?id=0"},
        {"name": "saves_discover_missing_404", "method": "GET", "path": "/api/v2/saves/discover"},
        {"name": "saves_manifest_missing_400", "method": "GET", "path": "/api/v2/saves/manifest"},
        {"name": "highscores_missing_404", "method": "GET", "path": "/api/v2/highscores"},
        {"name": "highscores_by_index", "method": "GET", "path": "/api/v2/highscores?id=0"},
        {"name": "highscores_table_missing_404", "method": "GET", "path": "/api/v2/highscores/table"},
        {"name": "memories_missing_400", "method": "GET", "path": "/api/v2/memories"},
        {"name": "memories_unassigned", "method": "GET", "path": "/api/v2/memories?unassigned=1"},
        {"name": "memories_status", "method": "GET", "path": "/api/v2/memories/status"},
        {"name": "wine_prefix_missing_404", "method": "GET", "path": "/api/v2/wine/prefix-for-game"},
        {"name": "launch_audit", "method": "GET", "path": "/api/v2/launch/audit"},
        {"name": "launch_audit_status", "method": "GET", "path": "/api/v2/launch/audit/status"},
        {"name": "deals_list", "method": "GET", "path": "/api/v2/deals"},
        {"name": "discovery_get", "method": "GET", "path": "/api/v2/discovery"},
        {"name": "filter_presets_get", "method": "GET", "path": "/api/v2/filter-presets"},
        {"name": "history_get", "method": "GET", "path": "/api/v2/history"},
        {"name": "history_timeline", "method": "GET", "path": "/api/v2/history/timeline"},
        {"name": "itinerary_get", "method": "GET", "path": "/api/v2/itinerary"},
        {"name": "capsules_list", "method": "GET", "path": "/api/v2/capsules"},
        {"name": "capsules_next", "method": "GET", "path": "/api/v2/capsules/next"},
        {"name": "collections_get", "method": "GET", "path": "/api/v2/collections"},
        {"name": "tags_get", "method": "GET", "path": "/api/v2/tags"},
        {"name": "profiles_get", "method": "GET", "path": "/api/v2/profiles"},
        {"name": "perf_profiles_get", "method": "GET", "path": "/api/v2/perf_profiles"},
        {"name": "running_get", "method": "GET", "path": "/api/v2/running"},
        {"name": "story_get", "method": "GET", "path": "/api/v2/story?id=0"},
        {"name": "related_get", "method": "GET", "path": "/api/v2/related?id=0"},
        {"name": "household_status", "method": "GET", "path": "/api/v2/household"},
        {"name": "household_leaderboard", "method": "GET", "path": "/api/v2/household/leaderboard"},
        {"name": "plugins_list", "method": "GET", "path": "/api/v2/plugins"},
        {"name": "plugins_commands", "method": "GET", "path": "/api/v2/plugins/commands"},
        {"name": "media_queue", "method": "GET", "path": "/api/v2/media/queue"},
        {"name": "media_audit", "method": "GET", "path": "/api/v2/media/audit"},
        {"name": "backups_list", "method": "GET", "path": "/api/v2/backups"},
        {"name": "backup_manifest", "method": "GET", "path": "/api/v2/backup/manifest"},
        {"name": "backup_export", "method": "GET", "path": "/api/v2/backup"},
        {"name": "storefront_status", "method": "GET", "path": "/api/v2/storefront/status"},
        {"name": "storefronts_list", "method": "GET", "path": "/api/v2/storefronts"},
        {"name": "metadata_status", "method": "GET", "path": "/api/v2/metadata/status"},
        {"name": "metadata_scrape_settings", "method": "GET", "path": "/api/v2/metadata/scrape-settings"},
        {"name": "ra_settings", "method": "GET", "path": "/api/v2/ra/settings"},
        {"name": "arcade_kiosk_status", "method": "GET", "path": "/api/v2/arcade/kiosk/status"},
        {"name": "obs_status", "method": "GET", "path": "/api/v2/obs/status"},
        {"name": "faugus_status", "method": "GET", "path": "/api/v2/faugus/status"},
        {"name": "setup_summary", "method": "GET", "path": "/api/v2/setup/summary"},
        {"name": "setup_preview", "method": "GET", "path": "/api/v2/setup/preview"},
        # Empty-payload / error parity on POST routes
        {"name": "post_favorite_empty_400", "method": "POST", "path": "/api/v2/favorite", "body": {}},
        {"name": "post_favorite_unknown_404", "method": "POST", "path": "/api/v2/favorite", "body": {"game_id": "nonexistent-gid"}},
        {"name": "post_progress_empty_400", "method": "POST", "path": "/api/v2/library/progress/set", "body": {"progress": "Playing"}},
        {"name": "post_trash_empty_400", "method": "POST", "path": "/api/v2/library/trash", "body": {}},
        {"name": "post_metadata_gog_empty_400", "method": "POST", "path": "/api/v2/metadata/gog", "body": {}},
        {"name": "post_metadata_steam_empty_400", "method": "POST", "path": "/api/v2/metadata/steam", "body": {}},
        {"name": "post_metadata_trailer_empty_400", "method": "POST", "path": "/api/v2/metadata/trailer", "body": {}},
        {"name": "post_screenshot_empty_400", "method": "POST", "path": "/api/v2/screenshot", "body": {}},
        {"name": "post_saves_add_empty_400", "method": "POST", "path": "/api/v2/saves/add", "body": {}},
        {"name": "post_obs_attach_empty_400", "method": "POST", "path": "/api/v2/obs/attach", "body": {}},
        {"name": "post_save_tools_hoard_400", "method": "POST", "path": "/api/v2/save-tools/hoard", "body": {}},
        {"name": "post_save_tools_ludusavi_400", "method": "POST", "path": "/api/v2/save-tools/ludusavi", "body": {}},
        {"name": "post_pins_malformed_400", "method": "POST", "path": "/api/v2/library/pins", "body": {}},
        {"name": "post_pins_missing_game_404", "method": "POST", "path": "/api/v2/library/pins", "body": {"action": "pin", "game_id": "missing-gid", "expected_revision": 0}},
        {"name": "post_match_preview_empty_400", "method": "POST", "path": "/api/v2/metadata/matches/preview", "body": {}},
        {"name": "post_match_preview_bad_scope_400", "method": "POST", "path": "/api/v2/metadata/matches/preview", "body": {"scope": "filtered"}},
        {"name": "post_match_preview_conflict_scope_400", "method": "POST", "path": "/api/v2/metadata/matches/preview", "body": {"scope": "library", "game_ids": ["g1"]}},
    ]
    mutating_cases = [
        {"name": "mut_favorite_toggle", "method": "POST", "path": "/api/v2/favorite", "body": {"id": 1}},
        {"name": "mut_progress_set", "method": "POST", "path": "/api/v2/library/progress/set", "body": {"id": 2, "progress": "Beaten"}},
        {"name": "mut_rating_set", "method": "POST", "path": "/api/v2/library/rating/set", "body": {"id": 2, "user_rating": 4}},
        {
            "name": "mut_settings_update",
            "method": "POST",
            "path": "/api/v2/settings",
            "body": {
                "locale": "en",
                "theme": "Midnight Circuit",
                "save_management_enabled": True,
                "save_vault_enabled": True,
                "save_vault_on_close": True,
                "track_session_history": True,
                "session_recap_enabled": True,
            },
        },
        {"name": "mut_tags_set", "method": "POST", "path": "/api/v2/tags", "body": {"id": 0, "tags": ["classic", "shooter", "oracle"]}},
        {"name": "mut_filter_preset_save", "method": "POST", "path": "/api/v2/filter-presets", "body": {"name": "Top SNES", "rules": {"platform": "SNES"}}},
    ]
    if suite == "security":
        return security_cases
    if suite == "core":
        return core_cases
    if suite == "lifecycle":
        return []
    return security_cases + core_cases + mutating_cases


def _compare_responses(
    name: str,
    py_resp: tuple[int, dict[str, str], bytes],
    cand_resp: tuple[int, dict[str, str], bytes],
    py_srv: ManagedServer,
    cand_srv: ManagedServer,
    *,
    expect_json: bool = True,
    cand_min_status: int | None = None,
) -> tuple[list[str], Any, Any]:
    errs: list[str] = []
    s1, h1, b1 = py_resp
    s2, h2, b2 = cand_resp
    j1_raw: Any = None
    j2_raw: Any = None

    if cand_min_status is not None and py_srv.cmd != cand_srv.cmd:
        if s2 != cand_min_status:
            errs.append(f"hardened status mismatch: expected={cand_min_status} cand={s2}")
        for hdr in SECURITY_HEADERS:
            if h2.get(hdr) != h1.get(hdr):
                errs.append(f"header {hdr!r} mismatch: py={h1.get(hdr)!r} cand={h2.get(hdr)!r}")
        return errs, None, None

    if s1 != s2:
        errs.append(f"status mismatch: py={s1} cand={s2}")
    for hdr in SECURITY_HEADERS:
        if h1.get(hdr) != h2.get(hdr):
            errs.append(f"header {hdr!r} mismatch: py={h1.get(hdr)!r} cand={h2.get(hdr)!r}")
    if expect_json:
        try:
            j1_raw = json.loads(b1.decode("utf-8"))
            j2_raw = json.loads(b2.decode("utf-8"))
            j1 = normalize_json(j1_raw, str(py_srv.data_dir))
            j2 = normalize_json(j2_raw, str(cand_srv.data_dir))
            if name == "version" and isinstance(j1, dict) and isinstance(j2, dict):
                if not isinstance(j2.get("python"), str):
                    errs.append(f"version.python must be a string, got {j2.get('python')!r}")
                j1 = {k: v for k, v in j1.items() if k not in ("python", "runtime")}
                j2 = {k: v for k, v in j2.items() if k not in ("python", "runtime")}
            elif name == "theme_asset_404" and isinstance(j1, dict) and isinstance(j2, dict):
                j1.pop("request_id", None)
                j2.pop("request_id", None)
            elif name in ("discovery_get", "library_full_continue_shelf", "library_page") and isinstance(j1, dict) and isinstance(j2, dict):
                for container in (j1, j2):
                    disc = container.get("discovery") if name in ("library_full_continue_shelf", "library_page") else container
                    if isinstance(disc, dict) and isinstance(disc.get("random_picks"), list):
                        disc["random_picks"] = sorted(disc["random_picks"])
            elif name == "lifecycle_launch" and isinstance(j1, dict) and isinstance(j2, dict):
                # Python returns legacy session fields + int game_id & stable_game_id while
                # Rust returns the streamlined v2 shape; assert the shared launch contract strictly.
                def _launch_contract(doc: dict[str, Any]) -> dict[str, Any]:
                    gid = doc.get("stable_game_id") if isinstance(doc.get("game_id"), int) else doc.get("game_id")
                    return {
                        "ok": doc.get("ok"),
                        "game": doc.get("game"),
                        "stable_game_id": gid,
                        "launch_id": doc.get("launch_id"),
                        "pid": doc.get("pid"),
                        "resumed_from_state": doc.get("resumed_from_state"),
                    }
                j1 = _launch_contract(j1)
                j2 = _launch_contract(j2)
            elif name == "lifecycle_save_vault_list" and isinstance(j1, dict) and isinstance(j2, dict):
                for container, ddir in ((j1, str(py_srv.data_dir)), (j2, str(cand_srv.data_dir))):
                    if isinstance(container.get("snapshots"), list):
                        container["snapshots"] = sorted(
                            [_normalize_vault_entry(s, ddir) for s in container["snapshots"]],
                            key=lambda item: json.dumps(item, sort_keys=True),
                        )
            elif name in ("jobs_list", "jobs_list_after_lifecycle") and isinstance(j1, dict) and isinstance(j2, dict):
                for container, ddir in ((j1, str(py_srv.data_dir)), (j2, str(cand_srv.data_dir))):
                    if isinstance(container.get("jobs"), list):
                        cleaned_jobs = []
                        for job in container["jobs"]:
                            if isinstance(job, dict):
                                jcopy = dict(job)
                                if isinstance(jcopy.get("result"), dict):
                                    jcopy["result"] = _normalize_vault_entry(jcopy["result"], ddir)
                                cleaned_jobs.append(jcopy)
                            else:
                                cleaned_jobs.append(job)
                        container["jobs"] = sorted(
                            cleaned_jobs,
                            key=lambda item: (str(item.get("name") or ""), str(item.get("type") or ""), str(item.get("state") or "")),
                        )
            elif name in ("import_launchbox_preview", "import_esde_preview") and isinstance(j1, dict) and isinstance(j2, dict):
                # base_digest / state_revision / preview_token hash the full games array,
                # which carries per-server generated moment_ids and <data_dir>/oracle_saves.
                # Verify all three are valid 64-hex digests while comparing source_digest,
                # options_digest, exclusions_digest, counts, and operations verbatim.
                def _mask_state_bound_digests(doc: dict[str, Any]) -> None:
                    for key in ("base_digest", "state_revision", "preview_token"):
                        if key in doc:
                            val = doc[key]
                            if not isinstance(val, str) or len(val) != 64:
                                errs.append(f"{name}.{key} is not a 64-hex digest: {val!r}")
                            doc[key] = "<STATE_BOUND_SHA256>"
                    if isinstance(doc.get("plan"), dict):
                        _mask_state_bound_digests(doc["plan"])
                _mask_state_bound_digests(j1)
                _mask_state_bound_digests(j2)
            if j1 != j2:
                errs.append(
                    f"JSON mismatch:\n  py:   {json.dumps(j1, sort_keys=True)[:480]}\n  cand: {json.dumps(j2, sort_keys=True)[:480]}"
                )
        except Exception as exc:
            errs.append(f"JSON decode failed: {exc} (py={b1[:120]!r}, cand={b2[:120]!r})")
    else:
        if b1 != b2:
            errs.append(f"raw byte mismatch: len(py)={len(b1)} len(cand)={len(b2)}")
    return errs, j1_raw, j2_raw


def compare_case(case: dict[str, Any], py_srv: ManagedServer, cand_srv: ManagedServer) -> list[str]:
    method = case["method"]
    path = case["path"]
    body = case.get("body")
    headers = case.get("headers")
    auth = case.get("auth", True)
    expect_json = case.get("json", True)

    py_resp = py_srv.request(method, path, body=body, headers=headers, auth=auth)
    cand_resp = cand_srv.request(method, path, body=body, headers=headers, auth=auth)
    errs, _, _ = _compare_responses(
        case["name"],
        py_resp,
        cand_resp,
        py_srv,
        cand_srv,
        expect_json=expect_json,
        cand_min_status=case.get("cand_min_status"),
    )
    return errs


def _run_step(
    name: str,
    method: str,
    py_path: str,
    cand_path: str,
    py_srv: ManagedServer,
    cand_srv: ManagedServer,
    *,
    py_body: dict[str, Any] | None = None,
    cand_body: dict[str, Any] | None = None,
) -> tuple[bool, Any, Any]:
    py_resp = py_srv.request(method, py_path, body=py_body)
    cand_resp = cand_srv.request(method, cand_path, body=cand_body)
    errs, j1, j2 = _compare_responses(name, py_resp, cand_resp, py_srv, cand_srv)
    if errs:
        print(f"FAIL [{name}] {method} {py_path}")
        for err in errs:
            print(f"  - {err}")
        return False, j1, j2
    print(f"PASS [{name}] {method} {py_path}")
    return True, j1, j2


def _wait_for_server_idle(srv: ManagedServer, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        s_run, _, b_run = srv.request("GET", "/api/v2/running")
        s_job, _, b_job = srv.request("GET", "/api/v2/jobs?limit=100")
        running_empty = True
        jobs_idle = True
        if s_run == 200:
            data = json.loads(b_run.decode("utf-8"))
            running_map = data.get("running") if isinstance(data, dict) else data
            running_empty = not running_map
        if s_job == 200:
            jdata = json.loads(b_job.decode("utf-8"))
            jobs = jdata.get("jobs") or []
            jobs_idle = not any(
                str(j.get("type") or "") != "storefront.auto_import"
                and str(j.get("state") or "").lower() in {"queued", "running", "cancelling"}
                for j in jobs
            )
        if running_empty and jobs_idle:
            return
        time.sleep(0.08)


def _wait_match_preview_ready(srv: ManagedServer, preview_id: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        st, _, raw = srv.request("GET", f"/api/v2/metadata/matches/preview?preview_id={preview_id}")
        if st == 200:
            last = json.loads(raw.decode("utf-8"))
            if last.get("state") in {"ready", "cancelled", "error"}:
                return last
        time.sleep(0.05)
    return last


def _game_ids_by_name(srv: ManagedServer) -> dict[str, str]:
    st, _, raw = srv.request("GET", "/api/v2/library")
    if st != 200:
        raise RuntimeError(f"{srv.label} GET /api/v2/library failed with {st}")
    payload = json.loads(raw.decode("utf-8"))
    return {str(g.get("name") or ""): str(g.get("game_id") or "") for g in (payload.get("games") or [])}


def run_32_parity_flows(
    py_srv: ManagedServer,
    cand_srv: ManagedServer,
    fixtures: dict[str, Path],
    *,
    include_non_lifecycle: bool = True,
    include_lifecycle: bool = True,
) -> tuple[int, int]:
    """Run stateful 3.2 parity flows (pins, moments, resume, compact imports, library match, lifecycle)."""
    passed = 0
    failed = 0

    def record(ok: bool) -> None:
        nonlocal passed, failed
        if ok:
            passed += 1
        else:
            failed += 1

    py_ids = _game_ids_by_name(py_srv)
    cand_ids = _game_ids_by_name(cand_srv)
    g_quake = py_ids["Quake"]
    g_chrono = py_ids["Chrono Trigger — クロノ・トリガー"]
    g_hollow = py_ids["Hollow Knight"]
    g_celeste = py_ids["Celeste"]
    g_hidden = py_ids["Hidden Gem"]
    g_metroid = py_ids["Super Metroid"]
    g_lifecycle = py_ids["Oracle Lifecycle Game"]

    if py_ids != cand_ids:
        failed += 1
        print(f"FAIL [game_id_parity] py={py_ids} cand={cand_ids}")
    else:
        passed += 1
        print("PASS [game_id_parity] deterministic game_ids match across Python and candidate")

    if include_non_lifecycle:
        # 1. Pins & Continue shelf parity
        ok, _, _ = _run_step(
            "pins_hidden_400", "POST", "/api/v2/library/pins", "/api/v2/library/pins", py_srv, cand_srv,
            py_body={"action": "pin", "game_id": g_hidden, "expected_revision": 0},
            cand_body={"action": "pin", "game_id": g_hidden, "expected_revision": 0},
        )
        record(ok)
        ok, _, _ = _run_step(
            "pins_pin_quake", "POST", "/api/v2/library/pins", "/api/v2/library/pins", py_srv, cand_srv,
            py_body={"action": "pin", "game_id": g_quake, "expected_revision": 0},
            cand_body={"action": "pin", "game_id": g_quake, "expected_revision": 0},
        )
        record(ok)
        ok, _, _ = _run_step(
            "pins_noop_quake", "POST", "/api/v2/library/pins", "/api/v2/library/pins", py_srv, cand_srv,
            py_body={"action": "pin", "game_id": g_quake, "expected_revision": 1},
            cand_body={"action": "pin", "game_id": g_quake, "expected_revision": 1},
        )
        record(ok)
        ok, _, _ = _run_step(
            "pins_stale_revision_409", "POST", "/api/v2/library/pins", "/api/v2/library/pins", py_srv, cand_srv,
            py_body={"action": "pin", "game_id": g_chrono, "expected_revision": 0},
            cand_body={"action": "pin", "game_id": g_chrono, "expected_revision": 0},
        )
        record(ok)
        ok, _, _ = _run_step(
            "pins_pin_chrono", "POST", "/api/v2/library/pins", "/api/v2/library/pins", py_srv, cand_srv,
            py_body={"action": "pin", "game_id": g_chrono, "expected_revision": 1},
            cand_body={"action": "pin", "game_id": g_chrono, "expected_revision": 1},
        )
        record(ok)
        ok, _, _ = _run_step(
            "pins_pin_hollow_full_3", "POST", "/api/v2/library/pins", "/api/v2/library/pins", py_srv, cand_srv,
            py_body={"action": "pin", "game_id": g_hollow, "expected_revision": 2},
            cand_body={"action": "pin", "game_id": g_hollow, "expected_revision": 2},
        )
        record(ok)
        ok, _, _ = _run_step(
            "pins_full_409", "POST", "/api/v2/library/pins", "/api/v2/library/pins", py_srv, cand_srv,
            py_body={"action": "pin", "game_id": g_celeste, "expected_revision": 3},
            cand_body={"action": "pin", "game_id": g_celeste, "expected_revision": 3},
        )
        record(ok)
        ok, _, _ = _run_step(
            "pins_replace_missing_409", "POST", "/api/v2/library/pins", "/api/v2/library/pins", py_srv, cand_srv,
            py_body={"action": "pin", "game_id": g_celeste, "replace_game_id": g_metroid, "expected_revision": 3},
            cand_body={"action": "pin", "game_id": g_celeste, "replace_game_id": g_metroid, "expected_revision": 3},
        )
        record(ok)
        ok, _, _ = _run_step(
            "pins_replace_hollow_with_celeste", "POST", "/api/v2/library/pins", "/api/v2/library/pins", py_srv, cand_srv,
            py_body={"action": "pin", "game_id": g_celeste, "replace_game_id": g_hollow, "expected_revision": 3},
            cand_body={"action": "pin", "game_id": g_celeste, "replace_game_id": g_hollow, "expected_revision": 3},
        )
        record(ok)
        ok, _, _ = _run_step(
            "pins_unpin_celeste", "POST", "/api/v2/library/pins", "/api/v2/library/pins", py_srv, cand_srv,
            py_body={"action": "unpin", "game_id": g_celeste, "expected_revision": 4},
            cand_body={"action": "unpin", "game_id": g_celeste, "expected_revision": 4},
        )
        record(ok)

        # 2. Note-only Moment + mismatched Moment pin 404 + valid Moment pin
        moment_body = {
            "game_id": g_quake,
            "note": "Oracle boss door reminder",
            "capture": False,
            "resume_state": False,
        }
        ok, py_mom, cand_mom = _run_step(
            "moments_note_only_create", "POST", "/api/v2/moments", "/api/v2/moments", py_srv, cand_srv,
            py_body=moment_body, cand_body=moment_body,
        )
        record(ok)
        py_mid = str(((py_mom or {}).get("item") or py_mom or {}).get("moment_id") or "")
        cand_mid = str(((cand_mom or {}).get("item") or cand_mom or {}).get("moment_id") or "")
        if py_mid and cand_mid:
            ok, _, _ = _run_step(
                "pins_mismatched_moment_404", "POST", "/api/v2/library/pins", "/api/v2/library/pins", py_srv, cand_srv,
                py_body={"action": "pin", "game_id": g_chrono, "moment_id": py_mid, "expected_revision": 5},
                cand_body={"action": "pin", "game_id": g_chrono, "moment_id": cand_mid, "expected_revision": 5},
            )
            record(ok)
            ok, _, _ = _run_step(
                "pins_pin_quake_with_moment", "POST", "/api/v2/library/pins", "/api/v2/library/pins", py_srv, cand_srv,
                py_body={"action": "pin", "game_id": g_quake, "moment_id": py_mid, "expected_revision": 5},
                cand_body={"action": "pin", "game_id": g_quake, "moment_id": cand_mid, "expected_revision": 5},
            )
            record(ok)
        ok, _, _ = _run_step(
            "library_full_continue_shelf", "GET", "/api/v2/library", "/api/v2/library", py_srv, cand_srv,
        )
        record(ok)

        # 3. Quick Resume status + stale expected_capture_id 409 + invalid 400
        ok, _, _ = _run_step(
            "resume_status_metroid", "GET",
            f"/api/v2/resume/status?game_id={g_metroid}",
            f"/api/v2/resume/status?game_id={g_metroid}",
            py_srv, cand_srv,
        )
        record(ok)
        ok, _, _ = _run_step(
            "resume_stale_expected_capture_409", "POST", "/api/v2/resume", "/api/v2/resume", py_srv, cand_srv,
            py_body={"game_id": g_metroid, "expected_capture_id": "capture-stale-999"},
            cand_body={"game_id": g_metroid, "expected_capture_id": "capture-stale-999"},
        )
        record(ok)
        ok, _, _ = _run_step(
            "resume_invalid_expected_capture_400", "POST", "/api/v2/resume", "/api/v2/resume", py_srv, cand_srv,
            py_body={"game_id": g_metroid, "expected_capture_id": 123},
            cand_body={"game_id": g_metroid, "expected_capture_id": 123},
        )
        record(ok)

        # 4. Compact LaunchBox & ES-DE preview + stale 409 + malformed 400 + compact apply
        lb_path = str(fixtures["lb_xml"])
        ok, py_lb, cand_lb = _run_step(
            "import_launchbox_preview", "POST",
            "/api/v2/import/launchbox/preview", "/api/v2/import/launchbox/preview",
            py_srv, cand_srv,
            py_body={"xml_path": lb_path}, cand_body={"xml_path": lb_path},
        )
        record(ok)
        if isinstance(py_lb, dict) and isinstance(cand_lb, dict):
            ok, _, _ = _run_step(
                "import_launchbox_compact_malformed_400", "POST",
                "/api/v2/import/launchbox/apply", "/api/v2/import/launchbox/apply",
                py_srv, cand_srv,
                py_body={"xml_path": lb_path, "preview_token": py_lb.get("preview_token", "")},
                cand_body={"xml_path": lb_path, "preview_token": cand_lb.get("preview_token", "")},
            )
            record(ok)
            ok, _, _ = _run_step(
                "import_launchbox_compact_stale_409", "POST",
                "/api/v2/import/launchbox/apply", "/api/v2/import/launchbox/apply",
                py_srv, cand_srv,
                py_body={
                    "xml_path": lb_path, "options": {},
                    "preview_token": py_lb.get("preview_token", ""),
                    "source_digest": "0" * 64,
                    "state_revision": py_lb.get("state_revision", ""),
                },
                cand_body={
                    "xml_path": lb_path, "options": {},
                    "preview_token": cand_lb.get("preview_token", ""),
                    "source_digest": "0" * 64,
                    "state_revision": cand_lb.get("state_revision", ""),
                },
            )
            record(ok)
            ok, _, _ = _run_step(
                "import_launchbox_compact_apply", "POST",
                "/api/v2/import/launchbox/apply", "/api/v2/import/launchbox/apply",
                py_srv, cand_srv,
                py_body={
                    "xml_path": lb_path, "options": {},
                    "preview_token": py_lb.get("preview_token", ""),
                    "source_digest": py_lb.get("source_digest", ""),
                    "state_revision": py_lb.get("state_revision", ""),
                },
                cand_body={
                    "xml_path": lb_path, "options": {},
                    "preview_token": cand_lb.get("preview_token", ""),
                    "source_digest": cand_lb.get("source_digest", ""),
                    "state_revision": cand_lb.get("state_revision", ""),
                },
            )
            record(ok)

        esde_path = str(fixtures["esde_xml"])
        ok, py_es, cand_es = _run_step(
            "import_esde_preview", "POST",
            "/api/v2/import/esde/preview", "/api/v2/import/esde/preview",
            py_srv, cand_srv,
            py_body={"xml_path": esde_path}, cand_body={"xml_path": esde_path},
        )
        record(ok)
        if isinstance(py_es, dict) and isinstance(cand_es, dict):
            ok, _, _ = _run_step(
                "import_esde_compact_stale_409", "POST",
                "/api/v2/import/esde/apply", "/api/v2/import/esde/apply",
                py_srv, cand_srv,
                py_body={
                    "xml_path": esde_path, "options": {},
                    "preview_token": py_es.get("preview_token", ""),
                    "source_digest": "0" * 64,
                    "state_revision": py_es.get("state_revision", ""),
                },
                cand_body={
                    "xml_path": esde_path, "options": {},
                    "preview_token": cand_es.get("preview_token", ""),
                    "source_digest": "0" * 64,
                    "state_revision": cand_es.get("state_revision", ""),
                },
            )
            record(ok)
            ok, _, _ = _run_step(
                "import_esde_compact_apply", "POST",
                "/api/v2/import/esde/apply", "/api/v2/import/esde/apply",
                py_srv, cand_srv,
                py_body={
                    "xml_path": esde_path, "options": {},
                    "preview_token": py_es.get("preview_token", ""),
                    "source_digest": py_es.get("source_digest", ""),
                    "state_revision": py_es.get("state_revision", ""),
                },
                cand_body={
                    "xml_path": esde_path, "options": {},
                    "preview_token": cand_es.get("preview_token", ""),
                    "source_digest": cand_es.get("source_digest", ""),
                    "state_revision": cand_es.get("state_revision", ""),
                },
            )
            record(ok)

        # 5. Whole-library match preview (scope: "library")
        ok, py_mp, cand_mp = _run_step(
            "match_preview_scope_library_202", "POST",
            "/api/v2/metadata/matches/preview", "/api/v2/metadata/matches/preview",
            py_srv, cand_srv,
            py_body={"scope": "library"}, cand_body={"scope": "library"},
        )
        record(ok)
        py_pid = str((py_mp or {}).get("preview_id") or "")
        cand_pid = str((cand_mp or {}).get("preview_id") or "")
        if py_pid and cand_pid:
            py_ready = _wait_match_preview_ready(py_srv, py_pid)
            cand_ready = _wait_match_preview_ready(cand_srv, cand_pid)
            py_norm = normalize_json(py_ready, str(py_srv.data_dir))
            cand_norm = normalize_json(cand_ready, str(cand_srv.data_dir))
            if py_norm != cand_norm:
                failed += 1
                print(
                    f"FAIL [match_preview_scope_library_ready]\n"
                    f"  py:   {json.dumps(py_norm, sort_keys=True)[:480]}\n"
                    f"  cand: {json.dumps(cand_norm, sort_keys=True)[:480]}"
                )
            else:
                passed += 1
                print("PASS [match_preview_scope_library_ready] GET /api/v2/metadata/matches/preview")

    if include_lifecycle:
        # 6. Controlled launch -> save write -> exit -> close-time vault + explicit snapshot + recap parity
        ok, _, _ = _run_step(
            "lifecycle_launch", "POST", "/api/v2/launch", "/api/v2/launch", py_srv, cand_srv,
            py_body={"game_id": g_lifecycle}, cand_body={"game_id": g_lifecycle},
        )
        record(ok)
        _wait_for_server_idle(py_srv, timeout=15.0)
        _wait_for_server_idle(cand_srv, timeout=15.0)
        ok, _, _ = _run_step(
            "lifecycle_recap", "GET", "/api/v2/sessions/recap", "/api/v2/sessions/recap", py_srv, cand_srv,
        )
        record(ok)
        ok, _, _ = _run_step(
            "lifecycle_vault_manual_snapshot", "POST",
            "/api/v2/saves/vault/snapshot", "/api/v2/saves/vault/snapshot",
            py_srv, cand_srv,
            py_body={"game_id": g_lifecycle, "label": "oracle-lifecycle-snap"},
            cand_body={"game_id": g_lifecycle, "label": "oracle-lifecycle-snap"},
        )
        record(ok)
        _wait_for_server_idle(py_srv, timeout=15.0)
        _wait_for_server_idle(cand_srv, timeout=15.0)
        ok, _, _ = _run_step(
            "lifecycle_save_vault_list", "GET",
            f"/api/v2/saves/vault?game_id={g_lifecycle}",
            f"/api/v2/saves/vault?game_id={g_lifecycle}",
            py_srv, cand_srv,
        )
        record(ok)
        ok, _, _ = _run_step(
            "jobs_list_after_lifecycle", "GET", "/api/v2/jobs?limit=50", "/api/v2/jobs?limit=50", py_srv, cand_srv,
        )
        record(ok)

    return passed, failed


def _read_optional_json(path: Path) -> Any:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _snapshot_resume_states(data_dir: Path) -> dict[str, Any]:
    root = data_dir / "resume_states"
    if not root.is_dir():
        return {}
    out: dict[str, Any] = {}
    for game_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        meta = _read_optional_json(game_dir / "state.json")
        state_files: dict[str, str] = {}
        for fpath in sorted(p for p in game_dir.rglob("*") if p.is_file() and p.name != "state.json"):
            rel = fpath.relative_to(game_dir).as_posix()
            state_files[rel] = hashlib.sha256(fpath.read_bytes()).hexdigest()
        out[game_dir.name] = {
            "state_json": normalize_json(meta, str(data_dir)),
            "files_sha256": state_files,
        }
    return out


def _snapshot_save_vault(data_dir: Path) -> dict[str, Any]:
    root = data_dir / "save-vault"
    if not root.is_dir():
        return {}
    index_raw = _read_optional_json(root / "index.json")
    norm_index = normalize_json(index_raw, str(data_dir))
    if isinstance(norm_index, dict) and isinstance(norm_index.get("snapshots"), (dict, list)):
        raw_snaps = (
            norm_index["snapshots"].values()
            if isinstance(norm_index["snapshots"], dict)
            else norm_index["snapshots"]
        )
        entries = []
        for snap in raw_snaps:
            if isinstance(snap, dict):
                cleaned = _normalize_vault_entry(snap, str(data_dir))
                cleaned["_has_launch_id"] = bool(snap.get("launch_id"))
                entries.append(cleaned)
        entries.sort(key=lambda s: json.dumps(s, sort_keys=True))
        norm_index["snapshots"] = entries

    manifests: list[dict[str, Any]] = []
    for mpath in sorted(root.rglob("snapshot.json")):
        snap_dir = mpath.parent
        raw_manifest = _read_optional_json(mpath)
        manifest = _normalize_vault_entry(raw_manifest, str(data_dir))
        mirrored_bytes: dict[str, str] = {}
        files_dir = snap_dir / "files"
        if files_dir.is_dir():
            for fpath in sorted(p for p in files_dir.rglob("*") if p.is_file()):
                rel = fpath.relative_to(files_dir).as_posix()
                mirrored_bytes[rel] = hashlib.sha256(fpath.read_bytes()).hexdigest()
        manifests.append({
            "manifest": manifest,
            "has_launch_id": bool(isinstance(raw_manifest, dict) and raw_manifest.get("launch_id")),
            "files_sha256": mirrored_bytes,
        })
    manifests.sort(key=lambda m: json.dumps(m, sort_keys=True))
    return {"index": norm_index, "manifests": manifests}


def _snapshot_operations(data_dir: Path) -> list[dict[str, Any]]:
    raw = _read_optional_json(data_dir / "operations.json")
    if raw is None:
        return []
    ops_raw = raw.get("operations") if isinstance(raw, dict) else raw
    if isinstance(ops_raw, dict):
        ops_iter = list(ops_raw.values())
    elif isinstance(ops_raw, list):
        ops_iter = list(ops_raw)
    else:
        return []
    out = []
    for op in ops_iter:
        if not isinstance(op, dict):
            continue
        norm = normalize_json(op, str(data_dir))
        res = _normalize_vault_entry(norm.get("result"), str(data_dir)) if isinstance(norm.get("result"), dict) else norm.get("result")
        out.append({
            "type": norm.get("type") or norm.get("operation_type") or "",
            "state": norm.get("state") or "",
            "result": res,
            "error": norm.get("error"),
        })
    out.sort(key=lambda item: json.dumps(item, sort_keys=True))
    return out


def verify_disk_state(py_dir: Path, cand_dir: Path, *, expect_vault_snapshots: bool = False) -> list[str]:
    """Compare on-disk library, sessions mirror, resume_states + bytes, save-vault + bytes, operations."""
    errs: list[str] = []

    # 1. library.json
    py_lib = normalize_json(json.loads((py_dir / "library.json").read_text(encoding="utf-8")), str(py_dir))
    cand_lib = normalize_json(json.loads((cand_dir / "library.json").read_text(encoding="utf-8")), str(cand_dir))
    py_lib.pop("library_sync", None)
    cand_lib.pop("library_sync", None)
    if py_lib != cand_lib:
        diff_keys = sorted(k for k in set(py_lib) | set(cand_lib) if py_lib.get(k) != cand_lib.get(k))
        errs.append(f"library.json diverged on keys: {diff_keys}")
    else:
        print("PASS [disk-state] library.json matches")

    # 2. sessions.json (crash mirror)
    py_sess = normalize_json(_read_optional_json(py_dir / "sessions.json"), str(py_dir))
    cand_sess = normalize_json(_read_optional_json(cand_dir / "sessions.json"), str(cand_dir))
    if py_sess != cand_sess:
        errs.append(f"sessions.json diverged: py={py_sess!r} cand={cand_sess!r}")
    else:
        print("PASS [disk-state] sessions.json matches")

    # 3. resume_states/<key>/state.json + exact state bytes
    py_res = _snapshot_resume_states(py_dir)
    cand_res = _snapshot_resume_states(cand_dir)
    if py_res != cand_res:
        errs.append(
            f"resume_states diverged:\n  py:   {json.dumps(py_res, sort_keys=True)[:400]}\n  cand: {json.dumps(cand_res, sort_keys=True)[:400]}"
        )
    else:
        print(f"PASS [disk-state] resume_states ({len(py_res)} game dir(s) + exact state bytes) matches")

    # 4. save-vault/index.json + snapshot.json + mirrored save bytes
    py_vault = _snapshot_save_vault(py_dir)
    cand_vault = _snapshot_save_vault(cand_dir)
    if py_vault != cand_vault:
        errs.append(
            f"save-vault diverged:\n  py:   {json.dumps(py_vault, sort_keys=True)[:400]}\n  cand: {json.dumps(cand_vault, sort_keys=True)[:400]}"
        )
    elif expect_vault_snapshots and len(py_vault.get("manifests") or []) < 1:
        errs.append("save-vault has 0 snapshot manifests after lifecycle pass; expected >= 1 with mirrored save bytes")
    else:
        print(f"PASS [disk-state] save-vault ({len(py_vault.get('manifests') or [])} snapshot manifest(s) + save bytes) matches")

    # 5. operations.json terminal outcomes
    py_ops = _snapshot_operations(py_dir)
    cand_ops = _snapshot_operations(cand_dir)
    if py_ops != cand_ops:
        errs.append(
            f"operations.json diverged:\n  py:   {json.dumps(py_ops, sort_keys=True)[:400]}\n  cand: {json.dumps(cand_ops, sort_keys=True)[:400]}"
        )
    else:
        print(f"PASS [disk-state] operations.json ({len(py_ops)} operation(s)) matches")

    return errs


def main() -> int:
    parser = argparse.ArgumentParser(description="Differential HTTP parity oracle for OpenBoxGL.")
    parser.add_argument("--rust-bin", default="", help="Path to openbox-server binary")
    parser.add_argument("--self-test", action="store_true", help="Compare Python against Python to validate the harness")
    parser.add_argument("--suite", choices=("security", "core", "lifecycle", "all"), default="all")
    parser.add_argument("--verify-disk-state", action="store_true")
    args = parser.parse_args()

    if not args.self_test and not args.rust_bin:
        print("Pass --self-test or --rust-bin <path>", file=sys.stderr)
        return 2

    py_cmd = [sys.executable, "-B", "web_app.py", "--no-browser"]
    cand_cmd = py_cmd if args.self_test else [str(Path(args.rust_bin).resolve()), "--no-browser"]

    tmp = Path(tempfile.mkdtemp(prefix="openbox-diff-oracle-"))
    fixtures_dir = tmp / "fixtures"
    py_dir = tmp / "py"
    cand_dir = tmp / "cand"
    fixtures = seed_fixtures(fixtures_dir)
    seed_data_dir(py_dir, fixtures)
    seed_data_dir(cand_dir, fixtures)

    py_srv = ManagedServer(py_cmd, py_dir, "python")
    cand_srv = ManagedServer(cand_cmd, cand_dir, "candidate")
    total = 0
    failures = 0
    try:
        py_srv.start()
        cand_srv.start()
        cases = build_cases(args.suite)
        for case in cases:
            total += 1
            errs = compare_case(case, py_srv, cand_srv)
            if errs:
                failures += 1
                print(f"FAIL [{case['name']}] {case['method']} {case['path']}")
                for err in errs:
                    print(f"  - {err}")
            else:
                print(f"PASS [{case['name']}] {case['method']} {case['path']}")

        if args.suite in ("all", "lifecycle"):
            p32, f32 = run_32_parity_flows(
                py_srv,
                cand_srv,
                fixtures,
                include_non_lifecycle=(args.suite == "all"),
                include_lifecycle=True,
            )
            total += p32 + f32
            failures += f32

        if args.verify_disk_state:
            disk_errs = verify_disk_state(
                py_dir,
                cand_dir,
                expect_vault_snapshots=(args.suite in ("all", "lifecycle")),
            )
            if disk_errs:
                failures += len(disk_errs)
                for err in disk_errs:
                    print(f"FAIL [disk-state] {err}")
    finally:
        py_srv.stop()
        cand_srv.stop()
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"diff_oracle summary: {total - failures}/{total} passed, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
