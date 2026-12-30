#!/usr/bin/env python3
"""Loopback ``Host`` guard and RFC 9457 ``instance`` redaction for web_app.py.

Both are rebinding/credential surfaces: a lax ``Host`` parse lets a remote page
reach the loopback API (DNS rebinding), and a raw request target in ``instance``
echoes ``?token=<secret>`` back in every error body. The Rust server enforces
the same two rules (``crates/openbox-http/src/middleware.rs`` and
``router.rs::sanitize_instance``), so these cases mirror its test.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

import web_app  # noqa: E402


def _handler(host, path="/api/v2/jobs"):
    """A Handler instance with just the attributes these methods touch."""
    handler = object.__new__(web_app.Handler)
    handler.headers = {} if host is None else {"Host": host}
    handler.path = path
    handler.send_bytes = mock.Mock()
    return handler


class LoopbackHostGuardTests(unittest.TestCase):
    # Every one of these returned True before the strict parse landed.
    MALFORMED_HOSTS = (
        "localhost:evil",
        "[::1]evil",
        "127.0.0.1:0",
        "localhost:",
        "[::1",
        "[localhost]evil.com",
    )

    OTHER_MALFORMED_HOSTS = (
        "",
        " ",
        "evil.example.com",
        "127.0.0.1:65536",
        "localhost:65536",
        "localhost:8080:9090",
        "localhost:+80",
        "localhost:8080x",
        "localhost:\u0668\u0660",  # non-ASCII digits are not a port
        "[::1]:0",
        "[::1]:",
        "[::1]:65536",
        "[::1]:-1",
        "[::1]:8080x",
        "[]",
        "::2",
        "0.0.0.0:8080",
        "[::ffff:127.0.0.1]:8080",
    )

    VALID_HOSTS = (
        "127.0.0.1",
        "localhost",
        "LOCALHOST",
        "LocalHost:8080",
        "::1",
        " ::1 ",
        "[::1]",
        "[::1]:1",
        "[::1]:8080",
        "[::1]:65535",
        "127.0.0.1:8080",
        "localhost:65535",
    )

    def test_malformed_hosts_are_rejected(self):
        for host in self.MALFORMED_HOSTS:
            with self.subTest(host=host):
                self.assertFalse(_handler(host)._loopback_host(), host)

    def test_other_malformed_hosts_are_rejected(self):
        for host in self.OTHER_MALFORMED_HOSTS:
            with self.subTest(host=host):
                self.assertFalse(_handler(host)._loopback_host(), host)

    def test_missing_host_header_is_rejected(self):
        self.assertFalse(_handler(None)._loopback_host())

    def test_loopback_hosts_are_accepted(self):
        for host in self.VALID_HOSTS:
            with self.subTest(host=host):
                self.assertTrue(_handler(host)._loopback_host(), host)

    def test_rejected_host_answers_403_bad_host_before_dispatch(self):
        handler = _handler("localhost:evil", path="/api/v2/jobs?token=supersecret")
        handler._handle_request("GET")
        status, data, _content_type = handler.send_bytes.call_args.args[:3]
        self.assertEqual(status, 403)
        body = json.loads(data)
        self.assertEqual(body["code"], "BAD_HOST")
        self.assertNotIn(b"supersecret", data)
        self.assertEqual(body["instance"], "/api/v2/jobs")


class ProblemInstanceRedactionTests(unittest.TestCase):
    def test_query_token_never_reaches_the_problem_instance(self):
        handler = _handler("127.0.0.1:8080", path="/api/v2/jobs?token=supersecret&foo=bar")
        handler.send_json(401, {"error": "Token required.", "code": "UNAUTHORIZED", "request_id": "req-1"})
        status, data, content_type = handler.send_bytes.call_args.args[:3]
        self.assertEqual(status, 401)
        self.assertEqual(content_type, "application/problem+json; charset=utf-8")
        self.assertNotIn(b"supersecret", data)
        body = json.loads(data)
        self.assertEqual(body["instance"], "/api/v2/jobs")
        self.assertEqual(body["request_id"], "req-1")

    def test_absolute_form_request_target_keeps_only_the_path(self):
        handler = _handler(
            "127.0.0.1:8080", path="http://127.0.0.1:8080/api/v2/jobs?token=supersecret"
        )
        handler.send_json(400, {"error": "Bad request.", "code": "BAD_REQUEST"})
        data = handler.send_bytes.call_args.args[1]
        self.assertNotIn(b"supersecret", data)
        self.assertEqual(json.loads(data)["instance"], "/api/v2/jobs")

    def test_success_responses_stay_plain_json_without_instance(self):
        handler = _handler("127.0.0.1:8080", path="/api/v2/jobs?token=supersecret")
        handler.send_json(200, {"jobs": []})
        status, data, content_type = handler.send_bytes.call_args.args[:3]
        self.assertEqual(status, 200)
        self.assertEqual(content_type, "application/json; charset=utf-8")
        self.assertNotIn(b"instance", data)
        self.assertEqual(json.loads(data), {"jobs": []})


if __name__ == "__main__":
    unittest.main(verbosity=2)
