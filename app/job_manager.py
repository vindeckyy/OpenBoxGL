"""Bounded, observable background work for the OpenBox backend."""

from __future__ import annotations

import inspect
import json
import logging
import math
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from collections.abc import Callable

from pkg.state.machines import MACHINES


LOGGER = logging.getLogger("openbox.jobs")
LEGACY_JOB_MACHINE = MACHINES["legacy_job"]
MAX_ERROR_LENGTH = 800
DEFAULT_MAX_WORKERS = 4
DEFAULT_MAX_JOBS = 128
MAX_JOB_NAME_LENGTH = 128
MAX_JOB_WORKERS = 16
MAX_JOB_RESULT_BYTES = 64 * 1024
MAX_BACKOFF_SECONDS = 30.0

OPERATION_TYPE_BY_NAME = {
    "emulator-install-all": "emulator.install",
    "emulator-update-all": "emulator.update",
    "media-bulk": "media.bulk_download",
    "memories-import": "media.memories_import",
    "metadata": "metadata.db_sync",
    "metadata-match": "metadata.apply",
    "library-backup": "library.backup",
    "library-restore": "library.restore",
    "library-export": "library.export",
    "screenscraper-match": "screenscraper.match",
    "screenscraper-apply": "screenscraper.apply",
    "steamgrid-match": "steamgrid.match",
    "steamgrid-apply": "steamgrid.apply",
    "auto-import": "storefront.auto_import",
    "storefront-scan": "storefront.scan",
    "cloud-sync": "cloud.sync",
    "updater-install": "updater.install",
    "saves-scan": "saves.scan",
    "saves-backup": "saves.backup",
    "saves-restore": "saves.restore",
    "save-vault-auto": "saves.backup",
    "trail-refresh": "metadata.apply",
    "trail-rebuild": "metadata.apply",
    "deals-refresh": "storefront.scan",
    "itinerary-plan": "setup.scan",
    "dna-index-rebuild": "library.dna_rebuild",
    "library-health-scan": "library.health_scan",
    "import-folder": "import.scan",
    "import-watch": "import.scan",
    "import-redo": "import.scan",
}


def operation_type_for_name(name: str) -> str:
    if name in OPERATION_TYPE_BY_NAME:
        return OPERATION_TYPE_BY_NAME[name]
    if name.startswith("emulator-install:"):
        return "emulator.install"
    if name.startswith("update:"):
        return "emulator.update"
    if name.startswith("gameyfin:"):
        return "gameyfin.install"
    if name.startswith("saves-backup:") or name.startswith("save-vault-snapshot:"):
        return "saves.backup"
    if name.startswith("saves-restore:") or name.startswith("save-vault-restore:"):
        return "saves.restore"
    if name.startswith("setup-scan:"):
        return "setup.scan"
    if name.startswith("setup-revalidate:"):
        return "setup.revalidate"
    if name.startswith("setup-commit:"):
        return "setup.commit"
    if name.startswith("reel:"):
        return "clips.reel"
    if name.startswith("metadata-match-preview:"):
        return "metadata.match_preview"
    if name.startswith("metadata-match-apply:"):
        return "metadata.apply"
    return "setup.scan"


def operation_title_for_name(name: str) -> str:
    if name == "emulator-install-all":
        return "Install all emulators"
    if name == "emulator-update-all":
        return "Update all emulators"
    if name.startswith("emulator-install:"):
        return f"Install emulator {name.split(':', 1)[1]}"
    if name.startswith("update:"):
        return f"Update emulator {name.split(':', 1)[1]}"
    if name.startswith("gameyfin:"):
        return f"Install Gameyfin game {name.split(':', 1)[1]}"
    if name == "media-bulk":
        return "Bulk media download"
    if name == "memories-import":
        return "Memory roots import"
    if name == "dna-index-rebuild":
        return "Rebuild Game DNA index"
    if name == "metadata":
        return "Metadata database sync"
    if name == "metadata-match":
        return "Metadata auto-match"
    if name == "library-backup":
        return "Library backup"
    if name == "library-restore":
        return "Library restore"
    if name == "cloud-sync":
        return "Cloud sync"
    if name == "updater-install":
        return "Install update"
    if name == "saves-scan":
        return "Save path scan"
    if name == "saves-backup":
        return "Save backup"
    if name == "saves-restore":
        return "Save restore"
    if name == "storefront-scan":
        return "Storefront scan"
    if name.startswith("saves-backup:"):
        return "Save backup"
    if name.startswith("saves-restore:"):
        return "Save restore"
    if name.startswith("save-vault-snapshot:"):
        return "Save Vault snapshot"
    if name == "save-vault-auto":
        return "Scheduled Save Vault snapshot"
    if name.startswith("save-vault-restore:"):
        return "Save Vault restore"
    if name == "trail-refresh":
        return "Refresh RetroAchievements Trail"
    if name == "trail-rebuild":
        return "Rebuild Achievement Trail cache"
    if name == "deals-refresh":
        return "Refresh Deal Radar prices"
    if name == "itinerary-plan":
        return "Build Backlog Itinerary"
    return name.split(":", 1)[0].replace("-", " ").strip().title() or "Background job"


def _get_operation_service():
    from pkg.state.operations import get_operation_service
    return get_operation_service()


def legacy_snapshot_fields(job: dict, operation: dict | None = None) -> dict:
    """Build additive legacy /api/jobs snapshot fields from job + operation."""
    snapshot = dict(job)
    op = operation or {}
    for key in (
        "type",
        "phase",
        "current",
        "total",
        "message",
        "can_cancel",
        "can_retry",
        "can_resume",
        "result",
    ):
        value = op.get(key)
        if value is not None:
            snapshot[key] = value
    for key in ("job_id", "started_at", "finished_at"):
        if op.get(key):
            snapshot[key] = op[key]
    op_state = op.get("state")
    job_state = str(snapshot.get("state") or "")
    if op_state and not (job_state in LEGACY_JOB_MACHINE.terminal and op_state == "cancelling"):
        snapshot["state"] = op_state
    error = op.get("error")
    if error:
        snapshot["error"] = error if isinstance(error, dict) else str(error)
    elif snapshot.get("error") and not isinstance(snapshot.get("error"), dict):
        snapshot["error"] = {"code": "INTERNAL_ERROR", "message": str(snapshot["error"]), "request_id": ""}
    return snapshot


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


MAX_FAILURE_SAMPLE_ITEMS = 25
MAX_FAILURE_SAMPLE_STR_LEN = 240


def _truncate_str(value, max_chars: int = MAX_FAILURE_SAMPLE_STR_LEN) -> str:
    text = str(value)
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 1)] + "…"


def _compact_counts(value) -> dict[str, int] | None:
    if not isinstance(value, dict):
        return None
    cleaned: dict[str, int] = {}
    for key, raw in value.items():
        if isinstance(raw, bool):
            continue
        try:
            cleaned[str(key)] = int(raw)
        except (TypeError, ValueError):
            continue
    return cleaned or None


def _extract_failure_sample(result: dict) -> list:
    sample: list = []
    existing = result.get("failure_sample")
    if isinstance(existing, list):
        for item in existing[:MAX_FAILURE_SAMPLE_ITEMS]:
            if isinstance(item, dict):
                clean = {
                    k: _truncate_str(item[k])
                    for k in ("path", "relpath", "error", "status")
                    if k in item and item[k] is not None
                }
                if clean:
                    sample.append(clean)
            elif isinstance(item, str):
                sample.append(_truncate_str(item))
        if sample:
            return sample
    files = result.get("files")
    if isinstance(files, list):
        for item in files:
            if len(sample) >= MAX_FAILURE_SAMPLE_ITEMS:
                break
            if isinstance(item, dict) and item.get("status") == "error":
                clean = {
                    k: _truncate_str(item[k])
                    for k in ("path", "relpath", "error")
                    if k in item and item[k] is not None
                }
                if clean:
                    sample.append(clean)
        if sample:
            return sample
    errors = result.get("errors")
    if isinstance(errors, list):
        for err in errors[:MAX_FAILURE_SAMPLE_ITEMS]:
            if isinstance(err, str):
                sample.append(_truncate_str(err))
            elif isinstance(err, dict):
                clean = {
                    k: _truncate_str(err[k])
                    for k in ("path", "relpath", "code", "message", "error")
                    if k in err and err[k] is not None
                }
                if clean:
                    sample.append(clean)
    return sample


def _bounded_result(result):
    if not isinstance(result, dict):
        return {}
    try:
        size = len(json.dumps(result, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError, OverflowError):
        return {}
    if size <= MAX_JOB_RESULT_BYTES:
        return result

    out: dict = {"truncated": True, "result_truncated": True}
    counts = _compact_counts(result.get("counts"))
    if counts is not None:
        out["counts"] = counts
    if "safety_snapshot_id" in result:
        val = result["safety_snapshot_id"]
        out["safety_snapshot_id"] = None if val is None else _truncate_str(val)
    # `batch_id` is the Artwork Doctor undo handle: truncating it away made a
    # large hygiene fix permanently un-undoable.
    for key in ("snapshot_id", "batch_id", "game_id", "launch_id", "created_at", "trigger", "backup", "reason"):
        if isinstance(result.get(key), str):
            out[key] = _truncate_str(result[key])
    for key in ("dry_run", "no_saves", "precheck_failed", "partial_failure", "cancelled"):
        if isinstance(result.get(key), bool):
            out[key] = result[key]
    for key in (
        "added",
        "merged",
        "skipped",
        "excluded",
        "failed",
        "completed",
        "downloaded",
        "updated",
        "bytes",
        "pruned",
        "trimmed",
    ):
        val = result.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            out[key] = val
    if isinstance(result.get("files"), int) and not isinstance(result.get("files"), bool):
        out["files"] = result["files"]
    raw_err = result.get("error")
    if isinstance(raw_err, str) and raw_err:
        out["error"] = _truncate_str(raw_err, MAX_ERROR_LENGTH)
    elif isinstance(raw_err, dict):
        out["error"] = raw_err
    elif counts is None:
        out["error"] = "Job result exceeded the size limit."

    sample = _extract_failure_sample(result)
    if sample:
        out["failure_sample"] = sample

    while len(json.dumps(out, ensure_ascii=False, default=str).encode("utf-8")) > MAX_JOB_RESULT_BYTES:
        if sample:
            sample.pop()
            if sample:
                out["failure_sample"] = sample
            else:
                out.pop("failure_sample", None)
        else:
            out.pop("error", None)
            out.pop("reason", None)
            break
    return out


class JobContext(threading.Event):
    """Execution context provided to background workers, supporting cancellation and progress updates."""

    def __init__(self, manager: JobManager, job_name: str, job_id: str):
        super().__init__()
        self._manager = manager
        self._job_name = job_name
        self._job_id = job_id

    @property
    def job_name(self) -> str:
        return self._job_name

    @property
    def job_id(self) -> str:
        return self._job_id

    @property
    def manager(self) -> JobManager:
        return self._manager

    def is_cancelled(self) -> bool:
        return self.is_set()

    def progress(self, **kwargs) -> dict:
        """Report incremental progress for this job.

        Routed by job id: a superseded worker keeps running while it winds
        down, and routing by name would write its progress into the
        replacement job that inherited the name (RC-13).
        """
        return self._manager.update_progress_by_id(self._job_id, **kwargs)


class JobManager:
    """Run bounded backend jobs and prevent stale workers overwriting new jobs."""

    def __init__(self, max_workers=DEFAULT_MAX_WORKERS, history_limit=50, max_jobs=DEFAULT_MAX_JOBS):
        self._lock = threading.RLock()
        self._jobs: dict[str, dict] = {}
        self._futures: dict[str, Future] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._inflight: set[str] = set()
        self._history: list[dict] = []
        self._history_limit = max(0, min(int(history_limit), 200))
        self._max_jobs = max(1, min(int(max_jobs), 1024))
        workers = max(1, min(int(max_workers), MAX_JOB_WORKERS))
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="openbox-job")
        self._observer = None
        self._progress_observer = None
        self._names_by_id: dict[str, str] = {}

    def get_operation_id(self, name: str) -> str | None:
        with self._lock:
            job = self._jobs.get(name)
            if job and job.get("job_id"):
                return str(job["job_id"])
        return None

    def name_for_operation_id(self, job_id: str) -> str | None:
        with self._lock:
            return self._names_by_id.get(str(job_id))

    def cancel_by_id(self, job_id: str) -> bool:
        with self._lock:
            name = self._names_by_id.get(str(job_id))
        if not name:
            return False
        return self.cancel(name, expected_job_id=str(job_id))

    def drain(self, timeout: float = 5.0) -> bool:
        """Wait up to *timeout* seconds for in-flight job futures to finish.

        Returns ``True`` when every snapshotted future completed before the
        deadline, ``False`` otherwise.
        """
        from concurrent.futures import wait as _wait_futures

        with self._lock:
            pending = [future for future in self._futures.values() if not future.done()]
        if not pending:
            return True
        _done, not_done = _wait_futures(pending, timeout=max(0.0, float(timeout)))
        return not not_done

    def _operation_for_job(self, job_id: str):
        try:
            return _get_operation_service().get(job_id)
        except Exception:
            LOGGER.exception("Failed to load operation %s", job_id)
            return None

    def _create_operation(self, name: str, *, input_data: dict | None = None) -> dict:
        service = _get_operation_service()
        return service.create(
            operation_type=operation_type_for_name(name),
            title=operation_title_for_name(name),
            input_data=input_data or {},
        )

    def _sync_operation_progress(self, job_id: str, **kwargs) -> None:
        if not job_id:
            return
        service = _get_operation_service()
        progress = {}
        for key in ("phase", "current", "total", "message", "checkpoint"):
            if key in kwargs and kwargs[key] is not None:
                progress[key] = kwargs[key]
        if not progress:
            return
        try:
            service.update_progress(job_id, **progress)
        except Exception:
            LOGGER.exception("Failed to sync operation progress for %s", job_id)

    def _sync_operation_running(self, job_id: str) -> None:
        if not job_id:
            return
        try:
            _get_operation_service().mark_running(job_id)
        except Exception:
            LOGGER.exception("Failed to mark operation running for %s", job_id)

    def _sync_operation_finish(self, job_id: str, job: dict) -> None:
        if not job_id:
            return
        state = str(job.get("state") or "done")
        op_state = state
        if state == "done":
            errors = job.get("errors")
            counts = _compact_counts(job.get("counts"))
            count_errors = counts.get("error", 0) if counts else 0
            if (isinstance(errors, list) and errors) or count_errors > 0 or job.get("partial_failure"):
                op_state = "partial"
        result: dict | None = None
        for key in (
            "added",
            "merged",
            "skipped",
            "excluded",
            "failed",
            "completed",
            "downloaded",
            "updated",
            "bytes",
            "pruned",
            "trimmed",
        ):
            if key in job and not isinstance(job[key], bool):
                try:
                    val = int(job[key])
                except (TypeError, ValueError):
                    continue
                result = result or {}
                result[key] = val
        if isinstance(job.get("files"), int) and not isinstance(job.get("files"), bool):
            result = result or {}
            result["files"] = job["files"]
        counts = _compact_counts(job.get("counts"))
        if counts is not None:
            result = result or {}
            result["counts"] = counts
        if "safety_snapshot_id" in job and (job["safety_snapshot_id"] is None or isinstance(job["safety_snapshot_id"], str)):
            result = result or {}
            result["safety_snapshot_id"] = job["safety_snapshot_id"]
        # `batch_id` is the Artwork Doctor undo handle: truncating it away made a
        # large hygiene fix permanently un-undoable.
        for key in ("snapshot_id", "batch_id", "game_id", "launch_id", "created_at", "trigger", "backup", "reason"):
            if isinstance(job.get(key), str):
                result = result or {}
                result[key] = _truncate_str(job[key])
        for key in (
            "dry_run",
            "no_saves",
            "precheck_failed",
            "partial_failure",
            "cancelled",
            "truncated",
            "result_truncated",
        ):
            if isinstance(job.get(key), bool):
                result = result or {}
                result[key] = job[key]
        sample = _extract_failure_sample(job)
        if sample:
            result = result or {}
            result["failure_sample"] = sample
        if isinstance(job.get("sources"), list):
            result = result or {}
            result["sources"] = job["sources"]
        if result is not None:
            result = _bounded_result(result) or None
        error = None
        if op_state == "error":
            raw = job.get("error")
            error = raw if isinstance(raw, dict) else {"code": "INTERNAL_ERROR", "message": str(raw or ""), "request_id": ""}
        try:
            msg = str(job["message"]) if job.get("message") else None
            _get_operation_service().finish(
                job_id,
                state=op_state,
                result=result,
                error=error,
                message=msg,
            )
        except Exception:
            LOGGER.exception("Failed to finish operation %s", job_id)
        return op_state

    def set_observer(self, observer):
        """Register a callback `observer(job)` invoked after a job finishes."""
        with self._lock:
            self._observer = observer

    def set_progress_observer(self, observer):
        """Register a callback `observer(job)` invoked when a job reports progress."""
        with self._lock:
            self._progress_observer = observer

    def update_progress(self, name, **kwargs):
        """Update in-flight job progress metrics and notify the progress observer."""
        notification = None
        job_id = None
        with self._lock:
            current = self._jobs.get(name)
            if not current:
                for job in self._jobs.values():
                    if job.get("job_id") == name:
                        current = job
                        break
            if not current or current.get("state") not in {"queued", "running"}:
                return {}
            current.update(kwargs)
            job_id = current.get("job_id")
            notification = dict(current)
        return self._finish_progress(job_id, kwargs, notification)

    def update_progress_by_id(self, job_id, **kwargs):
        """Update progress for the job that owns *job_id*, and no other (RC-13)."""
        if not job_id:
            return {}
        notification = None
        with self._lock:
            current = next(
                (job for job in self._jobs.values() if job.get("job_id") == job_id),
                None,
            )
            if not current or current.get("state") not in {"queued", "running"}:
                return {}
            current.update(kwargs)
            notification = dict(current)
        return self._finish_progress(job_id, kwargs, notification)

    def _finish_progress(self, job_id, kwargs, notification):
        if job_id:
            self._sync_operation_progress(job_id, **kwargs)
        if notification is not None:
            observer = self._progress_observer
            if observer is not None:
                try:
                    observer(notification)
                except Exception:
                    LOGGER.exception("Job progress observer failed")
        return notification or {}

    def _notify(self, job):
        op_state = None
        try:
            op_state = self._sync_operation_finish(job.get("job_id"), job)
        except Exception:
            LOGGER.exception("Failed to sync terminal operation state for %s", job.get("job_id"))
        if op_state and isinstance(job, dict) and job.get("state") == "done" and op_state != "done":
            job = {**job, "state": op_state}
        observer = self._observer
        if observer is not None:
            try:
                observer(job)
            except Exception:
                LOGGER.exception("Job observer failed")

    def snapshot(self, name):
        # The job record and the operation row are two documents that the worker
        # writes in order -- terminal job fields first, then the operation's
        # `finish` -- but reading them takes two separate locks. A caller that
        # copied the job while it was still "running" and then read the already
        # finished operation got a snapshot that claimed "done" while missing
        # every result field, which is exactly the shape a poller acts on. Take
        # a fresh copy when the state moved under us and merge that instead.
        for _ in range(4):
            with self._lock:
                job = dict(self._jobs.get(name, {}))
            if not job.get("job_id"):
                return job
            operation = self._operation_for_job(job["job_id"])
            with self._lock:
                latest = self._jobs.get(name)
                if latest is None or latest.get("job_id") != job.get("job_id"):
                    break
                if latest.get("state") == job.get("state"):
                    break
        return legacy_snapshot_fields(job, operation)

    def snapshots(self):
        with self._lock:
            names = list(self._jobs.keys())
        return {name: self.snapshot(name) for name in names}

    def history(self, limit=50):
        """Return finished jobs, newest first, so the UI can show a log."""
        limit = max(1, min(int(limit), 200))
        with self._lock:
            items = [dict(job) for job in self._history[-limit:]][::-1]
        enriched = []
        for job in items:
            operation = self._operation_for_job(job.get("job_id", "")) if job.get("job_id") else None
            enriched.append(legacy_snapshot_fields(job, operation))
        return enriched

    def _archive(self, job):
        with self._lock:
            # A job is archived exactly when it turns terminal. Drop its
            # id->name mapping here, under the same lock and before observers
            # are notified, so nothing that sees the terminal state can still
            # resolve the id to a name (and cancel_by_id another job with it).
            self._names_by_id.pop(str(job.get("job_id") or ""), None)
            if not self._history_limit:
                return
            self._history.append(dict(job))
            del self._history[: max(0, len(self._history) - self._history_limit)]

    def _prune_finished_locked(self):
        finished = LEGACY_JOB_MACHINE.terminal
        for name, job in list(self._jobs.items()):
            if len(self._jobs) < self._max_jobs:
                return
            if job.get("state") in finished:
                self._jobs.pop(name, None)
                self._cancel_events.pop(job.get("job_id"), None)

    def submit(
        self,
        name,
        worker: Callable,
        *,
        replace=False,
        max_attempts=1,
        backoff_seconds=1.0,
        operation_type: str | None = None,
        input_data: dict | None = None,
        on_unscheduled: Callable[[], None] | None = None,
    ):
        name = str(name).strip()
        if not name:
            raise ValueError("A job name is required.")
        if len(name) > MAX_JOB_NAME_LENGTH:
            raise ValueError("Job name is too long.")
        if any(ord(character) < 0x20 for character in name):
            raise ValueError("Job name contains control characters.")
        max_attempts = max(1, min(int(max_attempts), 5))
        try:
            backoff_seconds = float(backoff_seconds)
        except (TypeError, ValueError) as error:
            raise ValueError("Job backoff must be a number.") from error
        if not math.isfinite(backoff_seconds) or backoff_seconds < 0:
            raise ValueError("Job backoff must be finite and non-negative.")
        backoff_seconds = min(backoff_seconds, MAX_BACKOFF_SECONDS)
        superseded = None
        reused = None
        with self._lock:
            current = self._jobs.get(name, {})
            if current.get("state") in {"queued", "running"} and not replace:
                reused = dict(current)
            else:
                if replace and current.get("job_id"):
                    if current["job_id"] in self._inflight and len(self._inflight) >= self._max_jobs:
                        raise RuntimeError("The background job queue is full.")
                    old_event = self._cancel_events.get(current["job_id"])
                    if old_event:
                        old_event.set()
                    if current.get("state") in {"queued", "running"}:
                        # Close the operation this job owns *here*. The job is
                        # dropped from _jobs on the next line, so the worker's
                        # `current.get("job_id") != job_id` check makes _run_job
                        # return immediately -- before the notification that marks
                        # the operation terminal. Without this, a superseded job's
                        # operation row stays queued/running forever, spinner
                        # included. The health rescan submits with replace=True, so
                        # a user-initiated library scan could strand one.
                        superseded = dict(current)
                        superseded.update({"state": "cancelled", "finished_at": _now()})
                        self._archive(superseded)
                self._jobs.pop(name, None)
                self._prune_finished_locked()
                if len(self._inflight) >= self._max_jobs:
                    raise RuntimeError("The background job queue is full.")
                if operation_type or input_data:
                    service = _get_operation_service()
                    operation = service.create(
                        operation_type=operation_type or operation_type_for_name(name),
                        title=operation_title_for_name(name),
                        input_data=input_data or {},
                    )
                else:
                    operation = self._create_operation(name)
                job_id = operation["job_id"]
                job = {
                    "job_id": job_id,
                    "name": name,
                    "state": "queued",
                    "type": operation.get("type", operation_type_for_name(name)),
                    "started_at": "",
                    "finished_at": "",
                    "created_at": _now(),
                    "error": "",
                    "attempt": 0,
                    "max_attempts": max_attempts,
                    "duration_seconds": 0,
                    "can_cancel": operation.get("can_cancel", True),
                    "can_retry": operation.get("can_retry", False),
                    "can_resume": operation.get("can_resume", False),
                }
                cancel_event = JobContext(self, name, job_id)
                self._jobs[name] = job
                self._names_by_id[job_id] = name
                self._cancel_events[job_id] = cancel_event
                self._inflight.add(job_id)

        if reused is not None:
            if on_unscheduled is not None:
                on_unscheduled()
            return reused

        if superseded is not None:
            # Outside the lock: _notify syncs the operation row and calls the
            # observer, and neither belongs under the queue lock.
            self._notify(superseded)

        try:
            future = self._executor.submit(self._run_job, name, job_id, worker, max_attempts, backoff_seconds, cancel_event)
        except Exception:
            with self._lock:
                if self._jobs.get(name, {}).get("job_id") == job_id:
                    self._jobs.pop(name, None)
                self._cancel_events.pop(job_id, None)
                self._names_by_id.pop(job_id, None)
                self._inflight.discard(job_id)
            raise
        with self._lock:
            self._futures[job_id] = future
            future.add_done_callback(self._drop_future)
            return dict(job)

    def _run_job(self, name, job_id, worker, max_attempts, backoff_seconds, cancel_event):
        """Execute one submitted job: retry loop, cancellation, and archiving."""
        accepts_context = False
        try:
            accepts_context = len(inspect.signature(worker).parameters) > 0
        except (TypeError, ValueError):
            pass
        started = time.monotonic()
        try:
            for attempt in range(1, max_attempts + 1):
                with self._lock:
                    current = self._jobs.get(name)
                    if not current or current.get("job_id") != job_id:
                        return
                    if cancel_event.is_set():
                        notification = None
                        if current.get("state") != "cancelled":
                            current.update({"state": "cancelled", "finished_at": _now()})
                            self._archive(current)
                            notification = dict(current)
                        cancelled = True
                    else:
                        cancelled = False
                        current.update({"state": "running", "started_at": current.get("started_at") or _now(), "attempt": attempt})
                if not cancelled and attempt == 1:
                    self._sync_operation_running(job_id)
                if cancelled:
                    if notification is not None:
                        self._notify(notification)
                    return
                try:
                    result = worker(cancel_event) if accepts_context else worker()
                    if cancel_event.is_set():
                        state = "cancelled"
                        if isinstance(result, dict):
                            result = dict(result)
                            result.setdefault("cancelled", True)
                        else:
                            result = {}
                    else:
                        state = "done"
                    notification = None
                    with self._lock:
                        current = self._jobs.get(name)
                        if current and current.get("job_id") == job_id:
                            current.update(_bounded_result(result))
                            current.update({
                                "state": state,
                                "finished_at": _now(),
                                "duration_seconds": round(time.monotonic() - started, 3),
                            })
                            self._archive(current)
                            notification = dict(current)
                    if notification is not None:
                        self._notify(notification)
                    return
                except Exception as error:  # worker isolation boundary
                    LOGGER.exception("Backend job %s failed on attempt %s", name, attempt)
                    if attempt < max_attempts and not cancel_event.is_set():
                        delay = min(MAX_BACKOFF_SECONDS, backoff_seconds * (2 ** (attempt - 1)))
                        cancel_event.wait(delay)
                        continue
                    notification = None
                    with self._lock:
                        current = self._jobs.get(name)
                        if current and current.get("job_id") == job_id:
                            current.update({
                                "state": "cancelled" if cancel_event.is_set() else "error",
                                "error": str(error)[:MAX_ERROR_LENGTH],
                                "finished_at": _now(),
                                "duration_seconds": round(time.monotonic() - started, 3),
                            })
                            self._archive(current)
                            notification = dict(current)
                    if notification is not None:
                        self._notify(notification)
                    return
        finally:
            with self._lock:
                self._inflight.discard(job_id)
                self._cancel_events.pop(job_id, None)
                self._futures.pop(job_id, None)
                # Drop the id->name mapping with the rest of the job's state.
                # It used to be popped only when the executor submit itself
                # failed, so a finished job's id kept resolving to its name for
                # the life of the process: cancel_by_id on a *finished*
                # operation then cancelled whatever job currently held that
                # name, and the dict grew by one entry per job forever.
                self._names_by_id.pop(job_id, None)

    def _drop_future(self, future):
        """Forget a finished future so completed jobs cannot accumulate."""
        with self._lock:
            for job_id, stored in list(self._futures.items()):
                if stored is future:
                    self._futures.pop(job_id, None)
                    break

    def cancel(self, name, expected_job_id=None):
        notification = None
        with self._lock:
            job = self._jobs.get(name)
            if not job or job.get("state") not in LEGACY_JOB_MACHINE.active:
                return False
            job_id = job.get("job_id")
            if expected_job_id is not None and str(job_id) != str(expected_job_id):
                return False
            event = self._cancel_events.get(job_id)
            if event:
                event.set()
            if job.get("state") == "queued":
                job.update({"state": "cancelled", "finished_at": _now()})
                future = self._futures.get(job_id)
                if future is not None and future.cancel():
                    self._futures.pop(job_id, None)
                    self._inflight.discard(job_id)
                self._cancel_events.pop(job_id, None)
                self._archive(job)
                notification = dict(job)
            else:
                try:
                    _get_operation_service().request_cancel(str(job_id))
                except Exception:
                    LOGGER.exception("Failed to request operation cancel for %s", job_id)
        if notification is not None:
            self._notify(notification)
        return True

    def shutdown(self, wait=True, cancel_futures=False):
        notifications = []
        with self._lock:
            for event in self._cancel_events.values():
                event.set()
            if cancel_futures:
                for _name, job in list(self._jobs.items()):
                    if job.get("state") != "queued":
                        continue
                    job_id = job.get("job_id")
                    future = self._futures.get(job_id)
                    if future is not None and not future.cancel():
                        continue
                    job.update({"state": "cancelled", "finished_at": _now()})
                    self._archive(job)
                    notifications.append(dict(job))
                    self._cancel_events.pop(job_id, None)
                    self._futures.pop(job_id, None)
                    self._inflight.discard(job_id)
        self._executor.shutdown(wait=wait, cancel_futures=cancel_futures)
        for job in notifications:
            self._notify(job)
