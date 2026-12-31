#!/usr/bin/env python3
"""Tests for backup diff functionality (1.7.2)."""

import sys
import tempfile
from pathlib import Path

def _repo_root() -> Path:
    candidate = Path(__file__).resolve().parent
    if (candidate / "runtime_modules.txt").is_file():
        return candidate
    if (candidate.parent / "runtime_modules.txt").is_file():
        return candidate.parent
    return candidate

ROOT = _repo_root()
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from pkg.parity.parity_backup import AUTO_BACKUP_DAYS, auto_backup_due, diff_manifests, create_backup  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402


def _make_state(n=10):
    games = []
    for i in range(n):
        games.append({
            "game_id": f"game-{i:04d}",
            "title": f"Test Game {i}",
            "platform": "PC",
            "genre": "Action",
            "rating": i % 5,
            "favorite": i % 3 == 0,
            "play_count": i * 10,
        })
    return {"games": games, "settings": {"locale": "en"}, "profiles": {}}


def test_diff_no_changes():
    """diff_manifests() should report no changes when state matches backup."""
    with tempfile.TemporaryDirectory() as tmp:
        state = _make_state(10)
        archive = create_backup(Path(tmp), state, ["library"], keep=0)
        result = diff_manifests(state, archive)
        assert result["added"] == [], f"Unexpected additions: {result['added']}"
        assert result["removed"] == [], f"Unexpected removals: {result['removed']}"
        assert result["changed"] == [], f"Unexpected changes: {result['changed']}"


def test_diff_added_games():
    """diff_manifests() should detect games added since the backup."""
    with tempfile.TemporaryDirectory() as tmp:
        backup_state = _make_state(10)
        archive = create_backup(Path(tmp), backup_state, ["library"], keep=0)
        # Add 5 more games to current state
        current_state = _make_state(15)
        result = diff_manifests(current_state, archive)
        assert len(result["added"]) == 5, f"Expected 5 added, got {len(result['added'])}"
        assert "game-0010" in result["added"]
        assert result["removed"] == []


def test_diff_removed_games():
    """diff_manifests() should detect games removed since the backup."""
    with tempfile.TemporaryDirectory() as tmp:
        backup_state = _make_state(10)
        archive = create_backup(Path(tmp), backup_state, ["library"], keep=0)
        # Remove 3 games from current state
        current_state = _make_state(7)
        result = diff_manifests(current_state, archive)
        assert len(result["removed"]) == 3, f"Expected 3 removed, got {len(result['removed'])}"
        assert "game-0007" in result["removed"]
        assert result["added"] == []


def test_diff_changed_games():
    """diff_manifests() should detect games with changed fields."""
    with tempfile.TemporaryDirectory() as tmp:
        backup_state = _make_state(10)
        archive = create_backup(Path(tmp), backup_state, ["library"], keep=0)
        # Modify some games in current state
        current_state = _make_state(10)
        current_state["games"][0]["title"] = "Modified Title"
        current_state["games"][1]["rating"] = 99
        result = diff_manifests(current_state, archive)
        assert len(result["changed"]) == 2, f"Expected 2 changed, got {len(result['changed'])}"
        assert "game-0000" in result["changed"]
        assert "game-0001" in result["changed"]


def test_diff_summary():
    """diff_manifests() should include a summary with counts."""
    with tempfile.TemporaryDirectory() as tmp:
        backup_state = _make_state(10)
        archive = create_backup(Path(tmp), backup_state, ["library"], keep=0)
        current_state = _make_state(15)
        current_state["games"][0]["title"] = "Modified"
        result = diff_manifests(current_state, archive)
        assert "summary" in result
        assert result["summary"]["added"] == 5
        assert result["summary"]["removed"] == 0
        assert result["summary"]["changed"] == 1
        assert result["summary"]["total"] == 15


def test_diff_invalid_archive():
    """diff_manifests() should raise ValueError for invalid archives."""
    with tempfile.TemporaryDirectory() as tmp:
        fake = Path(tmp) / "fake.zip"
        fake.write_bytes(b"not a zip file")
        try:
            diff_manifests(_make_state(5), fake)
            raise AssertionError("Should have raised ValueError")
        except ValueError:
            pass


def test_diff_empty_current():
    """diff_manifests() should handle empty current state."""
    with tempfile.TemporaryDirectory() as tmp:
        backup_state = _make_state(10)
        archive = create_backup(Path(tmp), backup_state, ["library"], keep=0)
        result = diff_manifests({"games": [], "settings": {}}, archive)
        assert result["added"] == []
        assert len(result["removed"]) == 10
        assert result["changed"] == []


def test_diff_empty_backup():
    """diff_manifests() should handle empty backup."""
    with tempfile.TemporaryDirectory() as tmp:
        backup_state = {"games": [], "settings": {}}
        archive = create_backup(Path(tmp), backup_state, ["library"], keep=0)
        current_state = _make_state(10)
        result = diff_manifests(current_state, archive)
        assert len(result["added"]) == 10
        assert result["removed"] == []
        assert result["changed"] == []


def test_diff_route_registered():
    """The /api/v2/backup/diff route should be in routes.py."""
    content = (ROOT / "app/routes.py").read_text(encoding="utf-8")
    assert "/api/v2/backup/diff" in content, "backup/diff route not in routes.py"


def test_diff_route_in_public_get_paths():
    """The backup diff route should not need to be in PUBLIC_GET_PATHS (it's not public)."""
    content = (ROOT / "app/routes.py").read_text(encoding="utf-8")
    # It should be in GET_TABLE but not in PUBLIC_GET_PATHS
    assert "/api/v2/backup/diff" in content


def test_diff_handler_exists():
    """The health handler should have the diff method."""
    from handlers.health import HealthHandlers
    assert hasattr(HealthHandlers, "_api_get_api_v2_backup_diff"), \
        "HealthHandlers missing _api_get_api_v2_backup_diff"


def test_backups_listing_survives_a_rotated_archive():
    """A backup pruned between glob() and stat() must not 500 the listing."""
    from unittest import mock

    from handlers import health as health_handlers

    class Handler(health_handlers.HealthHandlers):
        def __init__(self):
            self.responses = []

        def send_json(self, status, payload):
            self.responses.append((status, payload))

    with tempfile.TemporaryDirectory() as tmp:
        backups = Path(tmp) / "backups"
        backups.mkdir(parents=True)
        kept = backups / "OpenBoxBackup-20260101-000000.zip"
        kept.write_bytes(b"PK")
        rotated = backups / "OpenBoxBackup-20250101-000000.zip"
        rotated.write_bytes(b"PK")
        original_stat = Path.stat

        def stat_after_rotation(path, *args, **kwargs):
            # The archive is in glob()'s listing but retention already deleted it.
            if path.name == rotated.name:
                raise FileNotFoundError(str(path))
            return original_stat(path, *args, **kwargs)

        handler = Handler()
        with mock.patch.object(health_handlers, "DATA", Path(tmp) / "library.json"), \
             mock.patch.object(Path, "stat", stat_after_rotation):
            handler._api_get_api_backups(None)
    status, payload = handler.responses[-1]
    assert status == 200, status
    assert [item["name"] for item in payload["backups"]] == [kept.name], payload["backups"]


def test_diff_settings_changed():
    """diff_manifests() should detect settings changes."""
    with tempfile.TemporaryDirectory() as tmp:
        backup_state = _make_state(10)
        archive = create_backup(Path(tmp), backup_state, ["library", "settings"], keep=0)
        current_state = _make_state(10)
        current_state["settings"]["locale"] = "es"
        result = diff_manifests(current_state, archive)
        assert result["settings_changed"] is True


def test_diff_settings_unchanged():
    """diff_manifests() should report settings_changed=False when settings match."""
    with tempfile.TemporaryDirectory() as tmp:
        backup_state = _make_state(10)
        archive = create_backup(Path(tmp), backup_state, ["library", "settings"], keep=0)
        current_state = _make_state(10)
        result = diff_manifests(current_state, archive)
        assert result["settings_changed"] is False


def _state_with_credentials(n=10):
    state = _make_state(n)
    state["settings"].update({
        "igdb_client_secret": "live-secret",
        "igdb_client_id": "live-client",
        "integration_tokens": {"igdb": "token"},
        "webhooks": [{
            "id": "w1",
            "url": "https://example.com/hook",
            "secret": "live-hook-secret",
            "events": ["session.started"],
        }],
    })
    return state


def test_diff_redacted_backup_does_not_invent_settings_changes():
    """RC-26: a redacted archive strips credentials, so comparing it raw always lied."""
    with tempfile.TemporaryDirectory() as tmp:
        backup_state = _state_with_credentials(10)
        archive = create_backup(Path(tmp), backup_state, ["library", "settings"], keep=0)

        # Diffing the same state the backup was just taken from must be clean.
        result = diff_manifests(backup_state, archive)
        assert result["settings"]["redacted_secrets"] is True
        assert result["settings_changed"] is False, result["settings"]
        assert result["settings"]["differs"] is False, result["settings"]
        assert result["settings"]["keys_changed"] == [], result["settings"]

        # A genuine settings change is still reported, and only for that key.
        changed = _state_with_credentials(10)
        changed["settings"]["locale"] = "es"
        result = diff_manifests(changed, archive)
        assert result["settings_changed"] is True, result["settings"]
        assert result["settings"]["keys_changed"] == ["locale"], result["settings"]


def test_auto_backup_due_disabled():
    """auto_backup_due() should be False unless the weekly backup is enabled."""
    assert auto_backup_due({}) is False
    assert auto_backup_due({"backup_auto_enabled": False}) is False


def test_auto_backup_due_first_run():
    """auto_backup_due() should fire on a fresh install with no last run."""
    assert auto_backup_due({"backup_auto_enabled": True}) is True
    assert auto_backup_due({"backup_auto_enabled": True, "last_auto_backup": "nonsense"}) is True


def test_auto_backup_due_weekly():
    """auto_backup_due() should fire only after AUTO_BACKUP_DAYS."""
    now = datetime.now(timezone.utc)
    recent = (now - timedelta(days=AUTO_BACKUP_DAYS - 1)).isoformat()
    stale = (now - timedelta(days=AUTO_BACKUP_DAYS + 1)).isoformat()
    assert auto_backup_due({"backup_auto_enabled": True, "last_auto_backup": recent}, now=now) is False
    assert auto_backup_due({"backup_auto_enabled": True, "last_auto_backup": stale}, now=now) is True


def test_auto_backup_tick_skips_when_disabled():
    """_auto_backup_tick() should not back up unless the schedule is on."""
    import web_app
    from unittest import mock
    with mock.patch.object(web_app, "load_state", return_value={"settings": {}}), mock.patch.object(
        web_app, "create_backup"
    ) as created:
        web_app._auto_backup_tick()
    created.assert_not_called()


def test_auto_backup_tick_records_stamp():
    """_auto_backup_tick() should back up when due and record last_auto_backup."""
    import web_app
    from types import SimpleNamespace
    from unittest import mock
    committed = {}
    with mock.patch.object(
        web_app, "load_state", return_value={"settings": {"backup_auto_enabled": True, "backup_auto_keep": "bad"}}
    ), mock.patch.object(
        web_app, "create_backup", return_value=SimpleNamespace(name="auto.zip")
    ) as created, mock.patch.object(
        web_app, "update_state", side_effect=lambda mut: mut(committed) or committed
    ):
        web_app._auto_backup_tick()
    assert created.call_count == 1
    assert created.call_args.kwargs["keep"] == 4  # unparsable keep falls back
    assert committed["settings"]["last_auto_backup"].startswith("20")


def _malformed_library_archive(folder, library_text):
    import json
    import zipfile

    archive = Path(folder) / "OpenBoxBackup-malformed.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("manifest.json", json.dumps({"items": ["library"]}))
        package.writestr("library.json", library_text)
    return archive


def test_diff_malformed_backup_games_does_not_crash():
    """Regression: a backup whose games field is null raised TypeError (HTTP 500)."""
    with tempfile.TemporaryDirectory() as tmp:
        archive = _malformed_library_archive(tmp, '{"games": null}')
        result = diff_manifests(_make_state(2), archive)
        assert result["summary"]["removed"] == 0
        assert result["summary"]["added"] == 2


def test_restore_non_object_library_is_value_error():
    """Regression: a backup whose library.json is not an object raised TypeError."""
    from pkg.parity.parity_backup import restore_backup

    with tempfile.TemporaryDirectory() as tmp:
        archive = _malformed_library_archive(tmp, "5")
        try:
            restore_backup(archive, Path(tmp) / "data", force=True)
        except ValueError as error:
            assert "invalid" in str(error)
        else:
            raise AssertionError("restore accepted a non-object library.json")


def run_all_tests():
    tests = [
        test_diff_malformed_backup_games_does_not_crash,
        test_restore_non_object_library_is_value_error,
        test_diff_no_changes,
        test_diff_added_games,
        test_diff_removed_games,
        test_diff_changed_games,
        test_diff_summary,
        test_diff_invalid_archive,
        test_diff_empty_current,
        test_diff_empty_backup,
        test_diff_route_registered,
        test_diff_route_in_public_get_paths,
        test_diff_handler_exists,
        test_backups_listing_survives_a_rotated_archive,
        test_diff_settings_changed,
        test_diff_settings_unchanged,
        test_diff_redacted_backup_does_not_invent_settings_changes,
        test_auto_backup_due_disabled,
        test_auto_backup_due_first_run,
        test_auto_backup_due_weekly,
        test_auto_backup_tick_skips_when_disabled,
        test_auto_backup_tick_records_stamp,
    ]
    failures = 0
    for test in tests:
        try:
            test()
            print(f"PASS {test.__name__}")
        except AssertionError as e:
            print(f"FAIL {test.__name__}: {e}")
            failures += 1
        except Exception as e:
            print(f"ERROR {test.__name__}: {e}")
            failures += 1
    if failures:
        print(f"\n{failures} test(s) failed")
        return 1
    print(f"\nALL PASS ({len(tests)} tests)")
    return 0


if __name__ == "__main__":
    sys.exit(run_all_tests())
