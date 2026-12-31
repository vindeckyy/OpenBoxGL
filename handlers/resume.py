"""Quick Resume v2 routes (T1-core / Work Package B4).

``GET  /api/v2/resume/status`` reports per-game capability, availability,
integrity, and stale-state flags. ``POST /api/v2/resume`` relaunches with the
stored state through the same atomic reservation path as ``/api/launch``,
accepting optional ``expected_capture_id`` (returning 409 if changed without
spawning) and revalidating under the launch reservation.
``POST /api/v2/resume/discard`` clears a stored rolling state without touching
immutable Moments. All routes are public v2 surface — the v1 bridge is untouched.
"""

from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import parse_qs

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from api_errors import BadRequest, Conflict, NotFound  # noqa: E402
import openbox  # noqa: E402
from pkg.parity.parity_resume import (  # noqa: E402
    ResumeError,
    discard_resume_state,
    resume_status as _resume_status,
    validate_resume_slot,
)
from pkg.state.launch import game_from_payload, game_from_query, start_game  # noqa: E402
from routes.registry import route  # noqa: E402


def _data_parent():
    # Resolved per call so tests that rebind openbox.DATA see the new store.
    return openbox.DATA.parent


def _game_or_400(state, payload):
    try:
        return game_from_payload(state, payload if isinstance(payload, dict) else {})
    except IndexError as exc:
        raise BadRequest("Game not found.", code="GAME_NOT_FOUND") from exc


def _raise_resume_error(exc: ResumeError):
    if exc.status == 404:
        raise NotFound(exc.message, code=exc.code) from exc
    if exc.status == 409:
        raise Conflict(exc.message, code=exc.code) from exc
    raise BadRequest(exc.message, code=exc.code) from exc


def _parse_expected_capture_id(payload) -> str:
    if not isinstance(payload, dict) or "expected_capture_id" not in payload:
        return ""
    raw = payload.get("expected_capture_id")
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise BadRequest("expected_capture_id must be a string.", code="RESUME_CAPTURE_ID_INVALID")
    return raw.strip()


@route("GET", "/api/v2/resume/status", spec="handlers.resume.resume_status")
def resume_status(handler, parsed):
    """Report Quick Resume capability/availability for one game."""
    if not handler.authorized():
        handler.handle_unauthorized()
        return
    state = openbox.load_state()
    try:
        game = game_from_query(state, parse_qs(parsed.query))
    except IndexError as exc:
        raise BadRequest("Game not found.", code="GAME_NOT_FOUND") from exc
    status = _resume_status(
        game, state.get("settings", {}),
        profiles=state.get("profiles", {}), data_parent=_data_parent(),
    )
    handler.send_json(200, status)


@route("POST", ["/api/v2/resume", "/api/host/resume"], spec="handlers.resume.resume_launch")
def resume_launch(handler, payload):
    """Relaunch a game into its stored state via the atomic reservation path."""
    if not handler.authorized():
        handler.handle_unauthorized()
        return
    body = payload if isinstance(payload, dict) else {}
    expected_capture_id = _parse_expected_capture_id(body)
    state = openbox.load_state()
    game = _game_or_400(state, body)
    status = _resume_status(
        game, state.get("settings", {}),
        profiles=state.get("profiles", {}), data_parent=_data_parent(),
    )
    if not status["enabled"]:
        raise BadRequest(
            "Quick Resume is disabled in Settings.", code="QUICK_RESUME_DISABLED"
        )
    if status.get("reason") == "missing-path":
        raise BadRequest(
            status.get("reason_detail") or "The game file or drive is currently unavailable.",
            code="RESUME_PATH_MISSING",
        )
    if status.get("unsafe_template"):
        raise BadRequest(
            status.get("reason_detail") or "This RetroArch definition uses unsafe legacy '-s' for save states.",
            code="RESUME_UNSAFE_TEMPLATE",
        )
    if status.get("hardcore_restricted"):
        raise Conflict(
            status.get("reason_detail") or "Quick Resume is unavailable while RetroAchievements Hardcore mode is enabled.",
            code="RESUME_HARDCORE_RESTRICTED",
        )
    if not status["capable"]:
        raise BadRequest(
            "This launch path cannot resume from a saved state.",
            code="RESUME_UNSUPPORTED",
        )
    if status.get("corrupt"):
        raise Conflict(
            status.get("reason_detail") or "The captured state file failed integrity verification.",
            code="RESUME_STATE_CORRUPT",
        )
    if not status["available"]:
        raise NotFound(
            "No captured state exists for this game.", code="RESUME_STATE_MISSING"
        )
    current_capture_id = str((status.get("state") or {}).get("capture_id") or "").strip()
    if expected_capture_id and expected_capture_id != current_capture_id:
        raise Conflict(
            f"The stored checkpoint changed before launch (expected {expected_capture_id}, current {current_capture_id or 'none'}).",
            code="RESUME_CAPTURE_CHANGED",
        )
    allow_stale = bool(body.get("allow_stale"))
    if status["stale"] and not allow_stale:
        raise Conflict(
            status.get("reason_detail") or (
                "The stored state was captured by a different adapter or emulator "
                "build. Start clean, or pass allow_stale to load it anyway."
            ),
            code="RESUME_STATE_STALE",
        )
    stable_id = str(game.get("game_id") or "")
    games = state.get("games") or []
    # Revalidate "the latest checkpoint" instead of pinning the file name read
    # above: the status probe runs before the launch reservation, so a session
    # finishing in between would otherwise be checked against the new
    # state.json hash and fail with a bogus 409 RESUME_STATE_CORRUPT (PP-203).
    try:
        entry = (
            start_game(
                stable_game_id=stable_id,
                resume=True,
                allow_stale=allow_stale,
                expected_capture_id=expected_capture_id,
            )
            if stable_id
            else start_game(
                games.index(game),
                resume=True,
                allow_stale=allow_stale,
                expected_capture_id=expected_capture_id,
            )
        )
    except ResumeError as exc:
        _raise_resume_error(exc)
    except FileNotFoundError as exc:
        raise NotFound(str(exc), code="RESUME_STATE_MISSING") from exc
    handler.send_json(200, {
        "ok": True,
        "resumed_from_state": True,
        "launch_id": entry.get("launch_id", ""),
        # What the launch actually loaded, not the pre-lock probe.
        "state_file": entry.get("resume_state_file") or status["state"]["file"],
        "capture_id": entry.get("resume_capture_id") or current_capture_id,
    })


@route("POST", "/api/v2/resume/slot", spec="handlers.resume.resume_slot")
def resume_slot(handler, payload):
    """Store the per-game save-state slot used by Quick Resume."""
    if not handler.authorized():
        handler.handle_unauthorized()
        return
    body = payload if isinstance(payload, dict) else {}
    try:
        slot = validate_resume_slot(body.get("slot"))
    except ValueError as exc:
        raise BadRequest(str(exc), code="RESUME_SLOT_INVALID") from exc
    state = openbox.load_state()
    game = _game_or_400(state, body)

    def mutate(current):
        target = _game_or_400(current, body)
        if slot:
            target["resume_slot"] = slot
        else:
            target.pop("resume_slot", None)

    openbox.update_state(mutate)
    from pkg.state.cache import invalidate_state_cache

    invalidate_state_cache()
    handler.send_json(200, {
        "ok": True,
        "game_id": str(game.get("game_id") or ""),
        "slot": slot,
    })


@route("POST", "/api/v2/resume/discard", spec="handlers.resume.resume_discard")
def resume_discard(handler, payload):
    """Delete the stored resume state and meta for one game."""
    if not handler.authorized():
        handler.handle_unauthorized()
        return
    state = openbox.load_state()
    game = _game_or_400(state, payload)
    if not discard_resume_state(game, _data_parent()):
        raise NotFound(
            "No captured state exists for this game.", code="RESUME_STATE_MISSING"
        )
    handler.send_json(200, {"ok": True, "discarded": True})
