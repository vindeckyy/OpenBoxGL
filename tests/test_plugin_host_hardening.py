"""PC-62/PC-63/PC-64/PC-65: plugin host hardening regressions.

Standalone (``python3 -B tests/test_plugin_host_hardening.py``): a temporary
plugins root per test, no network, no third-party dependencies.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

import plugins  # noqa: E402

MANIFEST = {
    "id": "hard.plugin",
    "name": "Hard",
    "version": "1",
    "api_version": 2,
    "entry": "plugin.py",
    "hooks": ["before_launch"],
    "permissions": ["network"],
}
SOURCE = "def before_launch(payload):\n    return payload\n"


def _package(root: Path, plugin_id="hard.plugin", manifest=None, source=SOURCE) -> Path:
    package = root / plugin_id
    package.mkdir(parents=True, exist_ok=True)
    payload = dict(MANIFEST if manifest is None else manifest)
    payload["id"] = plugin_id
    (package / "plugin.json").write_text(json.dumps(payload), encoding="utf-8")
    (package / "plugin.py").write_text(source, encoding="utf-8")
    return package


class SandboxProbeTests(unittest.TestCase):
    """PC-62: the probe must use the interpreter the sandbox will run."""

    def test_the_probe_runs_the_host_interpreter(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            return mock.Mock(returncode=0)

        with mock.patch.object(plugins.shutil, "which", return_value="/usr/bin/bwrap"), \
                mock.patch.object(plugins.subprocess, "run", side_effect=fake_run):
            self.assertTrue(plugins._sandbox_available())
        self.assertTrue(calls)
        self.assertIn(Path(sys.executable).resolve().as_posix(), calls[0], calls[0])
        self.assertNotIn("/usr/bin/true", calls[0], "probing /usr/bin/true misses NixOS hosts")

    @unittest.skipUnless(sys.platform.startswith("linux"), "bubblewrap masking prefixes are Linux-specific")
    def test_an_interpreter_under_a_masked_path_is_bound_back(self):
        with tempfile.TemporaryDirectory() as directory:
            interpreter = Path(directory) / "home" / "user" / ".pyenv" / "bin" / "python3"
            interpreter.parent.mkdir(parents=True, exist_ok=True)
            with mock.patch.dict(os.environ, {"OPENBOX_DATA_DIR": str(Path(directory) / "data")}, clear=False), \
                    mock.patch.object(plugins.shutil, "which", return_value="/usr/bin/bwrap"), \
                    mock.patch.object(plugins.sys, "executable", str(interpreter)):
                command = plugins._sandboxed_command(
                    Path(directory) / "package", Path(directory) / "package/plugin.py", "before_launch"
                )
        interpreter_dir = str(interpreter.resolve().parent)
        bind_index = command.index(interpreter_dir)
        self.assertGreater(bind_index, command.index("--tmpfs"), "the interpreter is re-bound after the tmpfs")
        self.assertEqual(command[bind_index - 1], "--ro-bind")


class PermissionGrantTests(unittest.TestCase):
    """PC-62: a stored grant cannot outlive the manifest permission."""

    def test_a_grant_for_a_dropped_permission_does_not_apply(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _package(root)
            plugins.set_plugin_permissions(root, "hard.plugin", ["network"])
            self.assertEqual(plugins.plugin_permission_grants(root, "hard.plugin"), ["network"])
            # The updated manifest no longer declares network.
            _package(root, manifest={**MANIFEST, "permissions": []})
            self.assertEqual(
                plugins.plugin_permission_grants(root, "hard.plugin"), [],
                "a stale network grant must not keep the host network shared",
            )

    def test_grants_of_an_uninstalled_plugin_are_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.mkdir(exist_ok=True)
            plugins.save_plugin_state(root, {"permissions": {"gone.plugin": ["network"]}})
            self.assertEqual(plugins.plugin_permission_grants(root, "gone.plugin"), [])


class StateLockTests(unittest.TestCase):
    """PC-63: concurrent plugin-state mutations must not lose one another."""

    def test_concurrent_permission_grants_all_survive(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(8):
                plugin_id = f"plug{index}.plugin"
                _package(root, plugin_id=plugin_id, manifest={**MANIFEST, "id": plugin_id})
            errors = []

            def grant(plugin_id):
                try:
                    plugins.set_plugin_permissions(root, plugin_id, ["network"])
                except Exception as error:  # noqa: BLE001 - surfaced below
                    errors.append(error)

            threads = [
                threading.Thread(target=grant, args=(f"plug{index}.plugin",)) for index in range(8)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
            self.assertEqual(errors, [])
            state = plugins.load_plugin_state(root)
            self.assertEqual(
                sorted(state.get("permissions", {})),
                [f"plug{index}.plugin" for index in range(8)],
                "each grant is a read-modify-write and must not drop another's",
            )

    def test_the_state_lock_file_is_not_the_state_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.mkdir(exist_ok=True)
            with plugins._plugin_state_lock(root):
                self.assertTrue((root / ".plugins-state.lock").exists())
            self.assertNotEqual(plugins.state_file(root).name, ".plugins-state.lock")


class InstallHardeningTests(unittest.TestCase):
    """PC-63: unique staging directory and a symlinked source refusal."""

    def test_a_symlinked_source_is_refused(self):
        if os.name == "nt":
            self.skipTest("creating symlinks needs Windows privileges")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            real = root / "real-plugin"
            real.mkdir()
            (real / "plugin.json").write_text(json.dumps(MANIFEST), encoding="utf-8")
            (real / "plugin.py").write_text(SOURCE, encoding="utf-8")
            link = root / "link-plugin"
            link.symlink_to(real, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "symlink"):
                plugins.install_plugin(link, root / "plugins")

    def test_staging_directories_are_unique_per_install(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "src"
            source.mkdir()
            (source / "plugin.json").write_text(json.dumps(MANIFEST), encoding="utf-8")
            (source / "plugin.py").write_text(SOURCE, encoding="utf-8")
            names = []
            real_mkdtemp = tempfile.mkdtemp

            def recording_mkdtemp(*args, **kwargs):
                path = real_mkdtemp(*args, **kwargs)
                names.append(path)
                return path

            with mock.patch.object(plugins.tempfile, "mkdtemp", side_effect=recording_mkdtemp):
                plugins.install_plugin(source, root / "plugins")
            self.assertTrue(names, "the install staging directory must be created uniquely")
            self.assertIn("hard.plugin", Path(names[-1]).name)

    def test_a_reinstall_after_a_partial_failure_keeps_the_old_package(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "src"
            source.mkdir()
            (source / "plugin.json").write_text(json.dumps(MANIFEST), encoding="utf-8")
            (source / "plugin.py").write_text(SOURCE, encoding="utf-8")
            installed = plugins.install_plugin(source, root / "plugins")
            destination = root / "plugins" / installed["id"]
            before = (destination / "plugin.py").read_text(encoding="utf-8")
            with mock.patch.object(plugins.shutil, "copytree", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    plugins.install_plugin(source, root / "plugins")
            self.assertEqual((destination / "plugin.py").read_text(encoding="utf-8"), before)
            leftovers = [path.name for path in (root / "plugins").iterdir() if ".installing" in path.name]
            self.assertEqual(leftovers, [], "a failed install must not leave staging directories behind")


class ManifestTypeTests(unittest.TestCase):
    """PC-64: a malformed package yields ValueError, never Attribute/TypeError."""

    def test_a_non_object_manifest_is_a_validation_error(self):
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / "bad.plugin"
            package.mkdir()
            for payload in ("[]", "\"text\"", "null", "3"):
                (package / "plugin.json").write_text(payload, encoding="utf-8")
                with self.assertRaises(ValueError):
                    plugins.read_manifest(package)

    def test_unhashable_hooks_and_scopes_are_validation_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / "bad.plugin"
            package.mkdir()
            (package / "plugin.py").write_text(SOURCE, encoding="utf-8")
            for hooks in ([[1]], [{"nested": True}], "before_launch"):
                (package / "plugin.json").write_text(
                    json.dumps({**MANIFEST, "hooks": hooks}), encoding="utf-8"
                )
                with self.assertRaises(ValueError):
                    plugins.read_manifest(package)
            (package / "plugin.json").write_text(json.dumps({
                **MANIFEST,
                "hooks": ["emulator"],
                "capabilities": {
                    "emulator_settings": [{
                        "emulator_id": "emu.one",
                        "schema": {"type": "object", "properties": {}},
                        "scopes": [{"unhashable": True}],
                    }],
                },
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                plugins.read_manifest(package)

    def test_list_plugins_survives_a_broken_package(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _package(root)
            broken = root / "broken.plugin"
            broken.mkdir()
            (broken / "plugin.json").write_text("[1, 2, 3]", encoding="utf-8")
            listed = {item["id"]: item for item in plugins.list_plugins(root)}
            self.assertTrue(listed["hard.plugin"]["valid"])
            self.assertFalse(listed["broken.plugin"]["valid"])

    def test_nan_and_infinite_settings_are_refused(self):
        schema = {"type": "object", "properties": {"ratio": {"type": "number", "minimum": 0, "maximum": 1}}}
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                plugins.validate_plugin_settings(schema, {"ratio": bad})
        self.assertEqual(plugins.validate_plugin_settings(schema, {"ratio": 0.5}), {"ratio": 0.5})

    def test_untyped_schema_constraints_are_rejected_at_manifest_time(self):
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / "bad.plugin"
            package.mkdir()
            (package / "plugin.py").write_text(SOURCE, encoding="utf-8")
            for field in (
                {"type": "string", "minLength": "3"},
                {"type": "string", "maxLength": {"nope": True}},
                {"type": "number", "minimum": "zero"},
                {"type": "number", "maximum": float("nan")},
            ):
                (package / "plugin.json").write_text(json.dumps({
                    **MANIFEST, "settings": {"type": "object", "properties": {"value": field}},
                }), encoding="utf-8")
                with self.assertRaises(ValueError):
                    plugins.read_manifest(package)

    def test_typed_schema_constraints_still_validate_values(self):
        schema = {
            "type": "object",
            "properties": {"name": {"type": "string", "minLength": 3, "maxLength": 6}},
        }
        with self.assertRaisesRegex(ValueError, "too short"):
            plugins.validate_plugin_settings(schema, {"name": "ab"})
        with self.assertRaisesRegex(ValueError, "too long"):
            plugins.validate_plugin_settings(schema, {"name": "abcdefg"})
        self.assertEqual(plugins.validate_plugin_settings(schema, {"name": "abcd"}), {"name": "abcd"})


class PluginProcessTests(unittest.TestCase):
    """PC-65: bounded plugin output and a protocol that prints cannot corrupt."""

    def test_a_flooding_plugin_is_killed_and_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _package(root, source=(
                "def before_launch(payload):\n"
                "    while True:\n"
                "        print('x' * 65536)\n"
            ))
            with mock.patch.dict(os.environ, {"OPENBOX_ALLOW_UNSANDBOXED_PLUGINS": "1"}), \
                    mock.patch.object(plugins, "MAX_PLUGIN_OUTPUT_V2", 256 * 1024):
                result, error = plugins.run_plugin_hook(root, "hard.plugin", "before_launch", {"args": []})
            self.assertIsNone(result)
            self.assertIn("exceeded the payload limit", error)

    def test_a_printing_plugin_still_returns_its_result(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _package(root, source=(
                "def before_launch(payload):\n"
                "    print('chatty plugin log line')\n"
                "    return {'ok': True}\n"
            ))
            with mock.patch.dict(os.environ, {"OPENBOX_ALLOW_UNSANDBOXED_PLUGINS": "1"}):
                result, error = plugins.run_plugin_hook(root, "hard.plugin", "before_launch", {"args": []})
            self.assertEqual(error, "")
            self.assertEqual(result, {"ok": True})

    def test_a_non_json_result_is_reported_not_crashed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _package(root, source=(
                "def before_launch(payload):\n"
                "    return {'blob': b'bytes'}\n"
            ))
            with mock.patch.dict(os.environ, {"OPENBOX_ALLOW_UNSANDBOXED_PLUGINS": "1"}):
                result, error = plugins.run_plugin_hook(root, "hard.plugin", "before_launch", {"args": []})
            self.assertIsNone(result)
            self.assertIn("not JSON serializable", error)

    def test_a_hook_timeout_is_still_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _package(root, source=(
                "import time\n"
                "def before_launch(payload):\n"
                "    time.sleep(30)\n"
                "    return payload\n"
            ))
            with mock.patch.dict(os.environ, {"OPENBOX_ALLOW_UNSANDBOXED_PLUGINS": "1"}):
                result, error = plugins.run_plugin_hook(
                    root, "hard.plugin", "before_launch", {"args": []}, timeout=1
                )
            self.assertIsNone(result)
            self.assertIn("timed out", error.lower())

    def test_the_runner_keeps_the_protocol_stream_private(self):
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory)
            (package / "plugin.py").write_text(
                "import sys\n"
                "def before_launch(payload):\n"
                "    print('redirected')\n"
                "    return {'stdout_is_stderr': sys.stdout is sys.stderr}\n",
                encoding="utf-8",
            )
            request = json.dumps({"id": "1", "type": "invoke", "hook": "before_launch", "payload": {}})
            completed = subprocess.run(
                [sys.executable, "-B", str(ROOT / "app" / "plugin_runner_v2.py"), str(package / "plugin.py")],
                input=request + "\n", capture_output=True, text=True, timeout=60, check=False,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertEqual(result.get("type"), "result", completed.stdout)
        self.assertIs(result["result"]["stdout_is_stderr"], True)
        self.assertIn("redirected", completed.stderr)


if __name__ == "__main__":
    unittest.main()
