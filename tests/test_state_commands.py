"""Tests for pkg.state.commands — extracted command validation and execution."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import unittest


class TestStateCommands(unittest.TestCase):
    def test_module_importable(self):
        import pkg.state.commands
        self.assertIsNotNone(pkg.state.commands)

    def test_clean_commands_exported(self):
        from pkg.state.commands import clean_commands
        self.assertTrue(callable(clean_commands))

    def test_clean_commands_valid(self):
        from pkg.state.commands import clean_commands
        result = clean_commands(["echo hello", "ls -la"])
        self.assertEqual(result, ["echo hello", "ls -la"])

    def test_clean_commands_strips_whitespace(self):
        from pkg.state.commands import clean_commands
        result = clean_commands(["  echo hello  ", "  ls -la  "])
        self.assertEqual(result, ["echo hello", "ls -la"])

    def test_clean_commands_filters_empty(self):
        from pkg.state.commands import clean_commands
        result = clean_commands(["echo hello", "", "  ", "ls -la"])
        self.assertEqual(result, ["echo hello", "ls -la"])

    def test_clean_commands_rejects_non_list(self):
        from pkg.state.commands import clean_commands
        with self.assertRaises(ValueError):
            clean_commands("not a list")

    def test_clean_commands_rejects_too_many(self):
        from pkg.state.commands import clean_commands
        with self.assertRaises(ValueError):
            clean_commands([f"cmd{i}" for i in range(26)])

    def test_run_configured_commands_exported(self):
        from pkg.state.commands import run_configured_commands
        self.assertTrue(callable(run_configured_commands))

    def test_run_configured_commands_reaps_exited_children(self):
        """RC-27: a detached command must not linger as a zombie."""
        from pkg.state import commands as commands_module

        created = []

        class FakeProc:
            def __init__(self):
                self.returncode = None

            def poll(self):
                return self.returncode

        def fake_popen(args, **kwargs):
            proc = FakeProc()
            created.append(proc)
            return proc

        state = {"settings": {"startup_commands": ["echo one", "echo two"]}}
        original = (
            commands_module.subprocess.Popen,
            commands_module.load_state,
            commands_module._LAUNCHED,
        )
        commands_module.subprocess.Popen = fake_popen
        commands_module.load_state = lambda: state
        commands_module._LAUNCHED = commands_module.deque(maxlen=32)
        try:
            commands_module.run_configured_commands("startup_commands")
            self.assertEqual(len(commands_module._LAUNCHED), 2)
            for proc in created:
                proc.returncode = 0
            # The next run polls and reaps the children that already exited.
            state["settings"]["shutdown_commands"] = []
            commands_module.run_configured_commands("shutdown_commands")
            self.assertEqual(len(commands_module._LAUNCHED), 0)
            # A still-running child is kept, so nothing is reaped twice.
            created[-1].returncode = None
            commands_module._LAUNCHED.append(created[-1])
            commands_module.run_configured_commands("shutdown_commands")
            self.assertEqual(len(commands_module._LAUNCHED), 1)
        finally:
            (
                commands_module.subprocess.Popen,
                commands_module.load_state,
                commands_module._LAUNCHED,
            ) = original

    def test_webapp_state_re_exports(self):
        """from webapp_state import X still works for moved functions."""
        import webapp_state
        from pkg.state.commands import clean_commands, run_configured_commands
        self.assertIs(webapp_state.clean_commands, clean_commands)
        self.assertIs(webapp_state.run_configured_commands, run_configured_commands)


if __name__ == "__main__":
    unittest.main()
