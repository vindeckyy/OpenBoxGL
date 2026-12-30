"""Continue shelf pins persistence & HTTP handler (schema 7 ui_state.continue_shelf)."""

from __future__ import annotations

from collections.abc import Mapping
import copy
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from api_errors import ApiError, BadRequest, Conflict, NotFound  # noqa: E402
from openbox import local_only_mutation  # noqa: E402
from routes.registry import route  # noqa: E402
from webapp_state import broadcast_event, load_state_view, transact_state  # noqa: E402

MAX_CONTINUE_PINS = 3


class _PinNoOp(Exception):
    def __init__(self, shelf):
        super().__init__("pin-noop")
        self.shelf = shelf


def _current_revision(state) -> int:
    ui = state.get("ui_state") if isinstance(state, Mapping) else None
    cs = ui.get("continue_shelf") if isinstance(ui, Mapping) else None
    raw = cs.get("revision") if isinstance(cs, Mapping) else 0
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return 0
    return raw


def _game_has_moment(game: Mapping, moment_id: str) -> bool:
    moments = game.get("moments")
    if not isinstance(moments, list):
        return False
    return any(
        isinstance(item, Mapping) and str(item.get("moment_id") or "") == moment_id
        for item in moments
    )


def sanitize_continue_shelf(state) -> dict:
    """Sanitize ui_state.continue_shelf for reads without rewriting library or probing disk."""
    revision = _current_revision(state)
    ui = state.get("ui_state") if isinstance(state, Mapping) else None
    cs = ui.get("continue_shelf") if isinstance(ui, Mapping) else None
    raw_pins = cs.get("pins") if isinstance(cs, Mapping) else None
    if not isinstance(raw_pins, list):
        return {"revision": revision, "pins": []}

    games_by_id: dict[str, Mapping] = {}
    for game in (state.get("games") or []) if isinstance(state, Mapping) else []:
        if not isinstance(game, Mapping):
            continue
        gid = str(game.get("game_id") or "").strip()
        if gid:
            games_by_id[gid] = game

    seen: set[str] = set()
    pins: list[dict] = []
    for raw in raw_pins:
        if len(pins) >= MAX_CONTINUE_PINS:
            break
        if not isinstance(raw, Mapping):
            continue
        raw_gid = raw.get("game_id")
        if not isinstance(raw_gid, str):
            continue
        gid = raw_gid.strip()
        if not gid or gid in seen:
            continue
        seen.add(gid)
        game = games_by_id.get(gid)
        if game is None or bool(game.get("hidden")):
            continue
        entry: dict = {"game_id": gid}
        raw_mid = raw.get("moment_id")
        if isinstance(raw_mid, str) and raw_mid.strip():
            mid = raw_mid.strip()
            if _game_has_moment(game, mid):
                entry["moment_id"] = mid
            else:
                entry["moment_missing"] = True
        pins.append(entry)

    return {"revision": revision, "pins": pins}


def pinned_moment_ids_for_game(state, game_id: str) -> set[str]:
    """Return pinned moment_ids for a game so oldest-first eviction spares them."""
    target = str(game_id or "").strip()
    if not target or not isinstance(state, Mapping):
        return set()
    ui = state.get("ui_state")
    cs = ui.get("continue_shelf") if isinstance(ui, Mapping) else None
    raw_pins = cs.get("pins") if isinstance(cs, Mapping) else None
    if not isinstance(raw_pins, list):
        return set()
    out: set[str] = set()
    for raw in raw_pins:
        if not isinstance(raw, Mapping):
            continue
        if str(raw.get("game_id") or "").strip() != target:
            continue
        raw_mid = raw.get("moment_id")
        if isinstance(raw_mid, str) and raw_mid.strip():
            out.add(raw_mid.strip())
    return out


def downgrade_pins_for_deleted_moment(state: dict, game_id: str, moment_id: str) -> bool:
    """Downgrade any pin referencing (game_id, moment_id) to game-only on Moment delete."""
    target_game = str(game_id or "").strip()
    target_moment = str(moment_id or "").strip()
    if not target_moment or not isinstance(state, dict):
        return False
    ui = state.get("ui_state")
    cs = ui.get("continue_shelf") if isinstance(ui, dict) else None
    if not isinstance(cs, dict):
        return False
    pins = cs.get("pins")
    changed = False
    if isinstance(pins, list):
        for pin in pins:
            if not isinstance(pin, dict):
                continue
            gid_match = not target_game or str(pin.get("game_id") or "").strip() == target_game
            mid_match = str(pin.get("moment_id") or "").strip() == target_moment
            if gid_match and mid_match:
                pin.pop("moment_id", None)
                changed = True
    if changed:
        rev = _current_revision(state)
        cs["revision"] = rev + 1
    return changed


def drop_pins_for_deleted_game(state: dict, game_id: str) -> bool:
    """Drop every pin that references a game that left the library.

    Reads already degrade gracefully (unknown ids are filtered), but the stale pin
    survived on disk until the next pin mutation and `continue_shelf.revision` never
    moved, so clients could not tell the shelf had changed (RH-21).
    """
    target = str(game_id or "").strip()
    if not target:
        return False
    ui = state.get("ui_state") if isinstance(state, dict) else None
    cs = ui.get("continue_shelf") if isinstance(ui, dict) else None
    if not isinstance(cs, dict) or not isinstance(cs.get("pins"), list):
        return False
    before = len(cs["pins"])
    kept = []
    for pin in cs["pins"]:
        if isinstance(pin, dict) and str(pin.get("game_id") or "").strip() == target:
            continue
        kept.append(pin)
    if len(kept) == before:
        return False
    cs["pins"] = kept
    cs["revision"] = int(cs.get("revision") or 0) + 1
    return True


def _parse_pin_request(payload) -> dict:
    body = payload if isinstance(payload, dict) else {}
    raw_action = body.get("action")
    action = raw_action.strip() if isinstance(raw_action, str) else ""
    if action not in {"pin", "unpin"}:
        raise BadRequest("action must be 'pin' or 'unpin'.", code="PIN_ACTION_INVALID")

    raw_gid = body.get("game_id")
    if not isinstance(raw_gid, str) or not raw_gid.strip():
        raise BadRequest("game_id must be a non-empty string.", code="GAME_ID_REQUIRED")
    game_id = raw_gid.strip()

    raw_rev = body.get("expected_revision")
    if isinstance(raw_rev, bool) or not isinstance(raw_rev, int) or raw_rev < 0:
        raise BadRequest(
            "expected_revision must be a non-negative integer.",
            code="EXPECTED_REVISION_REQUIRED",
        )
    expected_revision = raw_rev

    raw_mid = body.get("moment_id")
    if raw_mid is None:
        moment_id = None
    elif isinstance(raw_mid, str):
        moment_id = raw_mid.strip() or None
    else:
        raise BadRequest("moment_id must be a string or null.", code="MOMENT_ID_INVALID")

    raw_rep = body.get("replace_game_id")
    if raw_rep is None:
        replace_game_id = None
    elif isinstance(raw_rep, str):
        trimmed = raw_rep.strip()
        if not trimmed or trimmed == game_id:
            raise BadRequest(
                "replace_game_id must name a different pinned game.",
                code="REPLACE_GAME_ID_INVALID",
            )
        replace_game_id = trimmed
    else:
        raise BadRequest("replace_game_id must be a non-empty string.", code="REPLACE_GAME_ID_INVALID")

    if action == "unpin" and replace_game_id is not None:
        raise BadRequest(
            "replace_game_id is only valid for pin actions.",
            code="REPLACE_GAME_ID_INVALID",
        )

    return {
        "action": action,
        "game_id": game_id,
        "expected_revision": expected_revision,
        "moment_id": moment_id,
        "replace_game_id": replace_game_id,
    }


def _evaluate_pin_mutation(state: dict, req: dict) -> tuple[bool, int, list[dict], dict]:
    """Return (mutated, next_revision, next_pins, public_shelf) or raise ApiError."""
    current_rev = _current_revision(state)
    sanitized = sanitize_continue_shelf(state)

    if req["expected_revision"] != current_rev:
        raise Conflict(
            "Continue shelf changed; refresh and retry.",
            code="PIN_REVISION_CONFLICT",
            detail={"continue_shelf": sanitized},
        )

    target_game = None
    for game in state.get("games") or []:
        if isinstance(game, dict) and str(game.get("game_id") or "").strip() == req["game_id"]:
            target_game = game
            break
    if target_game is None:
        raise NotFound("Game not found.", code="GAME_NOT_FOUND")

    sanitized_pins = sanitized["pins"]
    live_pins: list[dict] = []
    for pin in sanitized_pins:
        clean = {"game_id": pin["game_id"]}
        if pin.get("moment_id"):
            clean["moment_id"] = pin["moment_id"]
        live_pins.append(clean)

    if req["action"] == "unpin":
        pos = next((i for i, p in enumerate(live_pins) if p["game_id"] == req["game_id"]), None)
        if pos is None:
            return False, current_rev, live_pins, sanitized
        live_pins.pop(pos)
        next_rev = current_rev + 1
        return True, next_rev, live_pins, {"revision": next_rev, "pins": copy.deepcopy(live_pins)}

    if bool(target_game.get("hidden")):
        raise BadRequest("Hidden games cannot be pinned to Continue.", code="GAME_HIDDEN")

    if req["moment_id"] is not None and not _game_has_moment(target_game, req["moment_id"]):
        raise NotFound("Moment not found for this game.", code="MOMENT_NOT_FOUND")

    existing_san = next((p for p in sanitized_pins if p["game_id"] == req["game_id"]), None)
    if (
        existing_san is not None
        and req["replace_game_id"] is None
        and not existing_san.get("moment_missing")
        and existing_san.get("moment_id") == req["moment_id"]
    ):
        return False, current_rev, live_pins, sanitized

    new_entry = {"game_id": req["game_id"]}
    if req["moment_id"] is not None:
        new_entry["moment_id"] = req["moment_id"]

    pos = next((i for i, p in enumerate(live_pins) if p["game_id"] == req["game_id"]), None)
    rep = req["replace_game_id"]
    if pos is not None:
        if rep is not None:
            rep_pos = next((i for i, p in enumerate(live_pins) if p["game_id"] == rep), None)
            if rep_pos is None:
                raise Conflict(
                    "The pin chosen for replacement is no longer pinned.",
                    code="PIN_REPLACE_NOT_FOUND",
                    detail={"continue_shelf": sanitized},
                )
            live_pins[pos] = new_entry
            live_pins.pop(rep_pos)
        else:
            live_pins[pos] = new_entry
    elif rep is not None:
        rep_pos = next((i for i, p in enumerate(live_pins) if p["game_id"] == rep), None)
        if rep_pos is None:
            raise Conflict(
                "The pin chosen for replacement is no longer pinned.",
                code="PIN_REPLACE_NOT_FOUND",
                detail={"continue_shelf": sanitized},
            )
        live_pins[rep_pos] = new_entry
    elif len(live_pins) >= MAX_CONTINUE_PINS:
        raise Conflict(
            "Continue already has 3 pinned games. Choose one to replace.",
            code="PINS_FULL",
            detail={"continue_shelf": sanitized, "max_pins": MAX_CONTINUE_PINS},
        )
    else:
        live_pins.append(new_entry)

    next_rev = current_rev + 1
    return True, next_rev, live_pins, {"revision": next_rev, "pins": copy.deepcopy(live_pins)}


@route("POST", "/api/v2/library/pins", spec="handlers.pins.library_pins")
def library_pins(handler, payload):
    """Atomically pin or unpin a game (or specific Moment) on the Continue shelf."""
    if not handler.authorized():
        handler.handle_unauthorized()
        return

    req = _parse_pin_request(payload)

    # Read-only fast path: identical no-op or validation error never touches disk,
    # invalidates the library cache, or emits an SSE event.
    view = load_state_view()
    mutated_pre, _rev, _pins, shelf_pre = _evaluate_pin_mutation(view, req)
    if not mutated_pre:
        handler.send_json(200, {"ok": True, "continue_shelf": shelf_pre})
        return

    @local_only_mutation
    def mutate(current):
        mutated, next_rev, next_pins, public_shelf = _evaluate_pin_mutation(current, req)
        if not mutated:
            raise _PinNoOp(public_shelf)
        ui = current.get("ui_state")
        if not isinstance(ui, dict):
            ui = {}
            current["ui_state"] = ui
        cs = ui.get("continue_shelf")
        if not isinstance(cs, dict):
            cs = {}
            ui["continue_shelf"] = cs
        cs["revision"] = next_rev
        cs["pins"] = next_pins
        return public_shelf

    try:
        _committed, public_shelf = transact_state(mutate)
    except _PinNoOp as noop:
        handler.send_json(200, {"ok": True, "continue_shelf": noop.shelf})
        return
    except ApiError:
        raise

    try:
        broadcast_event(
            "state.changed",
            {"reason": "continue_shelf", "revision": public_shelf["revision"]},
        )
    except Exception:
        pass
    handler.send_json(200, {"ok": True, "continue_shelf": public_shelf})
