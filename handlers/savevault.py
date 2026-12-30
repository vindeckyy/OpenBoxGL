"""HTTP handlers for Save Vault (ADR 0109)."""

from __future__ import annotations

from urllib.parse import parse_qs

from api_errors import BadRequest, Conflict, GameNotFound, PreviewStale, VaultNoSaves
from openbox import DATA
from pkg.parity.parity_save_vault import (
    DEFAULT_KEEP,
    create_snapshot,
    delete_snapshot,
    diff_snapshot,
    list_snapshots,
    resolve_game_save_roots,
    restore_snapshot,
    vault_status,
)
from pkg.state.registry import active_save_op, attach_save_op_job, release_save_op, try_reserve_save_op
from routes.registry import route
from webapp_state import JOB_MANAGER, game_from_payload, game_from_query, load_state_readonly


def _require_save_management(state, *, read: bool = False):
    settings = state.get("settings", {}) if isinstance(state, dict) else {}
    if settings.get("save_management_enabled", True) is False:
        if read:
            return False
        raise BadRequest("Save management is disabled.")
    return True


def _game_from_query_or_404(state, query):
    try:
        return game_from_query(state, query)
    except (KeyError, IndexError, ValueError, TypeError) as error:
        raise GameNotFound("Game not found.") from error


def _game_from_payload_or_404(state, payload):
    try:
        return game_from_payload(state, payload)
    except (KeyError, IndexError, ValueError, TypeError) as error:
        raise GameNotFound("Game not found.") from error


def _raise_save_op_conflict(conflict: dict) -> None:
    kind = str(conflict.get("kind") or "")
    if kind == "game_running":
        raise Conflict(
            "Cannot restore saves while this game is running.",
            code="SAVE_OPERATION_CONFLICT",
            detail={"kind": "game_running", "game_id": conflict.get("game_id", "")},
        )
    msg = (
        "Finishing backup for this game. Wait a moment or cancel the backup first."
        if kind == "finalizing_backup"
        else "A save restore is already in progress for this game."
        if kind == "restoring_saves"
        else "Another save operation is already in progress for this game."
    )
    raise Conflict(
        msg,
        code="SAVE_OPERATION_IN_PROGRESS",
        detail={
            "kind": kind,
            "label": conflict.get("label", ""),
            "job_ids": list(conflict.get("job_ids") or []),
            "game_id": conflict.get("game_id", ""),
            "launch_id": conflict.get("launch_id", ""),
        },
    )


@route("GET", "/api/v2/saves/vault", spec="handlers.savevault.vault_list")
def vault_list(handler, parsed):
    state = load_state_readonly()
    if not _require_save_management(state, read=True):
        handler.send_json(200, {"enabled": False, "snapshots": []})
        return
    query = parse_qs(parsed.query or "")
    game_id = ""
    if query.get("id") or query.get("game_id"):
        game = _game_from_query_or_404(state, query)
        game_id = str(game.get("game_id") or "")
    launch_id = str((query.get("launch_id") or [""])[0]).strip()
    snapshots = list_snapshots(DATA.parent, game_id=game_id, launch_id=launch_id)
    status = vault_status(DATA.parent, game_id=game_id, settings=state.get("settings"))
    handler.send_json(200, {"enabled": True, "snapshots": snapshots, "status": status})


@route("GET", "/api/v2/saves/vault/status", spec="handlers.savevault.vault_get_status")
def vault_get_status(handler, parsed):
    state = load_state_readonly()
    if not _require_save_management(state, read=True):
        handler.send_json(200, {"enabled": False, "snapshots": 0, "bytes": 0, "games": 0})
        return
    query = parse_qs(parsed.query or "")
    game_id = ""
    if query.get("id") or query.get("game_id"):
        game = _game_from_query_or_404(state, query)
        game_id = str(game.get("game_id") or "")
    status = vault_status(DATA.parent, game_id=game_id, settings=state.get("settings"))
    status["enabled"] = True
    if game_id:
        active = active_save_op(game_id)
        if active is not None:
            status["active_operation"] = {
                "kind": active.get("kind", ""),
                "label": active.get("label", ""),
                "job_ids": list(active.get("job_ids") or []),
                "launch_id": active.get("launch_id", ""),
            }
    handler.send_json(200, status)


@route("POST", "/api/v2/saves/vault/snapshot", spec="handlers.savevault.vault_snapshot")
def vault_snapshot(handler, payload):
    state = load_state_readonly()
    _require_save_management(state)
    if not isinstance(payload, dict):
        raise BadRequest("Request body must be an object.")
    game = dict(_game_from_payload_or_404(state, payload))
    game_id = str(game.get("game_id") or "")
    trigger = str(payload.get("trigger") or "manual").strip()
    if trigger not in {"manual", "session_close", "auto", "pre-restore"}:
        raise BadRequest("Unsupported Save Vault trigger.")
    settings = state.get("settings", {}) if isinstance(state, dict) else {}
    if trigger in ("session_close", "auto") and settings.get("save_vault_enabled", True) is False:
        raise BadRequest("Automatic Save Vault snapshots are disabled.")
    history_enabled = settings.get("track_session_history", True) is not False
    launch_id = str(payload.get("launch_id") or "").strip() if (trigger == "session_close" and history_enabled) else ""
    keep = settings.get("save_vault_keep", DEFAULT_KEEP)
    data_dir = DATA.parent
    # Validate paths & empty-save condition up front so NO_SAVES / path escapes fail fast.
    resolve_game_save_roots(game, include_shared=(trigger in ("manual", "pre-restore")))

    token_id = None
    if game_id:
        token_id, conflict = try_reserve_save_op(
            game_id,
            "finalizing_backup" if trigger == "session_close" else "manual_backup",
            launch_id=launch_id,
            label="Creating Save Vault snapshot",
            block_if_running=(trigger in ("session_close", "auto")),
            exclude_launch_id=launch_id,
        )
        if conflict is not None:
            _raise_save_op_conflict(conflict)

    def worker(ctx):
        try:
            return create_snapshot(
                data_dir,
                game,
                trigger=trigger,
                include_shared=(trigger in ("manual", "pre-restore")),
                keep=keep,
                launch_id=launch_id or None,
                cancel_event=ctx,
                progress_cb=lambda current, total: ctx.progress(
                    current=current, total=total, message="Snapshotting saves"
                ),
            )
        finally:
            if game_id and token_id is not None:
                release_save_op(game_id, token_id)

    # `submit` hands back an existing queued/running job without running this
    # worker, and only the worker releases the reservation; `on_unscheduled`
    # keeps that path from leaking the token (409 for the rest of the session).
    unscheduled = []

    def release_unscheduled():
        unscheduled.append(True)
        if game_id and token_id is not None:
            release_save_op(game_id, token_id)

    try:
        job = JOB_MANAGER.submit(
            f"save-vault-snapshot:{game_id or 'game'}", worker, on_unscheduled=release_unscheduled
        )
    except Exception:
        if game_id and token_id is not None:
            release_save_op(game_id, token_id)
        raise
    if game_id and token_id is not None and not unscheduled and job.get("job_id"):
        attach_save_op_job(game_id, token_id, str(job["job_id"]))
    handler.send_json(202, {"state": "queued", "job_id": job["job_id"], "game_id": game_id})


@route("GET", "/api/v2/saves/vault/diff", spec="handlers.savevault.vault_diff")
def vault_diff(handler, parsed):
    state = load_state_readonly()
    _require_save_management(state)
    query = parse_qs(parsed.query or "")
    game = _game_from_query_or_404(state, query)
    snapshot_id = str((query.get("snapshot_id") or [""])[0]).strip()
    if not snapshot_id:
        raise BadRequest("snapshot_id is required.")
    raw_rem = str((query.get("include_removals") or [""])[0]).strip().lower()
    include_removals = raw_rem in {"1", "true", "yes"}
    handler.send_json(200, diff_snapshot(DATA.parent, game, snapshot_id, include_removals=include_removals))


@route("POST", "/api/v2/saves/vault/restore", spec="handlers.savevault.vault_restore")
def vault_restore(handler, payload):
    state = load_state_readonly()
    _require_save_management(state)
    if not isinstance(payload, dict):
        raise BadRequest("Request body must be an object.")
    game = dict(_game_from_payload_or_404(state, payload))
    game_id = str(game.get("game_id") or "")
    snapshot_id = str(payload.get("snapshot_id") or "").strip()
    if not snapshot_id:
        raise BadRequest("snapshot_id is required.")
    dry_run = bool(payload.get("dry_run", False))
    skip_safety = bool(payload.get("skip_safety", False))
    include_removals = bool(payload.get("include_removals", False))
    expected_preview_digest = str(payload.get("expected_preview_digest") or "").strip() or None
    data_dir = DATA.parent

    if dry_run:
        handler.send_json(
            200,
            restore_snapshot(
                data_dir,
                game,
                snapshot_id,
                dry_run=True,
                skip_safety=False,
                include_removals=include_removals,
            ),
        )
        return

    token_id = None
    if game_id:
        token_id, conflict = try_reserve_save_op(
            game_id,
            "restoring_saves",
            label="Restoring saves",
            block_if_running=True,
        )
        if conflict is not None:
            _raise_save_op_conflict(conflict)

    try:
        pre_diff = diff_snapshot(data_dir, game, snapshot_id, include_removals=include_removals)
        if skip_safety and pre_diff.get("would_change"):
            raise BadRequest(
                "A verified pre-restore safety snapshot is required when live save files would change."
            )
        if expected_preview_digest and expected_preview_digest != pre_diff.get("preview_digest"):
            raise PreviewStale("Live saves changed since preview. Review the updated diff before restoring.")
    except Exception:
        if game_id and token_id is not None:
            release_save_op(game_id, token_id)
        raise

    def worker(ctx):
        try:
            return restore_snapshot(
                data_dir,
                game,
                snapshot_id,
                dry_run=False,
                skip_safety=False,
                include_removals=include_removals,
                expected_preview_digest=expected_preview_digest,
                cancel_event=ctx,
                progress_cb=lambda current, total: ctx.progress(
                    current=current, total=total, message="Restoring saves"
                ),
            )
        finally:
            if game_id and token_id is not None:
                release_save_op(game_id, token_id)

    unscheduled = []

    def release_unscheduled():
        unscheduled.append(True)
        if game_id and token_id is not None:
            release_save_op(game_id, token_id)

    try:
        job = JOB_MANAGER.submit(
            f"save-vault-restore:{game_id or 'game'}", worker, on_unscheduled=release_unscheduled
        )
    except Exception:
        if game_id and token_id is not None:
            release_save_op(game_id, token_id)
        raise
    if game_id and token_id is not None and not unscheduled and job.get("job_id"):
        attach_save_op_job(game_id, token_id, str(job["job_id"]))
    handler.send_json(202, {"state": "queued", "job_id": job["job_id"], "snapshot_id": snapshot_id})


@route("POST", "/api/v2/saves/vault/delete", spec="handlers.savevault.vault_delete")
def vault_delete(handler, payload):
    state = load_state_readonly()
    _require_save_management(state)
    if not isinstance(payload, dict):
        raise BadRequest("Request body must be an object.")
    snapshot_id = str(payload.get("snapshot_id") or "").strip()
    if not snapshot_id:
        raise BadRequest("snapshot_id is required.")
    game = None
    if payload.get("id") is not None or payload.get("game_id"):
        game = _game_from_payload_or_404(state, payload)
    handler.send_json(200, delete_snapshot(DATA.parent, game, snapshot_id))


__all__ = [
    "VaultNoSaves",
    "vault_delete",
    "vault_diff",
    "vault_get_status",
    "vault_list",
    "vault_restore",
    "vault_snapshot",
]
