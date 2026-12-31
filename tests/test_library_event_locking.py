"""PC-55/PC-56: plugin library events are captured under the store lock, and
the legacy-library import cannot leave a truncated primary behind.

Standalone (``python3 -B tests/test_library_event_locking.py``): a temporary
``OPENBOX_DATA_DIR`` per test, no network, no third-party dependencies.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

os.environ.setdefault("OPENBOX_DATA_DIR", tempfile.mkdtemp(prefix="openbox-events-"))
os.environ["OPENBOX_SAFE_MODE"] = ""

import openbox  # noqa: E402
from state_store import JsonStateStore  # noqa: E402

EMPTY = {"games": [], "profiles": {}, "history": [], "settings": {}, "playlists": []}


class LibraryEventSnapshotTests(unittest.TestCase):
    def test_snapshot_before_reads_the_state_the_transaction_mutates(self):
        # The baseline used to be read before the transaction started, so two
        # concurrent writers shared one baseline and each re-emitted the other's
        # events. It now comes from the in-transaction state.
        state = {"games": [{"game_id": "g1", "name": "A"}]}
        captured = {}
        mutator = mock.Mock(return_value="result")
        wrapped = openbox._snapshot_before(mutator, captured)
        with mock.patch.object(openbox, "_library_event_snapshot", return_value={"g1": ()}) as snapshot:
            self.assertEqual(wrapped(state), "result")
        snapshot.assert_called_once_with(state)
        self.assertEqual(captured["before"], {"g1": ()})
        mutator.assert_called_once_with(state)

    def test_snapshot_before_keeps_the_local_only_marker(self):
        # _sync_wrapped_mutator reads the marker off the callable it wraps; a
        # wrapper that dropped it would silently re-enable catalog recording.
        wrapped = openbox._snapshot_before(openbox.local_only_mutation(lambda state: None), {})
        self.assertTrue(getattr(wrapped, "_openbox_catalog_unchanged", False))

    def test_update_state_emits_one_event_per_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "library.json"
            store = JsonStateStore(path, snapshot_debounce=0)
            store.save(json.loads(json.dumps(EMPTY)))
            added = []

            def fake_hooks(directory, hook, payload):
                if payload.get("event") == "game_added":
                    added.append(payload["game_ids"])
                return []

            with (
                mock.patch.object(openbox, "STATE_STORE", store),
                mock.patch.object(openbox, "DATA", path),
                mock.patch("plugins.run_plugin_hooks", side_effect=fake_hooks),
            ):
                openbox.update_state(
                    lambda state: state["games"].append({"game_id": "g1", "name": "A"})
                )
                openbox.update_state(
                    lambda state: state["games"].append({"game_id": "g2", "name": "B"})
                )
            self.assertEqual(added, [["g1"], ["g2"]], "each commit reports only its own addition")

    def test_update_state_skips_the_diff_when_the_store_never_ran_the_mutator(self):
        # A lightweight test double / embedding adapter may not call the
        # mutator; that must not turn into a "everything was removed" diff.
        double = mock.Mock()
        double.update.return_value = "state"
        with (
            mock.patch.object(openbox, "STATE_STORE", double),
            mock.patch.object(openbox, "_emit_library_diff") as emit,
        ):
            self.assertEqual(openbox.update_state(lambda state: state), "state")
        emit.assert_called_once_with(None, None)

    def test_update_state_with_result_diffs_the_committed_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "library.json"
            store = JsonStateStore(path, snapshot_debounce=0)
            store.save(json.loads(json.dumps(EMPTY)))
            seen = []

            def fake_hooks(directory, hook, payload):
                if payload.get("event") == "game_added":
                    seen.append(payload["game_ids"])
                return []

            with (
                mock.patch.object(openbox, "STATE_STORE", store),
                mock.patch.object(openbox, "DATA", path),
                mock.patch("plugins.run_plugin_hooks", side_effect=fake_hooks),
            ):
                committed, result = openbox.update_state_with_result(
                    lambda state: state["games"].append({"game_id": "g9", "name": "Z"}) or "ok"
                )
            self.assertEqual(result, "ok")
            self.assertEqual([game["game_id"] for game in committed["games"]], ["g9"])
            self.assertEqual(seen, [["g9"]])


class LegacyImportTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "tests POSIX ~/.local/share/launchbox-linux XDG migration and 0600 mode")
    def test_legacy_library_import_is_atomic_and_owner_only(self):
        # A non-atomic copy left a truncated library.json behind a name that
        # then exists, so the import was never retried and every load failed.
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            legacy = home / ".local" / "share" / "launchbox-linux" / "library.json"
            legacy.parent.mkdir(parents=True)
            legacy.write_text('{"games": []}', encoding="utf-8")
            os.chmod(legacy, 0o644)
            env = {key: value for key, value in os.environ.items() if key != "OPENBOX_DATA_DIR"}
            env["HOME"] = str(home)
            env.pop("USERPROFILE", None)
            script = (
                "import sys\n"
                f"sys.path.insert(0, {str(ROOT)!r})\n"
                f"sys.path.insert(0, {str(ROOT / 'app')!r})\n"
                "import openbox\n"
                "print(openbox.DATA)\n"
            )
            completed = subprocess.run(
                [sys.executable, "-B", "-c", script],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            data = Path(completed.stdout.strip())
            self.assertTrue(data.is_file(), "the legacy library must be imported")
            self.assertEqual(json.loads(data.read_text(encoding="utf-8"))["games"], [])
            self.assertEqual(stat.S_IMODE(data.stat().st_mode), 0o600)
            self.assertEqual(
                [path.name for path in data.parent.iterdir() if path.name.endswith(".tmp")],
                [],
                "no half-written temp file may survive the import",
            )


if __name__ == "__main__":
    unittest.main()
