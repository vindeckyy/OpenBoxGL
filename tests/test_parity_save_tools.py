"""Regression tests for pkg.parity.parity_save_tools command construction."""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))

import pkg.parity  # noqa: E402,F401
from pkg.parity.parity_save_tools import run_hoard, run_ludusavi  # noqa: E402


class LudusaviCommandTests(unittest.TestCase):
    def _capture(self, **kwargs):
        seen = {}

        def run(command, **_kw):
            seen["command"] = command
            return mock.Mock(returncode=0, stdout="{}", stderr="")

        run_ludusavi(which=lambda name: "/usr/bin/ludusavi", run=run, **kwargs)
        return seen["command"]

    def test_dash_prefixed_game_name_is_not_an_option(self):
        command = self._capture(action="restore", game_name="--path=/tmp/evil", path="/backups")
        self.assertEqual(command[-2:], ["--", "--path=/tmp/evil"])
        self.assertLess(command.index("--path"), command.index("--"))

    def test_no_separator_without_game_name(self):
        command = self._capture(action="backups")
        self.assertNotIn("--", command)


class HoardCommandTests(unittest.TestCase):
    def _run_hoard(self, **kwargs):
        seen = {}

        def run(command, **_kw):
            seen["command"] = command
            return mock.Mock(returncode=0, stdout="Hoard finished", stderr="")

        run_hoard(which=lambda name: "/usr/bin/hoard", run=run, **kwargs)
        return seen["command"]

    def test_separator_precedes_the_game_name(self):
        command = self._run_hoard(action="restore", game_name="Chrono Trigger")
        self.assertEqual(command, ["/usr/bin/hoard", "restore", "--", "Chrono Trigger"])

    def test_dash_prefixed_game_name_is_rejected(self):
        calls = []

        def run(command, **_kw):
            calls.append(command)
            return mock.Mock(returncode=0, stdout="", stderr="")

        for name in ("--config-file=/tmp/attacker.toml", "--hoards-root=/tmp/pwn", "--help", "-h", "-"):
            with self.assertRaises(ValueError, msg=name) as raised:
                run_hoard(which=lambda _name: "/usr/bin/hoard", run=run, action="backup", game_name=name)
            self.assertIn("must not start with '-'", str(raised.exception))
        self.assertEqual(calls, [])

    def test_control_characters_are_rejected(self):
        for name in ("Chrono\x00Trigger", "Chrono\nTrigger", "Chrono\x85Trigger"):
            with self.assertRaises(ValueError, msg=repr(name)) as raised:
                run_hoard(
                    which=lambda _name: "/usr/bin/hoard",
                    run=mock.Mock(return_value=mock.Mock(returncode=0, stdout="", stderr="")),
                    action="backup",
                    game_name=name,
                )
            self.assertIn("must not contain control characters", str(raised.exception))

    def test_list_and_nameless_actions_keep_their_arguments(self):
        self.assertEqual(self._run_hoard(action="list", game_name="--help"), ["/usr/bin/hoard", "list"])
        self.assertEqual(self._run_hoard(action="backup"), ["/usr/bin/hoard", "backup"])


class HoardRouteTests(unittest.TestCase):
    """POST /api/save-tools/hoard must never forward an option-like name."""

    def setUp(self):
        from handlers.data import DataHandlers

        self.handler = object.__new__(DataHandlers)
        self.handler.send_json = mock.Mock()
        patcher = mock.patch("pkg.parity.parity_save_tools.which_tool", return_value="/usr/bin/hoard")
        patcher.start()
        self.addCleanup(patcher.stop)
        settings = mock.patch(
            "handlers.data.load_state_view",
            return_value={"settings": {"save_management_enabled": True}},
        )
        settings.start()
        self.addCleanup(settings.stop)

    def test_request_supplied_name_is_rejected(self):
        with mock.patch("subprocess.Popen") as popen:
            with self.assertRaises(ValueError):
                self.handler.run_hoard_tool({"action": "backup", "name": "--config-file=/tmp/attacker.toml"})
        popen.assert_not_called()
        self.handler.send_json.assert_not_called()

    def test_imported_game_title_is_rejected(self):
        with mock.patch("handlers.data.load_state", return_value={"games": []}), \
             mock.patch("handlers.data.game_from_payload", return_value={"name": "--hoards-root=/tmp/pwn"}), \
             mock.patch("subprocess.Popen") as popen:
            with self.assertRaises(ValueError):
                self.handler.run_hoard_tool({"action": "backup", "id": 0})
        popen.assert_not_called()
        self.handler.send_json.assert_not_called()

    def test_save_management_disabled_blocks_the_tool(self):
        from api_errors import BadRequest

        with mock.patch(
            "handlers.data.load_state_view",
            return_value={"settings": {"save_management_enabled": False}},
        ), mock.patch("pkg.parity.parity_save_tools.run_hoard") as run_hoard, \
             mock.patch("pkg.parity.parity_save_tools.run_ludusavi") as run_ludusavi:
            for call in (
                lambda: self.handler.run_hoard_tool({"action": "backup", "name": "Chrono Trigger"}),
                lambda: self.handler.run_ludusavi_tool({"action": "backup", "name": "Chrono Trigger"}),
            ):
                with self.assertRaises(BadRequest):
                    call()
        run_hoard.assert_not_called()
        run_ludusavi.assert_not_called()
        self.handler.send_json.assert_not_called()


if __name__ == "__main__":
    unittest.main()
