"""Process registry — single source of truth for session globals.

Consolidates RUNNING, PROCESSES, SESSION_EVENTS, PROCESS_LOCK, and
EVENT_SEQUENCE that were previously scattered across launch.py, sse.py,
and cache.py.
"""

import dataclasses
import threading


@dataclasses.dataclass
class Session:
    """Typed view of one entry in the RUNNING dict."""

    launch_id: str
    stable_game_id: str
    pid: int
    pgid: int
    proc_start_time: float
    cmd_fingerprint: str
    game_name: str


# Maps launch_id → session info dict (see _make_start_mutator / reattach_session).
RUNNING: dict[str, dict] = {}

# Maps launch_id → subprocess.Popen (or _ReattachedProcess).
PROCESSES: dict[str, object] = {}

# Maps stable game ID → the launch reservation held while a launch is
# being validated, spawned, and registered. Reservations are process-local
# and are guarded by PROCESS_LOCK alongside RUNNING/PROCESSES.
PENDING_LAUNCHES: dict[str, dict] = {}

# Maps stable game ID → active per-game save operation reservation
# (finalizing_backup, restoring_saves, scheduled_vault, manual_backup).
# Guarded by PROCESS_LOCK with short-lived non-nested acquire/release (ADR 0007).
SAVE_OPERATIONS: dict[str, dict] = {}
_SAVE_OP_SEQ: int = 0

# Bounded list of session events; kept to the last 100 entries.
SESSION_EVENTS: list[dict] = []

# Lock guarding mutations to RUNNING, PROCESSES, and SESSION_EVENTS.
PROCESS_LOCK = threading.Lock()

# Monotonically increasing event sequence counter.
EVENT_SEQUENCE: int = 0


def _running_matches_game_locked(game_id: str, exclude_launch_id: str = "") -> bool:
    if not game_id:
        return False
    for lid, entry in RUNNING.items():
        if exclude_launch_id and lid == exclude_launch_id:
            continue
        if isinstance(entry, dict) and (
            str(entry.get("stable_game_id") or "") == game_id
            or str(entry.get("game_id") or "") == game_id
        ):
            return True
    return game_id in PENDING_LAUNCHES


def try_reserve_save_op(
    game_id: str,
    kind: str,
    *,
    launch_id: str = "",
    label: str = "",
    block_if_running: bool = True,
    exclude_launch_id: str = "",
) -> tuple[int | None, dict | None]:
    """Atomically reserve per-game save operation. Returns (token_id, conflict_dict)."""
    global _SAVE_OP_SEQ
    gid = str(game_id or "").strip()
    if not gid:
        return None, {"kind": "invalid", "message": "Game ID is required."}
    with PROCESS_LOCK:
        if block_if_running and _running_matches_game_locked(gid, exclude_launch_id=exclude_launch_id):
            return None, {
                "kind": "game_running",
                "game_id": gid,
                "message": "Cannot modify saves while this game is running.",
            }
        existing = SAVE_OPERATIONS.get(gid)
        if existing is not None:
            return None, dict(existing)
        _SAVE_OP_SEQ += 1
        token_id = _SAVE_OP_SEQ
        SAVE_OPERATIONS[gid] = {
            "token_id": token_id,
            "game_id": gid,
            "kind": kind,
            "launch_id": launch_id,
            "label": label,
            "job_ids": [],
        }
        return token_id, None


def attach_save_op_job(game_id: str, token_id: int, job_id: str) -> None:
    gid = str(game_id or "").strip()
    if not gid or not job_id:
        return
    with PROCESS_LOCK:
        op = SAVE_OPERATIONS.get(gid)
        if op is not None and op.get("token_id") == token_id and job_id not in op["job_ids"]:
            op["job_ids"].append(job_id)


def release_save_op(game_id: str, token_id: int) -> None:
    gid = str(game_id or "").strip()
    if not gid:
        return
    with PROCESS_LOCK:
        op = SAVE_OPERATIONS.get(gid)
        if op is not None and op.get("token_id") == token_id:
            SAVE_OPERATIONS.pop(gid, None)


def active_save_op(game_id: str) -> dict | None:
    gid = str(game_id or "").strip()
    if not gid:
        return None
    with PROCESS_LOCK:
        op = SAVE_OPERATIONS.get(gid)
        return dict(op) if op is not None else None


def clear_save_ops() -> None:
    with PROCESS_LOCK:
        SAVE_OPERATIONS.clear()
