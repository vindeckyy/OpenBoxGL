#!/usr/bin/env python3
"""Webhook automation regression tests."""
import socket
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import automation  # noqa: E402
from automation import _attempt_delay  # noqa: E402


def test_retry_after_is_a_floor_clamped_to_30s():
    # Without a header the exponential schedule applies.
    assert _attempt_delay(0) == 1.0
    assert _attempt_delay(2) == 4.0
    # A server asking to wait longer must be honored, not shortened.
    assert _attempt_delay(0, "20") == 20.0
    # ...but never beyond the 30s clamp.
    assert _attempt_delay(0, "3600") == 30.0
    # A shorter Retry-After never undercuts the backoff schedule.
    assert _attempt_delay(3, "1") == 8.0
    # Garbage and non-positive values fall back to the schedule.
    assert _attempt_delay(1, "soon") == 2.0
    assert _attempt_delay(1, "-5") == 2.0
    print("  retry-after floor: ok")


def _connect_and_record(connection):
    """Run connect() with socket.create_connection stubbed; return its addresses."""
    dialled = []

    def _fake_create_connection(address, timeout=None, source_address=None, **_kwargs):
        dialled.append(address)
        return mock.Mock()

    # ``automation.socket`` is the socket module itself, so this also shadows the
    # default hook http.client would use if the pinning were bypassed.
    with mock.patch.object(automation.socket, "create_connection", side_effect=_fake_create_connection):
        connection.connect()
    return dialled


def test_pinned_connections_dial_the_validated_address():
    # http.client.HTTPConnection.__init__ assigns socket.create_connection to the
    # instance attribute ``_create_connection``, which used to shadow the subclass
    # hook and made connect() re-resolve the hostname (DNS rebinding SSRF).
    http_connection = automation._PinnedHTTPConnection("rebind.invalid", resolved_address="203.0.113.7")
    assert http_connection.port == 80
    assert http_connection._create_connection is not socket.create_connection
    assert http_connection._create_connection.__func__ is automation._PinnedHTTPConnection._connect_pinned
    assert http_connection._create_connection.__self__ is http_connection
    assert _connect_and_record(http_connection) == [("203.0.113.7", 80)]

    # HTTPS pins the same way; TLS still validates the certificate against the URL
    # hostname, so only the socket target changes.
    https_connection = automation._PinnedHTTPSConnection("rebind.invalid", resolved_address="203.0.113.9")
    https_connection._context = mock.Mock()
    assert https_connection.port == 443
    assert https_connection._create_connection is not socket.create_connection
    assert https_connection._create_connection.__func__ is automation._PinnedHTTPSConnection._connect_pinned
    assert _connect_and_record(https_connection) == [("203.0.113.9", 443)]
    print("  pinned connections dial the resolved address: ok")


def test_pinned_connection_ignores_the_post_validation_dns_answer():
    # A rebinding domain validated at 203.0.113.7 must never dial what a second
    # resolution would return (here: the cloud metadata endpoint).
    connection = automation._PinnedHTTPConnection("rebind.invalid", resolved_address="203.0.113.7")
    with mock.patch.object(automation, "_resolve_addresses", return_value=["169.254.169.254"]):
        assert _connect_and_record(connection) == [("203.0.113.7", 80)]
    print("  post-validation re-resolution cannot redirect the dial: ok")


def main():
    test_retry_after_is_a_floor_clamped_to_30s()
    test_pinned_connections_dial_the_validated_address()
    test_pinned_connection_ignores_the_post_validation_dns_answer()


if __name__ == "__main__":
    main()
