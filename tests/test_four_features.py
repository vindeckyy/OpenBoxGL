"""Contract tests for queue, tags, notifications, and webhook primitives."""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import automation

from automation import EVENT_TYPES, build_event, sign_event, validate_webhook
from catalog import apply_tag_changes, bulk_update, normalize_tags, tag_counts
from notifications import add_notification, clear, mark_read, unread_count
from play_queue import advance, enqueue, normalize_queue, remove, reorder, resolve_queue


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.state = {"games": [
            {"game_id": "g1", "name": "Alpha", "platform": "PC", "path": "/bin/true"},
            {"game_id": "g2", "name": "Beta", "path": ""},
            {"game_id": "g3", "name": "Gamma", "path": "/bin/true"},
        ], "queue": []}

    def test_enqueue_resolve_advance_and_remove(self):
        enqueue(self.state, ["g1", "g2", "g3"], note="later")
        resolved = resolve_queue(self.state)
        self.assertEqual([item["name"] for item in resolved], ["Alpha", "Beta", "Gamma"])
        self.assertEqual(advance(self.state)["game_id"], "g1")
        self.assertEqual(advance(self.state, "g1")["game_id"], "g3")
        self.assertEqual(remove(self.state, ["g2"]), 1)

    def test_advance_persists_skips_before_returning_valid_item(self):
        # Skip flags recorded while scanning must reach state even when a
        # later valid entry is returned.
        state = {"games": [
            {"game_id": "g1", "name": "Broken", "path": ""},
            {"game_id": "g2", "name": "OK", "path": "/bin/true"},
        ], "queue": [
            {"game_id": "g1", "skip": False},
            {"game_id": "g2", "skip": False},
        ]}
        self.assertEqual(advance(state)["game_id"], "g2")
        self.assertTrue(state["queue"][0]["skip"])
        self.assertFalse(state["queue"][1]["skip"])

    def test_resolve_queue_path_exists_checks_filesystem(self):
        with tempfile.TemporaryDirectory() as directory:
            real = Path(directory) / "real.iso"
            real.write_bytes(b"x")
            state = {"games": [
                {"game_id": "g1", "path": str(real)},
                {"game_id": "g2", "path": "/does/not/exist.iso"},
            ], "queue": [{"game_id": "g1"}, {"game_id": "g2"}]}
            resolved = resolve_queue(state)
            self.assertTrue(resolved[0]["path_exists"])
            self.assertFalse(resolved[1]["path_exists"])

    def test_reorder_rejects_partial_queue(self):
        enqueue(self.state, ["g1", "g3"])
        with self.assertRaises(ValueError):
            reorder(self.state, ["g1"])
        reorder(self.state, ["g3", "g1"])
        self.assertEqual([item["game_id"] for item in self.state["queue"]], ["g3", "g1"])

    def test_normalize_queue_bounds_and_types(self):
        self.assertEqual(normalize_queue("bad"), [])
        self.assertEqual(normalize_queue([{"game_id": "", "note": "x"}, {"game_id": "g1"}])[0]["game_id"], "g1")

    def test_malformed_queue_arguments_raise_value_error_not_type_error(self):
        """PC-112: a bare string/int/list-of-non-strings used to reach set()/sorted()/int()."""
        enqueue(self.state, ["g1", "g2"])
        for game_ids in ("g1", 5, {"g1": True}, ["g1", 7], [None], [""]):
            with self.subTest(game_ids=game_ids):
                with self.assertRaises(ValueError):
                    enqueue(self.state, game_ids)
                with self.assertRaises(ValueError):
                    remove(self.state, game_ids)
        for ordered in ("g2", 5, ["g1", 7], [{}]):
            with self.subTest(ordered=ordered):
                with self.assertRaises(ValueError):
                    reorder(self.state, ordered)
        # Nothing was removed by the rejected calls.
        self.assertEqual([item["game_id"] for item in self.state["queue"]], ["g1", "g2"])

    def test_enqueue_position_refuses_bools_and_non_numbers(self):
        """PC-112: position=True was index 1, and position="x"/Infinity raised TypeError/OverflowError."""
        for position in (True, False, "1", "abc", float("inf"), 1.5, [1]):
            with self.subTest(position=position):
                with self.assertRaises(ValueError):
                    enqueue(self.state, ["g1"], position=position)
        self.assertEqual(self.state["queue"], [])
        enqueue(self.state, ["g1"], position=0)
        enqueue(self.state, ["g2"], position=2)
        self.assertEqual([item["game_id"] for item in self.state["queue"]], ["g1", "g2"])

    def test_remove_with_a_bare_string_does_not_drop_every_prefix_entry(self):
        """PC-112: remove(state, "g1") iterated the string and deleted by character."""
        enqueue(self.state, ["g1", "g2", "g3"])
        with self.assertRaises(ValueError):
            remove(self.state, "g1")
        self.assertEqual(len(self.state["queue"]), 3)
        self.assertEqual(remove(self.state, ["g1"]), 1)
        self.assertEqual([item["game_id"] for item in self.state["queue"]], ["g2", "g3"])


class TagTests(unittest.TestCase):
    def test_normalization_and_case_insensitive_changes(self):
        self.assertEqual(normalize_tags(["  RPG  ", "rpg", "Action"]), ["RPG", "Action"])
        game = {"tags": ["RPG", "Story"]}
        self.assertTrue(apply_tag_changes(game, add=["rpg", "Arcade"], remove=["story"]))
        self.assertEqual(game["tags"], ["RPG", "Arcade"])

    def test_bulk_tags_and_counts_ignore_hidden_games(self):
        games = [{"game_id": "g1", "tags": ["RPG"]}, {"game_id": "g2", "tags": ["rpg", "Arcade"]}, {"game_id": "g3", "tags": ["Hidden"], "hidden": True}]
        self.assertEqual(bulk_update(games, ["g1"], {"tags_add": ["Arcade"]}), 1)
        self.assertEqual(tag_counts(games), [{"tag": "Arcade", "count": 2}, {"tag": "RPG", "count": 2}])


class NotificationTests(unittest.TestCase):
    def test_dedupe_read_and_clear(self):
        state = {"notifications": []}
        first = add_notification(state, kind="webhook", level="error", title="Failed", body="x", dedupe_key="evt-1", now="2026-01-01T00:00:00+00:00")
        second = add_notification(state, kind="webhook", level="error", title="Failed", body="y", dedupe_key="evt-1", now="2026-01-01T00:00:01+00:00")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(unread_count(state), 1)
        mark_read(state)
        self.assertEqual(unread_count(state), 0)
        clear(state)
        self.assertEqual(state["notifications"], [])

    def test_null_feed_is_tolerated(self):
        # A persisted ``"notifications": null`` used to raise TypeError from
        # iterating None in all three helpers.
        state = {"notifications": None}
        self.assertEqual(unread_count(state), 0)
        mark_read(state)
        self.assertIsInstance(state["notifications"], list)
        state = {"notifications": None}
        clear(state, ["nt-1"])
        self.assertEqual(state["notifications"], [])
        # A missing key is fine too.
        self.assertEqual(unread_count({}), 0)
        mark_read({})
        clear({}, ["nt-1"])


class WebhookTests(unittest.TestCase):
    def test_delivery_uses_injected_clock_for_retry_timing(self):
        from automation import WebhookDispatcher
        calls = []

        def clock():
            calls.append(1)
            return len(calls) * 10.0

        def opener(request, timeout=0):
            # Always retryable: forces the retry sleep path.
            return type("Response", (), {
                "status": 429,
                "headers": {"Retry-After": ""},
                "__enter__": lambda self: self,
                "__exit__": lambda self, *_: False,
            })()

        results = []
        dispatcher = WebhookDispatcher(
            on_result=lambda *args: results.append(args),
            opener=opener,
            resolver=lambda host: ["93.184.216.34"],
            clock=clock,
            max_workers=1,
        )
        waits = []
        real_wait = WebhookDispatcher._wait_before_retry

        def recording_wait(instance, attempt_index, retry_after=None):
            waits.append(attempt_index)
            return real_wait(instance, attempt_index, retry_after)

        with mock.patch.object(WebhookDispatcher, "_wait_before_retry", recording_wait), \
                mock.patch.object(automation.LOGGER, "warning"):
            self.assertTrue(dispatcher.enqueue(
                [{"id": "w1", "url": "https://example.com/hook", "events": ["library.changed"], "enabled": True, "attempts": 2, "timeout": 1, "secret": ""}],
                build_event("library.changed", {"action": "add", "count": 1}),
            ))
            dispatcher.start()
            for _ in range(200):
                if results:
                    break
                time.sleep(0.01)
            dispatcher.shutdown(wait_seconds=1)
        # The worker may finish the final attempt during shutdown.
        for _ in range(200):
            if results:
                break
            time.sleep(0.01)
        self.assertEqual(len(results), 1, "one terminal on_result per envelope")
        # The injected clock must have been read around the retry wait, and the
        # wait must go through the interruptible helper rather than time.sleep.
        self.assertGreaterEqual(len(calls), 2, "the retry wait must bracket the injected clock")
        self.assertEqual(waits, [0], "retryable responses must back off exactly once here")

    def _dispatcher(self, opener, results, *, attempts=2, clock=None):
        from automation import WebhookDispatcher
        dispatcher = WebhookDispatcher(
            on_result=lambda *args: results.append(args),
            opener=opener,
            resolver=lambda host: ["93.184.216.34"],
            clock=clock or time.monotonic,
            max_workers=1,
        )
        dispatcher.enqueue(
            [{"id": "w1", "url": "https://example.com/hook", "events": ["library.changed"],
              "enabled": True, "attempts": attempts, "timeout": 1, "secret": ""}],
            build_event("library.changed", {"action": "add", "count": 1}),
        )
        return dispatcher

    def _run_until_result(self, dispatcher, results, timeout=5.0):
        deadline = time.monotonic() + timeout
        while not results and time.monotonic() < deadline:
            time.sleep(0.01)
        dispatcher.shutdown(wait_seconds=2)
        for _ in range(500):
            if results:
                break
            time.sleep(0.01)
        return results

    def test_a_transport_error_backs_off_before_retrying(self):
        # OSError/TimeoutError used to `continue` straight into the next
        # attempt, turning the configured backoff into a tight retry loop.
        from automation import WebhookDispatcher
        responses = [OSError("connection reset")]

        def opener(request, timeout=0):
            if responses:
                raise responses.pop(0)
            return type("Response", (), {
                "status": 200,
                "headers": {},
                "__enter__": lambda self: self,
                "__exit__": lambda self, *_: False,
            })()

        results = []
        dispatcher = self._dispatcher(opener, results)
        waits = []
        real_wait = WebhookDispatcher._wait_before_retry

        def recording_wait(instance, attempt_index, retry_after=None):
            waits.append((attempt_index, retry_after))
            return real_wait(instance, attempt_index, retry_after)

        with mock.patch.object(WebhookDispatcher, "_wait_before_retry", recording_wait):
            dispatcher.start()
            self._run_until_result(dispatcher, results)
        self.assertEqual(waits, [(0, None)], "a transport failure must back off before the retry")
        self.assertEqual(len(results), 1)
        status, error, _sent_at, terminal = results[0][2], results[0][3], results[0][4], results[0][5]
        self.assertEqual(status, 200, "the retry succeeded and must be reported as such")
        self.assertEqual(error, "")
        self.assertIs(terminal, True)

    def test_a_failed_attempt_does_not_inherit_the_previous_status(self):
        # attempt 1 -> retryable 503, attempt 2 -> socket error. The report used
        # to say "503" for a request that never got a response.
        def opener(request, timeout=0):
            if opener.calls == 0:
                opener.calls += 1
                return type("Response", (), {
                    "status": 503,
                    "headers": {"Retry-After": ""},
                    "__enter__": lambda self: self,
                    "__exit__": lambda self, *_: False,
                })()
            opener.calls += 1
            raise OSError("connection reset by peer")

        opener.calls = 0
        results = []
        dispatcher = self._dispatcher(opener, results)
        with mock.patch.object(automation, "_attempt_delay", return_value=0.0):
            dispatcher.start()
            self._run_until_result(dispatcher, results)
        self.assertEqual(len(results), 1)
        status, error = results[0][2], results[0][3]
        self.assertIsNone(status, "a socket error must not be reported with the previous HTTP status")
        self.assertIn("connection reset", error)

    def test_a_non_list_events_value_does_not_match_every_event(self):
        dispatcher = automation.WebhookDispatcher(on_result=lambda *args: None, max_workers=1)
        self.assertTrue(dispatcher.enqueue(
            [{"id": "w1", "url": "https://example.com/hook", "events": "library.changed", "enabled": True}],
            build_event("library.changed", {"action": "add", "count": 1}),
        ))
        self.assertEqual(dispatcher._queue.qsize(), 0, "a non-list events value must match nothing")

    def test_shutdown_interrupts_a_retry_wait(self):
        # A 30 s Retry-After used to stall shutdown for its whole duration.
        def opener(request, timeout=0):
            raise OSError("connection reset")

        results = []
        dispatcher = self._dispatcher(opener, results, attempts=3)
        with mock.patch.object(automation, "_attempt_delay", return_value=30.0):
            dispatcher.start()
            deadline = time.monotonic() + 5
            while not dispatcher._queue.empty() and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.05)  # let the worker enter its backoff wait
            started = time.monotonic()
            dispatcher.shutdown(wait_seconds=5)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0, f"shutdown waited {elapsed:.1f}s for a retry sleep")

    def test_private_and_mixed_dns_answers_are_rejected(self):
        config = {"url": "https://webhook.example", "events": [EVENT_TYPES[0]]}
        for address in ("10.0.0.1", "172.16.0.1", "192.168.1.1", "127.0.0.1", "fd00::1"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                validate_webhook(config, resolver=lambda host, address=address: [address])
        with self.assertRaises(ValueError):
            validate_webhook(
                config,
                resolver=lambda host: ["93.184.216.34", "10.0.0.1"],
            )

    def test_redirect_response_is_terminal_and_not_followed(self):
        calls = []

        def opener(request, timeout=0):
            calls.append(request.full_url)
            return type("Response", (), {
                "status": 302,
                "headers": {},
                "__enter__": lambda self: self,
                "__exit__": lambda self, *_: False,
                "read": lambda self, *_: b"",
            })()

        result = automation.test_ping(
            {"url": "https://webhook.example/hook", "events": [EVENT_TYPES[0]]},
            resolver=lambda host: ["93.184.216.34"],
            opener=opener,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], 302)
        self.assertEqual(len(calls), 1)

    def test_success_status_range_does_not_record_error(self):
        results = []

        def opener(request, timeout=0):
            return type("Response", (), {
                "status": 201,
                "headers": {},
                "__enter__": lambda self: self,
                "__exit__": lambda self, *_: False,
            })()

        dispatcher = automation.WebhookDispatcher(
            on_result=lambda *args: results.append(args),
            opener=opener,
            resolver=lambda host: ["93.184.216.34"],
            max_workers=1,
        )
        dispatcher.enqueue(
            [{"id": "w1", "url": "https://webhook.example/hook", "events": ["library.changed"], "enabled": True}],
            build_event("library.changed", {"action": "add"}),
        )
        dispatcher.start()
        for _ in range(200):
            if results:
                break
            time.sleep(0.01)
        dispatcher.shutdown(wait_seconds=1)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][2:4], (201, ""))

    def test_queue_overflow_does_not_partially_enqueue_matching_configs(self):
        from automation import WebhookDispatcher

        dispatcher = WebhookDispatcher(on_result=lambda *args: None, max_pending=1)
        configs = [
            {"id": "w1", "url": "https://webhook.example/1", "events": ["library.changed"], "enabled": True},
            {"id": "w2", "url": "https://webhook.example/2", "events": ["library.changed"], "enabled": True},
        ]
        try:
            self.assertFalse(dispatcher.enqueue(configs, build_event("library.changed", {"action": "add"})))
            self.assertEqual(dispatcher._queue.qsize(), 0)
        finally:
            dispatcher.shutdown(wait_seconds=0)

    def test_event_allowlist_and_signature(self):
        event = build_event("session.started", {"name": "Alpha", "secret": "must-drop"})
        self.assertEqual(event["data"], {"name": "Alpha"})
        body = b"{}"
        self.assertEqual(len(sign_event("secret", "stamp", body)), 64)

    def test_validation_requires_allowed_event_and_https(self):
        with self.assertRaises(ValueError):
            validate_webhook({"url": "https://example.com", "events": ["unknown"]}, resolver=lambda host: ["93.184.216.34"])
        with self.assertRaises(ValueError):
            validate_webhook({"url": "http://example.com", "events": [EVENT_TYPES[0]]}, resolver=lambda host: ["93.184.216.34"])


if __name__ == "__main__":
    unittest.main()
