"""HealthHandlers capability handlers. Log, diagnostic, backup, and update endpoints."""

from pkg.state.cache import bump_plugin_epoch
import json
import copy
import urllib.parse
import zipfile

from api_errors import BackupFormatRetired, BadRequest, Conflict
from crash_report import build_preview
from cloud_sync import LibrarySyncUnavailable
from openbox import DATA, load_state
from routes.registry import route
from openbox_logging import read_diagnostic_log
from pkg.parity.parity_backup import (
    BACKUP_ITEMS,
    WRITABLE_BACKUP_FORMATS,
    create_backup,
    diff_manifests,
    restore_backup,
)
from pkg.parity.parity_redact import detach_state_view, redact_state_for_export
from updates import check_update, install_desktop_entry, install_update
from webapp_state import JOB_MANAGER, RUNNING, approved_backup_file, bump_media_epoch, clear_file_probe_cache, load_state_view, sync_cloud, transact_state

# Sync recovery snapshots are a local safety copy, not a user backup: they get
# their own folder/prefix so `keep` only ever prunes this family.
SYNC_RECOVERY_FOLDER = "backups/sync-recovery"
SYNC_RECOVERY_PREFIX = "OpenBoxSyncRecovery"
SYNC_RECOVERY_KEEP = 3

# Largest manifest.json a backup may carry before it is listed as invalid. Guards
# GET /api/backups against a corrupt or crafted archive with a hugely-compressed
# manifest (RH-176); mirrors `MAX_MANIFEST_BYTES` in
# crates/openbox-http/src/handlers/health.rs.
BACKUP_MANIFEST_MAX_BYTES = 1_048_576


class HealthHandlers:
    @route("GET", "/api/log")
    def _api_get_api_log(self, parsed):
        self.send_json(200, {"log": read_diagnostic_log(DATA.parent)})
        return

    @route("GET", "/api/diagnostic")
    def _api_get_api_diagnostic(self, parsed):
        recent_job_ids = []
        for job in JOB_MANAGER.history(limit=10):
            job_id = job.get("job_id")
            if job_id:
                recent_job_ids.append(job_id)
        for job in JOB_MANAGER.snapshots().values():
            job_id = job.get("job_id")
            if job_id and job_id not in recent_job_ids:
                recent_job_ids.append(job_id)
        preview = build_preview(DATA.parent, recent_job_ids=recent_job_ids[:10])
        self.send_json(200, {"report": json.dumps(preview, indent=2)})
        return

    @route("GET", "/api/update")
    def _api_get_api_update(self, parsed):
        try:
            payload = check_update()
        except (ValueError, OSError, TypeError, AttributeError) as error:
            raise BadRequest(str(error)) from None
        last_checked = load_state_view().get("settings", {}).get("last_update_check", "")
        self.send_json(200, {**payload, "last_checked": last_checked})
        return

    @route("GET", "/api/backup")
    def _api_get_api_backup(self, parsed):
        export = redact_state_for_export(detach_state_view(load_state_view()))
        data = json.dumps(export, indent=2).encode()
        self.send_response(200)
        self.headers_common("application/json")
        self.send_header(
            "Content-Disposition",
            'attachment; filename="openbox-portable-redacted-export.json"',
        )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        return

    @route("GET", "/api/backup/manifest")
    def _api_get_api_backup_manifest(self, parsed):
        self.send_json(200, {"items": sorted(BACKUP_ITEMS)})
        return

    @route("GET", "/api/backups")
    def _api_get_api_backups(self, parsed):
        folder = DATA.parent / "backups"
        found = []
        for path in folder.glob("OpenBoxBackup-*.zip"):
            try:
                found.append((path.stat(), path))
            except OSError:
                # Retention rotated this one away between glob() and stat();
                # letting it raise turned the whole listing into a 500.
                continue
        backups = []
        for stat_result, path in sorted(found, key=lambda item: item[0].st_mtime, reverse=True):
            try:
                with zipfile.ZipFile(path) as package:
                    manifest = {}
                    if "manifest.json" in package.namelist():
                        with package.open("manifest.json") as raw_manifest:
                            # Bounded read: `ZipFile.read` would decompress the whole
                            # entry into memory first (RH-176).
                            data = raw_manifest.read(BACKUP_MANIFEST_MAX_BYTES + 1)
                        if len(data) > BACKUP_MANIFEST_MAX_BYTES:
                            raise ValueError("manifest.json is too large")
                        manifest = json.loads(data)
            except FileNotFoundError:
                # Rotated away while the manifest was being read.
                continue
            # `json.JSONDecodeError` is a `ValueError`, which covers a corrupt manifest.
            except (OSError, ValueError, zipfile.BadZipFile, KeyError):
                manifest = {"items": [], "invalid": True}
            backups.append({
                "name": path.name,
                "path": str(path),
                "size": stat_result.st_size,
                "created": manifest.get("created", ""),
                "items": manifest.get("items", []),
                "invalid": bool(manifest.get("invalid")),
            })
        self.send_json(200, {"backups": backups})
        return

    @route("POST", "/api/cloud/sync")
    def _api_post_api_cloud_sync(self, payload):
        self.run_cloud_sync(payload)

    @route("POST", "/api/update/install")
    def _api_post_api_update_install(self, payload):
        self.run_update_install(payload)

    @route("POST", "/api/desktop/install")
    def _api_post_api_desktop_install(self, payload):
        self.send_json(200, {"desktop": install_desktop_entry()})

    @route("POST", "/api/backup/create")
    def _api_post_api_backup_create(self, payload):
        self.create_library_backup(payload)

    @route("POST", "/api/backup/restore")
    def _api_post_api_backup_restore(self, payload):
        self.restore_library_backup(payload)

    @route("GET", "/api/v2/backup/diff")
    def _api_get_api_v2_backup_diff(self, parsed):
        """Compare current library state against a backup archive (1.7.2)."""
        qs = getattr(parsed, "query", "") or ""
        params = urllib.parse.parse_qs(qs)
        archive_name = (params.get("archive", [""])[0] or "").strip()
        if not archive_name:
            self.send_json(400, {"error": "archive parameter required"})
            return
        # approved_backup_file raises (never returns falsy) on a missing or
        # unapproved path; map those to 404/400 instead of letting a missing
        # archive surface as a generic 400 with the resolved absolute path.
        try:
            archive = approved_backup_file(archive_name)
        except FileNotFoundError:
            archive = None
        except ValueError:
            self.send_json(400, {"error": "backup archive is not an approved OpenBox backup"})
            return
        if not archive:
            self.send_json(404, {"error": "backup archive not found"})
            return
        try:
            state = load_state_view()
            result = diff_manifests(state, archive)
            self.send_json(200, result)
        except ValueError as error:
            self.send_json(400, {"error": str(error)})
        return

    def create_library_backup(self, payload):
        items = payload.get("items", ["library", "settings"])
        keep = int(payload.get("keep", 0))
        try:
            format_version = int(payload.get("format", 2))
        except (TypeError, ValueError) as error:
            raise BadRequest("Backup format must be an integer.") from error
        if format_version not in WRITABLE_BACKUP_FORMATS:
            raise BackupFormatRetired(
                "OpenBox 2.1 writes backup format 2 only. Use a 2.0.x build for a 1.19-compatible export.",
                detail={"retired": format_version, "writable": list(WRITABLE_BACKUP_FORMATS), "since": "2.1.0"},
            )

        def worker(_cancel_event):
            state = load_state()
            archive = create_backup(DATA.parent, state, items, keep=keep, running_map=RUNNING, format_version=format_version)
            return {"archive": str(archive), "name": archive.name}

        job = JOB_MANAGER.submit("library-backup", worker)
        self.send_json(202, {"state": "queued", "job_id": job["job_id"]})

    def restore_library_backup(self, payload):
        raw_path = str(payload.get("path", "") or "").strip()
        if not raw_path:
            raise BadRequest("Backup path is required.")
        try:
            archive = approved_backup_file(raw_path)
        except (ValueError, FileNotFoundError) as error:
            raise BadRequest(str(error)) from error
        items = payload.get("items")
        force = bool(payload.get("force"))

        def worker(_cancel_event):
            # The restore overwrites library.json out of band, so it has to own
            # the state lock for its whole duration: a concurrent writer that
            # read the old state would otherwise save it back over the restore.
            from pkg.state.cache import SQLITE_READ_MODEL, STATE_LOCK, invalidate_state_cache

            with STATE_LOCK:
                result = restore_backup(archive, DATA.parent, items=items, running_map=RUNNING, force=force)
            # library.json changed behind every cache's back; without this every
            # read keeps answering from the pre-restore state (Rust calls
            # `app.invalidate_caches()` for the same reason). The restore also
            # swaps the media tree, so the file probe cache and the plugin epoch
            # have to move with it.
            invalidate_state_cache()
            clear_file_probe_cache()
            bump_plugin_epoch()
            SQLITE_READ_MODEL.invalidate()
            SQLITE_READ_MODEL.schedule_rebuild()
            restored = result["items"]
            if "media" in restored:
                bump_media_epoch()
            return {"restored": restored, "files": result["files"]}

        job = JOB_MANAGER.submit("library-restore", worker)
        self.send_json(202, {"state": "queued", "job_id": job["job_id"]})

    def run_cloud_sync(self, payload):
        def worker(_cancel_event):
            return sync_cloud()

        job = JOB_MANAGER.submit("cloud-sync", worker)
        self.send_json(202, {"state": "queued", "job_id": job["job_id"]})

    def run_update_install(self, payload):
        def worker(_cancel_event):
            update = check_update()
            return install_update(update)

        job = JOB_MANAGER.submit("updater-install", worker)
        self.send_json(202, {"state": "queued", "job_id": job["job_id"]})

    @route("POST", "/api/v2/library/sync/publish")
    def _api_post_api_v2_library_sync_publish(self, payload):
        if isinstance(payload, dict) and payload.get("protocol") == "v3":
            from pkg.parity.parity_library_sync import SyncFolderError, SyncStaleError, publish_outbox, state_token, sync_enabled

            state = load_state_view()
            if not sync_enabled(state):
                self.send_json(400, {"error": "Enable library synchronization before publishing.", "code": "SYNC_NOT_ENABLED"})
                return
            folder = str(state.get("settings", {}).get("cloud_folder", "") or "")
            if not folder:
                raise BadRequest("Configure a mounted cloud sync folder first.")
            base_token = state_token(state)
            pending = list((state.get("library_sync") or {}).get("outbox", []))
            detached = copy.deepcopy(state)
            try:
                result = publish_outbox(detached, folder)
            except (SyncFolderError, OSError, ValueError) as error:
                raise BadRequest(str(error)) from None

            def acknowledge(current):
                if state_token(current) != base_token:
                    raise SyncStaleError("Local library changed while sync was publishing; retry the operation.")
                metadata = current.setdefault("library_sync", {})
                ids = {item.get("event_id") for item in pending if isinstance(item, dict)}
                metadata["outbox"] = [item for item in metadata.get("outbox", []) if item.get("event_id") not in ids]
                return len(ids)

            try:
                acknowledged = transact_state(acknowledge)[1]
            except SyncStaleError as error:
                raise Conflict(str(error), code="SYNC_PUBLISH_STALE") from None
            self.send_json(200, {**result, "acknowledged": acknowledged, "protocol": "v3"})
            return
        error = LibrarySyncUnavailable()
        self.send_json(503, {"error": error.message, "code": error.code})

    @route("POST", "/api/v2/library/sync/pull")
    def _api_post_api_v2_library_sync_pull(self, payload):
        error = LibrarySyncUnavailable()
        self.send_json(503, {"error": error.message, "code": error.code})

    @route("POST", "/api/v2/library/sync/preview")
    def _api_post_api_v2_library_sync_preview(self, payload):
        """Preview the opt-in causal catalog transport without mutating state."""
        from pkg.parity.parity_library_sync import (
            SyncValidationError,
            preview_sync,
            read_events,
            sync_enabled,
        )

        state = load_state_view()
        if not sync_enabled(state):
            self.send_json(400, {"error": "Enable library synchronization before reviewing changes.", "code": "SYNC_NOT_ENABLED"})
            return
        folder = str(state.get("settings", {}).get("cloud_folder", "") or "")
        try:
            incoming = payload.get("events") if isinstance(payload, dict) and isinstance(payload.get("events"), list) else read_events(folder)
            plan = preview_sync(state, incoming)
        except (SyncValidationError, OSError, ValueError) as error:
            self.send_json(400, {"error": str(error), "code": "SYNC_INVALID"})
            return
        self.send_json(200, plan)

    @route("POST", "/api/v2/library/sync/apply")
    def _api_post_api_v2_library_sync_apply(self, payload):
        """Apply a reviewed causal sync plan at the state transaction boundary."""
        from pkg.parity.parity_library_sync import SyncStaleError, SyncValidationError, apply_sync, sync_enabled

        state = load_state_view()
        if not sync_enabled(state):
            self.send_json(400, {"error": "Enable library synchronization before applying changes.", "code": "SYNC_NOT_ENABLED"})
            return
        plan = payload.get("plan") if isinstance(payload, dict) else None
        if not isinstance(plan, dict):
            raise BadRequest("A reviewed sync plan is required.")
        conflicts = payload.get("conflicts") if isinstance(payload, dict) else None
        # Preserve a local recovery point before replacing catalog records.
        # The archive is created outside the state transaction so filesystem
        # work never extends the commit lock; a failed snapshot aborts apply.
        try:
            # A dedicated folder and prefix keep the three-deep sync recovery
            # rotation from pruning the user's full/weekly backups: `keep=3` in
            # the shared folder deleted every older OpenBoxBackup archive.
            recovery = create_backup(
                DATA.parent,
                state,
                ["library"],
                keep=SYNC_RECOVERY_KEEP,
                running_map=RUNNING,
                prefix=SYNC_RECOVERY_PREFIX,
                folder=SYNC_RECOVERY_FOLDER,
            )
        except (OSError, ValueError) as error:
            raise BadRequest(f"Unable to create sync recovery backup: {error}") from None

        def mutate(current):
            current.setdefault("library_sync", {})["_suppress_local_recording"] = True
            return apply_sync(current, plan, conflicts=conflicts)

        try:
            result = transact_state(mutate)[1]
        except SyncStaleError as error:
            raise Conflict(str(error), code="SYNC_PREVIEW_STALE") from None
        except SyncValidationError as error:
            raise BadRequest(str(error)) from None
        self.send_json(200, {
            "applied": result.get("applied", 0),
            "conflicts": result.get("conflicts", []),
            "changed": result.get("changed", False),
            "recovery_backup": recovery.name,
        })
