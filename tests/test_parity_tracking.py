#!/usr/bin/env python3
"""Regression tests for wrapper tracking, reattachment identity, and dedupe."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "app"))

import webapp_state  # noqa: E402
from api_errors import Conflict  # noqa: E402
from pkg.parity import parity_tracking  # noqa: E402
from pkg.state import launch  # noqa: E402


class _ExitedProcess:
    pid = 1

    def poll(self):
        return 0

    def wait(self):
        raise AssertionError("a wrapper exit must not end child tracking")


class WrapperTrackingTests(unittest.TestCase):
    def test_wrapper_exit_keeps_tracking_a_live_child(self):
        process = _ExitedProcess()
        with mock.patch.object(parity_tracking, "find_pids_in_folder", return_value=[2]), \
                mock.patch.object(parity_tracking, "_alive", side_effect=[True, False]):
            result = parity_tracking.wait_for_exit(
                process,
                {"install_dir": "/fake"},
                {"tracking_mode": "folder", "tracking_frequency": 0.01},
                max_tracking_duration=1,
            )
        self.assertEqual(result.exit_code, 0)
        self.assertFalse(result.timed_out)


class ReattachmentTests(unittest.TestCase):
    def test_reattachment_rejects_a_reused_pid(self):
        pid = os.getpid()
        session = {
            "pid": pid,
            "proc_start_time": "original-start",
            "command_fingerprint": "game --flag",
        }
        with mock.patch.object(webapp_state, "_read_proc_start_time", return_value="new-start"), \
                mock.patch.object(webapp_state, "_read_proc_cmdline", return_value="game --flag"):
            self.assertFalse(launch._verify_process_identity(session))
        with mock.patch.object(webapp_state, "_read_proc_start_time", return_value="original-start"), \
                mock.patch.object(webapp_state, "_read_proc_cmdline", return_value="game --flag"):
            self.assertTrue(launch._verify_process_identity(session))

    def test_a_second_launch_is_refused_while_the_first_is_pending(self):
        saved = dict(launch.PENDING_LAUNCHES)
        launch.PENDING_LAUNCHES.clear()
        try:
            launch._reserve_launch("game-1", "launch-1", game_name="Game")
            with self.assertRaises(Conflict) as raised:
                launch._reserve_launch("game-1", "launch-2", game_name="Game")
            self.assertEqual(raised.exception.code, "LAUNCH_ALREADY_ACTIVE")
            self.assertEqual(raised.exception.detail["state"], "pending")
        finally:
            launch.PENDING_LAUNCHES.clear()
            launch.PENDING_LAUNCHES.update(saved)


class ResolveModeFallbackTests(unittest.TestCase):
    """PP-194: a blank per-game field must not shadow the global tracking setting."""

    def test_blank_per_game_fields_fall_back_to_the_global_setting(self):
        settings = {"tracking_delay": 15, "tracking_frequency": 5}
        for game in ({"tracking_delay": None, "tracking_frequency": None},
                     {"tracking_delay": "", "tracking_frequency": ""},
                     {"tracking_delay": "   ", "tracking_frequency": "  "},
                     {"tracking_delay": None, "tracking_frequency": ""}):
            config = parity_tracking.resolve_mode(game, settings)
            self.assertEqual(config["delay"], 15, game)
            self.assertEqual(config["frequency"], 5.0, game)

    def test_explicit_per_game_values_still_win(self):
        config = parity_tracking.resolve_mode(
            {"tracking_delay": 30, "tracking_frequency": 4},
            {"tracking_delay": 15, "tracking_frequency": 5},
        )
        self.assertEqual(config["delay"], 30)
        self.assertEqual(config["frequency"], 4.0)

    def test_explicit_zero_is_an_override_not_an_absence(self):
        config = parity_tracking.resolve_mode(
            {"tracking_delay": 0, "tracking_frequency": 0},
            {"tracking_delay": 15, "tracking_frequency": 5},
        )
        self.assertEqual(config["delay"], 0)
        self.assertEqual(config["frequency"], 2.0)  # 0 is clamped to the 0.5 floor

    def test_unset_everywhere_uses_the_hard_defaults(self):
        config = parity_tracking.resolve_mode({}, {})
        self.assertEqual(config["delay"], 0)
        self.assertEqual(config["frequency"], 2.0)


if __name__ == "__main__":
    unittest.main()
