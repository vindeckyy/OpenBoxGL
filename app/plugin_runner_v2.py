#!/usr/bin/env python3
"""Plugin runner for API v2: JSON Lines in, JSON Lines out (plan W9-02, ADR 0092).

One JSON object per line on stdin, one JSON object per line on stdout.

Request:
    {"id": "r1", "type": "invoke", "hook": "before_launch", "payload": {...}}
    {"id": "r2", "type": "cancel"}

Response:
    {"id": "r1", "type": "result", "result": {...}}
    {"id": "r1", "type": "error", "error": "..."}
    {"id": "r1", "type": "cancelled"}

The plugin entry is loaded once, so a session can carry several requests (a hook call, the
service round trip, and a cancel). Output is capped at 4 MiB; the runner stops with
``PLUGIN_OUTPUT_TOO_LARGE`` rather than letting a plugin flood the host.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

MAX_OUTPUT_BYTES = 4 * 1024 * 1024


def _measure_bytes(payload: dict) -> int:
    try:
        return len((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
    except (TypeError, ValueError):
        return 0


def _write(stream, payload: dict) -> int:
    """Write one protocol line; a non-JSON payload becomes an error line.

    A hook that returns a value ``json`` cannot serialize (bytes, a set, a
    dataclass) raised TypeError out of the runner and the host saw an empty
    response instead of a diagnosable error.
    """
    try:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
    except (TypeError, ValueError):
        line = json.dumps({
            "id": str(payload.get("id") or ""),
            "type": "error",
            "error": "Plugin result is not JSON serializable.",
        }) + "\n"
    stream.write(line)
    stream.flush()
    return len(line.encode("utf-8"))


def _load(entry: Path):
    spec = importlib.util.spec_from_file_location("openbox_plugin_v2", entry)
    # ``spec`` is None when the name cannot be turned into a module, and
    # ``spec.loader`` is None when no loader claims the file (a directory, an
    # extension no loader knows). Both used to fail later with AttributeError.
    if spec is None or spec.loader is None:
        raise ImportError(f"Plugin entry is not an importable Python module: {entry.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    # Keep a private handle on the protocol stream and send sys.stdout to
    # stderr: a plugin that calls print() would otherwise interleave its own
    # text with the JSON Lines and the host would reject the whole response.
    protocol = sys.stdout
    sys.stdout = sys.stderr
    entry = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if entry is None or not entry.is_file():
        _write(protocol, {"id": "", "type": "error", "error": "Plugin entry not found."})
        return 1
    try:
        module = _load(entry)
    except Exception as error:  # a broken plugin must not hang the host
        _write(protocol, {"id": "", "type": "error", "error": f"Plugin failed to load: {error}"})
        return 1

    written = 0
    cancelled = False
    for raw in sys.stdin:
        if not raw.strip():
            continue
        try:
            request = json.loads(raw)
        except json.JSONDecodeError:
            written += _write(protocol, {"id": "", "type": "error", "error": "Request is not valid JSON."})
            continue
        if not isinstance(request, dict):
            written += _write(protocol, {"id": "", "type": "error", "error": "Request must be an object."})
            continue
        request_id = str(request.get("id") or "")
        kind = str(request.get("type") or "")
        if kind == "cancel":
            cancelled = True
            written += _write(protocol, {"id": request_id, "type": "cancelled"})
            continue
        if kind != "invoke":
            written += _write(protocol, {"id": request_id, "type": "error", "error": f"Unknown request type: {kind}"})
            continue
        if cancelled:
            written += _write(protocol, {"id": request_id, "type": "cancelled"})
            continue
        hook = str(request.get("hook") or "")
        payload = request.get("payload")
        function = getattr(module, hook, None)
        if not callable(function):
            written += _write(protocol, {"id": request_id, "type": "error", "error": f"Plugin has no hook: {hook}"})
            continue
        try:
            result = function(payload)
        except Exception as error:
            written += _write(protocol, {"id": request_id, "type": "error", "error": str(error)[:500] or "Plugin failed."})
            continue
        if not isinstance(result, dict):
            written += _write(protocol, {"id": request_id, "type": "error", "error": "Plugin result must be an object."})
            continue
        encoded_len = _measure_bytes({"id": request_id, "type": "result", "result": result})
        if written + encoded_len > MAX_OUTPUT_BYTES:
            _write(protocol, {"id": request_id, "type": "error", "error": "PLUGIN_OUTPUT_TOO_LARGE"})
            return 1
        written += _write(protocol, {"id": request_id, "type": "result", "result": result})
    return 0


if __name__ == "__main__":
    sys.exit(main())
