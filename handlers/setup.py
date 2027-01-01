"""SetupHandlers capability handlers. Setup Center preview/commit v2 routes."""

from __future__ import annotations
from pathlib import Path

from urllib.parse import parse_qs

from api_errors import BadRequest, PreviewExpired, PreviewNotFound
from openbox import load_state
from pkg.parity.parity_setup_preview import (
    DEFAULT_ITEMS_LIMIT,
    MAX_ITEMS_LIMIT,
    apply_decisions,
    attach_preview_job_id,
    commit_preview,
    compute_summary,
    create_preview_record,
    list_preview_items,
    load_preview,
    preview_document,
    revalidate_preview_record,
    run_scan_job,
    save_preview,
)
from pkg.parity.parity_compat import build_report, readiness_checks
from pkg.parity.parity_backup import create_backup
from pkg.state.machines import MACHINES, job_result_state
from pkg.state.operations import get_operation_service
from pkg.state import library_v7
from routes.registry import route
from webapp_state import DATA, JOB_MANAGER


def migration_status_payload(data_dir: Path) -> dict:
    """The migration report, the acknowledgement state, and the readiness items."""
    status = library_v7.migration_status(data_dir)
    status["readiness"] = readiness_checks(data_dir, root=Path(__file__).resolve().parents[1])
    return status


@route("GET", "/api/v2/setup/migration/status", spec="handlers.setup.migration_status")
def migration_status(handler, parsed):
    """What the last migration did, whether the user has acknowledged it, and what to look at."""
    handler.send_json(200, migration_status_payload(DATA.parent))


@route("POST", "/api/v2/setup/migration/backup", spec="handlers.setup.migration_backup")
def migration_backup(handler, payload):
    """Write a backup before the user opens the migrated library (plan 14.1)."""
    state = load_state()
    archive = create_backup(DATA.parent, state, ["library", "settings"])
    handler.send_json(200, {"archive": str(archive), "name": archive.name})


@route("POST", "/api/v2/setup/migration/acknowledge", spec="handlers.setup.migration_acknowledge")
def migration_acknowledge(handler, payload):
    """Record that the user has seen the migration report."""
    handler.send_json(200, library_v7.acknowledge_migration(DATA.parent))


@route("POST", "/api/v2/setup/migration/rollback", spec="handlers.setup.migration_rollback")
def migration_rollback(handler, payload):
    """Refuse. OpenBox 3.0 does not restore library.v6.backup.json."""
    try:
        library_v7.rollback(
            DATA.parent,
            confirmed=bool(payload.get("confirmed")),
            allow_running=True,
        )
    except library_v7.RollbackRefused as error:
        handler.send_json(409, {"error": str(error), "code": "ROLLBACK_REMOVED"})
        return


@route("GET", "/api/v2/compat/report", spec="handlers.setup.compat_report")
def compat_report(handler, parsed):
    """Deterministic compatibility report: library, themes, backups, settings, API, and sync folder (W6-02)."""
    handler.send_json(200, build_report(DATA.parent, root=Path(__file__).resolve().parents[1]))


def _parse_limit(raw, *, default: int, maximum: int) -> int:
    if raw in (None, ""):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError) as error:
        raise BadRequest("limit must be an integer.") from error
    return max(1, min(value, maximum))


def _preview_state_for_job(job_id: str | None) -> str:
    if not job_id:
        return "ready"
    operation = get_operation_service().get(job_id)
    if not operation:
        return "ready"
    return job_result_state(str(operation.get("state") or ""), MACHINES["setup_preview"].states)


class SetupHandlers:
    @route("GET", "/api/v2/setup/summary")
    def _api_get_api_v2_setup_summary(self, parsed):
        self.send_json(200, compute_summary(state=load_state()))

    @route("POST", "/api/v2/setup/preview")
    def _api_post_api_v2_setup_preview(self, payload):
        payload = payload or {}
        sources = payload.get("sources")
        if not isinstance(sources, list) or not sources:
            raise BadRequest("sources must be a non-empty array.")
        options = payload.get("options") or {}
        if not isinstance(options, dict):
            raise BadRequest("options must be an object.")
        preview = create_preview_record(sources=sources, options=options)
        preview["_request_sources"] = sources
        preview["state"] = "queued"
        save_preview(preview)

        total_sources = len(sources)
        first_label = ""
        if sources:
            first = sources[0]
            first_label = str(first.get("path") if isinstance(first, dict) else first or "")

        def worker(cancel_event):
            if hasattr(cancel_event, "progress"):
                try:
                    cancel_event.progress(
                        phase="scanning",
                        current=0,
                        total=total_sources,
                        message=f"Scanning {first_label}..." if first_label else f"Scanning {total_sources} source(s)...",
                    )
                except Exception:
                    pass
            res = run_scan_job(preview["preview_id"], cancel_event=cancel_event)
            if hasattr(cancel_event, "progress"):
                try:
                    cancel_event.progress(
                        phase="done",
                        current=total_sources,
                        total=total_sources,
                        message="Setup scan complete",
                    )
                except Exception:
                    pass
            return res

        job = JOB_MANAGER.submit(
            f"setup-scan:{preview['preview_id']}",
            worker,
            replace=True,
            operation_type="setup.scan",
            input_data={"preview_id": preview["preview_id"]},
        )
        # Attach the job id to a fresh copy: rebuilding the document from a
        # pre-submit snapshot could clobber a worker that already finished (RH-19).
        preview = attach_preview_job_id(
            preview["preview_id"], job["job_id"], _preview_state_for_job(job["job_id"])
        )
        self.send_json(
            202,
            {
                "preview_id": preview["preview_id"],
                "revision": preview["revision"],
                "job_id": job["job_id"],
                "expires_at": preview["expires_at"],
                "state": preview["state"],
            },
        )

    @route("GET", "/api/v2/setup/preview")
    def _api_get_api_v2_setup_preview(self, parsed):
        query = parse_qs(parsed.query)
        preview_id = str(query.get("preview_id", [""])[0]).strip()
        if not preview_id:
            raise BadRequest("preview_id is required.")
        try:
            preview = load_preview(preview_id)
        except PreviewNotFound:
            raise
        except PreviewExpired:
            raise
        doc = preview_document(preview)
        doc["state"] = _preview_state_for_job(preview.get("job_id")) if preview.get("state") != "ready" else preview.get("state", "ready")
        if preview.get("job_id") and doc["state"] in {"queued", "running", "cancelling"}:
            pass
        elif preview.get("state") == "ready":
            doc["state"] = "ready"
        self.send_json(200, doc)

    @route("GET", "/api/v2/setup/preview/items")
    def _api_get_api_v2_setup_preview_items(self, parsed):
        query = parse_qs(parsed.query)
        preview_id = str(query.get("preview_id", [""])[0]).strip()
        if not preview_id:
            raise BadRequest("preview_id is required.")
        cursor = query.get("cursor", [None])[0]
        limit = _parse_limit(query.get("limit", [None])[0], default=DEFAULT_ITEMS_LIMIT, maximum=MAX_ITEMS_LIMIT)
        payload = list_preview_items(preview_id, cursor=cursor, limit=limit)
        self.send_json(200, payload)

    @route("POST", "/api/v2/setup/preview/decisions")
    def _api_post_api_v2_setup_preview_decisions(self, payload):
        payload = payload or {}
        preview_id = str(payload.get("preview_id") or "").strip()
        if not preview_id:
            raise BadRequest("preview_id is required.")
        items = payload.get("items")
        if not isinstance(items, list) or not items:
            raise BadRequest("items must be a non-empty array.")
        result = apply_decisions(preview_id, items)
        self.send_json(200, {"preview_id": preview_id, **result})

    @route("POST", "/api/v2/setup/preview/revalidate")
    def _api_post_api_v2_setup_preview_revalidate(self, payload):
        preview_id = str((payload or {}).get("preview_id") or "").strip()
        if not preview_id:
            raise BadRequest("preview_id is required.")
        load_preview(preview_id)

        def worker(cancel_event):
            revalidate_preview_record(preview_id)
            return {"revalidated": True}

        job = JOB_MANAGER.submit(
            f"setup-revalidate:{preview_id}",
            worker,
            replace=True,
            operation_type="setup.revalidate",
            input_data={"preview_id": preview_id},
        )
        updated = attach_preview_job_id(
            preview_id, job["job_id"], _preview_state_for_job(job["job_id"])
        )
        self.send_json(
            202,
            {
                "preview_id": preview_id,
                "revision": updated["revision"],
                "job_id": job["job_id"],
                "state": _preview_state_for_job(job["job_id"]),
            },
        )

    @route("POST", "/api/v2/setup/commit")
    def _api_post_api_v2_setup_commit(self, payload):
        payload = payload or {}
        preview_id = str(payload.get("preview_id") or "").strip()
        if not preview_id:
            raise BadRequest("preview_id is required.")
        revision = int(payload.get("revision") or 0)
        options = payload.get("options") or {}
        emulator_choices = payload.get("emulator_choices")
        if emulator_choices is None:
            raise BadRequest("emulator_choices is required.")
        if not isinstance(emulator_choices, list):
            raise BadRequest("emulator_choices must be an array.")
        load_preview(preview_id)
        import_batch_id = __import__("uuid").uuid4().hex

        total_steps = max(1, len(emulator_choices))

        def worker(cancel_event):
            if hasattr(cancel_event, "progress"):
                try:
                    cancel_event.progress(
                        phase="committing",
                        current=0,
                        total=total_steps,
                        message="Committing setup preview...",
                    )
                except Exception:
                    pass
            res = commit_preview(
                preview_id,
                revision=revision,
                options=options,
                emulator_choices=emulator_choices,
                import_batch_id=import_batch_id,
            )
            if hasattr(cancel_event, "progress"):
                try:
                    cancel_event.progress(
                        phase="done",
                        current=total_steps,
                        total=total_steps,
                        message="Setup commit complete",
                    )
                except Exception:
                    pass
            return res

        job = JOB_MANAGER.submit(
            f"setup-commit:{preview_id}",
            worker,
            replace=True,
            operation_type="setup.commit",
            input_data={"preview_id": preview_id, "revision": revision},
        )
        self.send_json(
            202,
            {
                "job_id": job["job_id"],
                "import_batch_id": import_batch_id,
                "preview_id": preview_id,
                "revision": revision,
            },
        )
