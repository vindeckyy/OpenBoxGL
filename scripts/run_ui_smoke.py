#!/usr/bin/env python3
"""Cross-platform UI smoke runner (ui_smoke.sh needs bash, mktemp and /tmp).

Boots web_app.py (or OPENBOX_SERVER_BIN when set) against a throwaway data dir,
seeds the same two games as ui_smoke.sh, runs the desktop + accessibility
puppeteer smoke passes, repeats with --bigbox, and runs the schema-6 migration
gate pass. Exit code is non-zero if any pass fails.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEED_MAIN = [
    {"name": "Quake", "platform": "PC", "genre": "FPS", "year": "1996", "developer": "id Software",
     "path": "/bin/true", "favorite": True, "rating": 5, "progress": "Beaten", "play_count": 12,
     "playtime_seconds": 5400, "last_played": "2026-10-18T20:15:00"},
    {"name": "Chrono Trigger", "platform": "SNES", "genre": "RPG", "year": "1995", "path": "/bin/true"},
]
SEED_BB = [
    {"name": "Quake", "platform": "PC", "genre": "FPS", "year": "1996", "developer": "id Software", "path": "/bin/true"},
    {"name": "Chrono Trigger", "platform": "SNES", "genre": "RPG", "year": "1995", "path": "/bin/true"},
]


def run_pass(scripts, extra_args, games, settings, extra_env, schema=7):
    if isinstance(scripts, str):
        scripts = [scripts]
    data = Path(tempfile.mkdtemp(prefix="obx-ui-smoke-"))
    env = dict(os.environ, OPENBOX_DATA_DIR=str(data), PYTHONPATH=str(ROOT / "app") + os.pathsep + str(ROOT))
    log = open(data / "server.log", "wb")
    server_bin = os.environ.get("OPENBOX_SERVER_BIN", "").strip()
    if schema == 6:
        # A v6 library: OpenBox 3.0 migrates schema 6 explicitly via --migrate-library
        # (ADR 0108), then presents the pre-app migration gate on the next boot.
        (data / "library.json").write_text(json.dumps({
            "schema_version": 6, "games": games, "profiles": {}, "history": [],
            "settings": settings, "playlists": [], "queue": [], "notifications": [],
            "ui_state": {}, "active_sessions": [], "trash": [], "party_decks": [],
            "emulator_settings": {}, "achievement_overrides": {},
        }), encoding="utf-8")
        migrate_cmd = [server_bin, "--migrate-library"] if server_bin else [sys.executable, "-B", "web_app.py", "--migrate-library"]
        subprocess.run(migrate_cmd, cwd=ROOT, env=env, check=True)
    server_cmd = [server_bin, "--no-browser", *extra_args] if server_bin else [sys.executable, "-B", "web_app.py", "--no-browser", *extra_args]
    server = subprocess.Popen(server_cmd,
                              cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        for _ in range(60):
            if (data / "server.token").exists() and (data / "server.port").exists():
                break
            time.sleep(0.5)
        else:
            print("server did not start:", (data / "server.log").read_text(errors="replace"), file=sys.stderr)
            return 1
        if schema != 6:
            subprocess.run([sys.executable, "-B", "-c",
                            "from openbox import save_state; save_state(%r)" % {
                                "games": games, "profiles": {}, "history": [], "settings": settings, "playlists": []}],
                           cwd=ROOT, env=env, check=True)
        env.update(TOKEN=(data / "server.token").read_text().strip(),
                   PORT=(data / "server.port").read_text().strip(), **extra_env)
        for script in scripts:
            rc = subprocess.run(["node", script], cwd=ROOT, env=env, check=False).returncode
            if rc != 0:
                return rc
        return 0
    finally:
        server.terminate()
        try:
            server.wait(10)
        except subprocess.TimeoutExpired:
            server.kill()
        log.close()
        shutil.rmtree(data, ignore_errors=True)


def main():
    main_rc = run_pass("scripts/ui_smoke.cjs", [], SEED_MAIN, {}, {})
    a11y_rc = run_pass("scripts/ui_smoke_a11y.cjs", [], SEED_MAIN, {}, {})
    bb_rc = run_pass("scripts/ui_smoke_bigbox.cjs", ["--bigbox"], SEED_BB,
                     {"bigbox_mode": "hybrid", "bigbox_start_at_launch": True}, {"SMOKE_DEEPLINK": "bigbox"})
    migration_rc = run_pass("scripts/ui_smoke_migration.cjs", [], SEED_MAIN, {}, {}, schema=6)
    if main_rc or a11y_rc or bb_rc or migration_rc:
        print(
            f"UI SMOKE FAILED (main={main_rc} a11y={a11y_rc} bigbox={bb_rc} migration={migration_rc})",
            file=sys.stderr,
        )
        return 1
    print("UI SMOKE PASSED (including desktop, a11y, Big Box Continue + OSK, and the migration gate)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
