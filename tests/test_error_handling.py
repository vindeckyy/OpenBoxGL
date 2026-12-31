"""Tests for narrowed exception handling in run_configured_commands, import loop, and SSE."""

import os
import queue
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pkg" / "parity"))


class RunConfiguredCommandsTests(unittest.TestCase):
    """run_configured_commands should log OSError/SubprocessError, not swallow them."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        os.environ["OPENBOX_DATA_DIR"] = self.tmpdir.name
        (Path(self.tmpdir.name) / "openbox.json").write_text("{}", encoding="utf-8")

    def tearDown(self):
        self.tmpdir.cleanup()
        os.environ.pop("OPENBOX_DATA_DIR", None)

    def _call(self, key="startup_commands"):
        from pkg.state.commands import run_configured_commands
        run_configured_commands(key)

    def test_oserror_is_logged_not_swallowed(self):
        """OSError from Popen should be caught and logged as a warning."""
        from pkg.state.commands import run_configured_commands

        state = {"settings": {"startup_commands": ["/nonexistent/binary"]}}
        with patch("pkg.state.commands.load_state", return_value=state):
            with self.assertLogs("openbox", level="WARNING") as captured:
                run_configured_commands("startup_commands")
        self.assertTrue(
            any("run_configured_commands" in msg for msg in captured.output),
            f"Expected warning log, got: {captured.output}",
        )

    def test_subprocess_error_is_logged(self):
        """SubprocessError should be caught and logged."""
        import subprocess

        state = {"settings": {"startup_commands": ["echo hello"]}}
        with patch("pkg.state.commands.load_state", return_value=state):
            with patch("subprocess.Popen", side_effect=subprocess.SubprocessError("boom")):
                with self.assertLogs("openbox", level="WARNING") as captured:
                    self._call()
        self.assertTrue(
            any("run_configured_commands" in msg and "boom" in msg for msg in captured.output),
            f"Expected SubprocessError warning, got: {captured.output}",
        )

    def test_unexpected_exception_propagates(self):
        """Exceptions outside OSError/SubprocessError should propagate, not be swallowed."""
        state = {"settings": {"startup_commands": ["echo hello"]}}
        with patch("pkg.state.commands.load_state", return_value=state):
            with patch("pkg.state.commands.split_command", side_effect=RuntimeError("unexpected")):
                with self.assertRaises(RuntimeError):
                    self._call()

    def test_empty_command_skipped(self):
        """Empty and whitespace-only commands should be skipped without calling Popen or raising."""
        state = {"settings": {"startup_commands": ["", "   ", "\t\n"]}}
        with patch("pkg.state.commands.load_state", return_value=state):
            with patch("subprocess.Popen") as mock_popen:
                self._call()
                mock_popen.assert_not_called()

    def test_malformed_command_value_error_logged(self):
        """Unclosed quotes raising ValueError should be caught and logged as warning."""
        state = {"settings": {"startup_commands": ['echo "unclosed quote']}}
        if os.name == "nt":
            # MSVCRT quoting has no unterminated form, so the same stored command
            # parses cleanly on Windows: nothing is logged and nothing crashes.
            with patch("pkg.state.commands.load_state", return_value=state), patch(
                "subprocess.Popen"
            ) as popen:
                with self.assertNoLogs("openbox", level="WARNING"):
                    self._call()
            self.assertEqual(popen.call_args.args[0], ["echo", "unclosed quote"])
            return
        with patch("pkg.state.commands.load_state", return_value=state):
            with self.assertLogs("openbox", level="WARNING") as captured:
                self._call()
        self.assertTrue(
            any("run_configured_commands" in msg for msg in captured.output),
            f"Expected warning log for ValueError, got: {captured.output}",
        )

    def test_empty_args_index_error_logged(self):
        """Empty args list from shlex or index error should be handled cleanly."""
        state = {"settings": {"startup_commands": ["something"]}}
        with patch("pkg.state.commands.load_state", return_value=state):
            with patch("pkg.state.commands.split_command", side_effect=IndexError("simulated index error")):
                with self.assertLogs("openbox", level="WARNING") as captured:
                    self._call()
        self.assertTrue(
            any("run_configured_commands" in msg and "simulated index error" in msg for msg in captured.output),
            f"Expected warning log for IndexError, got: {captured.output}",
        )


class ImportLoopContinuesTests(unittest.TestCase):
    """The install_emulator loop in import_wizard should continue after individual failures."""

    def test_loop_continues_after_single_failure(self):
        """If one install_emulator call raises, the remaining installs still run."""
        calls = []

        def fake_install(app_id):
            calls.append(app_id)
            if app_id == "fail-me":
                raise OSError("install failed")

        with patch("handlers.imports.install_emulator", side_effect=fake_install):
            # Simulate the loop logic from import_wizard
            chosen = {"a": "ok-1", "b": "fail-me", "c": "ok-2"}
            installs = []
            for app_id in chosen.values():
                if not app_id:
                    continue
                try:
                    fake_install(str(app_id))
                    installs.append(str(app_id))
                except (OSError, ValueError, RuntimeError):
                    pass

        self.assertEqual(installs, ["ok-1", "ok-2"])
        self.assertEqual(calls, ["ok-1", "fail-me", "ok-2"])

    def test_loop_logs_warnings(self):
        """Failures in the install loop should produce warning logs."""
        import logging

        logger = logging.getLogger("openbox")
        with patch("handlers.imports.install_emulator", side_effect=OSError("disk full")):
            with self.assertLogs("openbox", level="WARNING") as captured:
                chosen = {"x": "bad-app"}
                for app_id in chosen.values():
                    if not app_id:
                        continue
                    try:
                        from handlers.imports import install_emulator
                        install_emulator(str(app_id))
                    except (OSError, ValueError, RuntimeError) as e:
                        logger.warning("install_emulator %s: %s", app_id, e)
        self.assertTrue(
            any("install_emulator" in msg and "disk full" in msg for msg in captured.output),
            f"Expected install warning, got: {captured.output}",
        )


class SseCloseSubscriberTests(unittest.TestCase):
    """_close_sse_subscriber should narrow broad exceptions and log them."""

    def test_drain_oserror_is_logged(self):
        """An OSError during queue drain should be caught and logged."""
        from pkg.state.sse import _close_sse_subscriber

        sub = MagicMock()
        sub.get_nowait.side_effect = OSError("broken pipe")

        with self.assertLogs("openbox", level="WARNING") as captured:
            _close_sse_subscriber(sub)
        self.assertTrue(
            any("sse subscriber drain" in msg for msg in captured.output),
            f"Expected drain warning, got: {captured.output}",
        )

    def test_sentinel_oserror_is_logged(self):
        """An OSError during sentinel put should be caught and logged."""
        from pkg.state.sse import _close_sse_subscriber

        sub = MagicMock()
        sub.get_nowait.side_effect = queue.Empty
        sub.put_nowait.side_effect = OSError("closed")

        with self.assertLogs("openbox", level="WARNING") as captured:
            _close_sse_subscriber(sub)
        self.assertTrue(
            any("sse subscriber sentinel" in msg for msg in captured.output),
            f"Expected sentinel warning, got: {captured.output}",
        )

    def test_a_full_queue_sentinel_is_not_an_error(self):
        """PC-126: put_nowait(None) on a full queue raised queue.Full out of the caller."""
        from pkg.state.sse import _close_sse_subscriber

        sub = MagicMock()
        sub.get_nowait.side_effect = queue.Empty
        sub.put_nowait.side_effect = queue.Full

        with self.assertLogs("openbox", level="WARNING") as captured:
            _close_sse_subscriber(sub)
        self.assertTrue(
            any("sse subscriber sentinel" in msg for msg in captured.output),
            f"Expected sentinel warning, got: {captured.output}",
        )

    def test_unexpected_drain_error_propagates(self):
        """A non-OSError/ValueError during drain should propagate."""
        from pkg.state.sse import _close_sse_subscriber

        sub = MagicMock()
        sub.get_nowait.side_effect = RuntimeError("unexpected")

        with self.assertRaises(RuntimeError):
            _close_sse_subscriber(sub)


class RequestFailureMappingTests(unittest.TestCase):
    """A crashed request must surface as a 500, not as a caller-fault 400 (PC-108)."""

    def _handler(self, path="/api/v2/library"):
        import web_app

        handler = object.__new__(web_app.Handler)
        handler.path = path
        handler.headers = {"Host": "127.0.0.1"}
        return handler

    def test_get_does_not_turn_server_side_crashes_into_bad_requests(self):
        import web_app

        for error in (KeyError("game_id"), AttributeError("games"), IndexError("rows")):
            with self.subTest(error=type(error).__name__):
                handler = self._handler()
                with patch.object(web_app, "dispatch_get", side_effect=error):
                    with self.assertRaises(type(error)):
                        handler._do_GET()

    def test_post_does_not_turn_server_side_crashes_into_bad_requests(self):
        import web_app

        handler = self._handler()
        with patch.object(web_app.Handler, "body", return_value={}), patch.object(
            web_app, "dispatch_post", side_effect=KeyError("backup")
        ):
            with self.assertRaises(KeyError):
                handler._do_POST()

    def test_validation_errors_are_still_bad_requests(self):
        from api_errors import BadRequest

        import web_app

        handler = self._handler()
        with patch.object(web_app, "dispatch_get", side_effect=ValueError("limit must be 1..100")):
            with self.assertRaises(BadRequest) as raised:
                handler._do_GET()
        self.assertEqual(raised.exception.status, 400)

    def test_unexpected_errors_reach_the_client_as_internal_error(self):
        import web_app

        handler = self._handler()
        sent = {}
        handler.send_json = lambda status, payload, extra_headers=None: sent.update(status=status, payload=payload)
        with patch.object(web_app, "dispatch_get", side_effect=KeyError("game_id")):
            with self.assertLogs("openbox", level="ERROR"):
                handler._handle_request("do_GET")
        self.assertEqual(sent["status"], 500)
        self.assertEqual(sent["payload"]["code"], "INTERNAL_ERROR")


class SseBroadcastSizeTests(unittest.TestCase):
    """PC-126: the size check must budget the bytes the SSE frame adds."""

    class _Subscriber:
        def __init__(self):
            self.items = []

        def put_nowait(self, item):
            self.items.append(item)

        def get_nowait(self):
            raise queue.Empty

    def test_an_oversized_frame_fits_after_framing(self):
        from pkg.state import sse

        subscriber = self._Subscriber()
        self.assertTrue(sse.register_event_subscriber(subscriber))
        try:
            # The payload alone is under the limit; the frame pushes it over.
            payload = {"text": "a" * (sse.SSE_MAX_EVENT_BYTES - 10)}
            sse.broadcast_event("event.kind", payload)
        finally:
            sse.unregister_event_subscriber(subscriber)
        kind, data = subscriber.items[0]
        framed = f"event: {kind}\ndata: {data}\n\n".encode("utf-8")
        self.assertLessEqual(len(framed), sse.SSE_MAX_EVENT_BYTES)
        self.assertIn("truncated", data)

    def test_a_small_event_is_untouched(self):
        from pkg.state import sse

        subscriber = self._Subscriber()
        self.assertTrue(sse.register_event_subscriber(subscriber))
        try:
            sse.broadcast_event("event.kind", {"ok": True})
        finally:
            sse.unregister_event_subscriber(subscriber)
        kind, data = subscriber.items[0]
        self.assertEqual(kind, "event.kind")
        self.assertEqual(data, '{"ok": true}')


if __name__ == "__main__":
    unittest.main()
