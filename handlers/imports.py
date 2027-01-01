"""ImportsHandlers capability handlers. Import sources, storefront catalogs, and import exclusions."""

import logging
import subprocess
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs

from api_errors import BadRequest, Conflict
from arcade import import_arcade
from emulators import install_emulator
from routes.registry import route
from importers import import_epic, import_heroic, import_lutris, import_steam
from openbox import DATA, load_state
from pkg.parity.parity_import import import_rpcs3_hdd, import_scummvm, import_vita3k
from pkg.parity.parity_import_policy import add_exclusion, filter_imported, list_exclusions, remove_exclusion
from pkg.parity.parity_legacy_import import import_msu1, import_pico8, import_whdload
from pkg.parity.parity_plugin_storefront import list_storefront_plugins, plugin_storefront_catalog, plugin_storefront_import
from pkg.parity.parity_premium import import_loose_arcade, import_xbox360_folder
from pkg.parity.parity_storefront import catalog_entries_to_games, storefront_catalog
from pkg.parity.parity_storefront_windows import (
    import_ea as import_ea_windows,
    import_gog as import_gog_windows,
    import_ubisoft as import_ubisoft_windows,
)
from webapp_state import (
    JOB_MANAGER,
    broadcast_event,
    clear_file_probe_cache,
    import_folder_path,
    load_state_view,
    merge_imported_games,
    transact_state,
)
from pkg.state.imports import (
    apply_relink_selections,
    collect_import_sources,
    get_import_progress,
    import_folder_path_detailed,
    init_import_progress_if_new,
    read_storefront_status,
    set_import_progress,
    storefront_scan_worker,
    storefront_source_ids,
    update_import_progress,
)
from pkg.platform_compat import platform_features
from settings_schema import normalize_relink_mode

LOGGER = logging.getLogger("openbox")

SUPPORTED_STOREFRONT_IMPORT_SOURCES = {"steam", "heroic", "lutris", "gameyfin"}


def _initial_import_snapshot(job_id: str, mode: str, sources: list[str]) -> dict:
    return {
        "type": "import.scan",
        "active": True,
        "job_id": job_id,
        "mode": mode,
        "state": "queued",
        "phase": "scanning",
        "source_path": sources[0] if sources else "",
        "current_path": "",
        "current_title": "",
        "current": 0,
        "total": len(sources),
        "added": 0,
        "relinked": 0,
        "skipped": 0,
        "ambiguous": 0,
        "errors": 0,
        "sources": list(sources),
        "relinked_items": [],
        "pending_relinks": [],
        "ambiguous_relinks": [],
    }


def _emit_import_progress(snapshot: dict) -> None:
    broadcast_event("job.progress", snapshot)


def queue_import_job(mode: str, folder: str | None = None, relink_mode: str | None = None, inspect_archives=None) -> dict:
    """Queue an async folder, watch-folder, or redo-all import job."""
    clean_mode = str(mode or "").strip().casefold()
    if clean_mode == "folder":
        raw_folder = str(folder or "").strip()
        if not raw_folder:
            raise BadRequest("Folder path is required.")
        expanded = Path(raw_folder).expanduser()
        if not expanded.is_dir():
            raise BadRequest(f"Folder does not exist: {expanded}")
        job_name = "import-folder"
        sources = [raw_folder]
    elif clean_mode in ("watch", "redo_all"):
        state = load_state_view()
        sources = collect_import_sources(state)
        job_name = "import-watch" if clean_mode == "watch" else "import-redo"
    else:
        raise BadRequest("mode must be 'folder', 'watch', or 'redo_all'.")

    relink_override = normalize_relink_mode(relink_mode) if relink_mode is not None else None

    def _report_ctx(ctx, **kwargs):
        if hasattr(ctx, "progress"):
            try:
                ctx.progress(**kwargs)
            except Exception:
                pass

    def worker(ctx):
        job_id = str(getattr(ctx, "job_id", "") or "")
        total_added = 0
        total_found = 0
        total_relinked = 0
        total_skipped = 0
        total_ambiguous = 0
        total_errors = 0
        all_relinked_items = []
        all_pending_relinks = []
        all_ambiguous_relinks = []
        error_messages = []
        total_sources = len(sources)

        running = _initial_import_snapshot(job_id, clean_mode, sources)
        running["state"] = "running"
        running["phase"] = "scanning"
        _emit_import_progress(set_import_progress(running))
        _report_ctx(ctx, phase="scanning", current=0, total=total_sources, message=f"Scanning {total_sources} source folder(s)...")

        for src_idx, src in enumerate(sources):
            if ctx is not None and hasattr(ctx, "is_set") and ctx.is_set():
                cancelled_snap = update_import_progress({
                    "active": False,
                    "state": "cancelled",
                    "phase": "done",
                    "added": total_added,
                    "relinked": total_relinked,
                    "skipped": total_skipped,
                    "ambiguous": total_ambiguous,
                    "errors": total_errors,
                })
                _emit_import_progress(cancelled_snap)
                return {
                    "cancelled": True,
                    "added": total_added,
                    "found": total_found,
                    "relinked": total_relinked,
                    "skipped": total_skipped,
                    "ambiguous": total_ambiguous,
                    "errors": error_messages,
                }

            base_a, base_r, base_s, base_amb, base_e = (
                total_added,
                total_relinked,
                total_skipped,
                total_ambiguous,
                total_errors,
            )

            def progress_cb(ev, _src=src, _ba=base_a, _br=base_r, _bs=base_s, _bamb=base_amb, _be=base_e):
                if not isinstance(ev, dict):
                    return
                patch = {"active": True, "state": "running"}
                for k in ("phase", "source_path", "current_path", "current_title", "current", "total"):
                    if k in ev:
                        patch[k] = ev[k]
                patch["added"] = _ba + int(ev.get("added") or 0)
                patch["relinked"] = _br + int(ev.get("relinked") or 0)
                patch["skipped"] = _bs + int(ev.get("skipped") or 0)
                patch["ambiguous"] = _bamb + int(ev.get("ambiguous") or 0)
                patch["errors"] = _be
                snap = update_import_progress(patch)
                _emit_import_progress(snap)
                _report_ctx(
                    ctx,
                    phase=ev.get("phase") or "importing",
                    current=int(ev.get("current") or 0),
                    total=int(ev.get("total") or 0),
                    message=f"Importing {ev.get('current_title') or _src}",
                )

            try:
                res = import_folder_path_detailed(
                    src,
                    recommend=False,
                    relink_mode=relink_override,
                    inspect_archives=inspect_archives,
                    progress_cb=progress_cb,
                )
                total_added += int(res.get("added") or 0)
                total_found += int(res.get("found") or 0)
                total_relinked += int(res.get("relinked") or 0)
                total_skipped += int(res.get("skipped") or 0)
                total_ambiguous += len(res.get("ambiguous_relinks") or [])
                all_relinked_items.extend(res.get("relinked_items") or [])
                all_pending_relinks.extend(res.get("pending_relinks") or [])
                all_ambiguous_relinks.extend(res.get("ambiguous_relinks") or [])
            except (OSError, ValueError) as error:
                total_errors += 1
                error_messages.append(f"{src}: {error}")

            step_snap = update_import_progress({
                "source_path": src,
                "current": src_idx + 1,
                "total": total_sources,
                "added": total_added,
                "relinked": total_relinked,
                "skipped": total_skipped,
                "ambiguous": total_ambiguous,
                "errors": total_errors,
                "relinked_items": all_relinked_items,
                "pending_relinks": all_pending_relinks,
                "ambiguous_relinks": all_ambiguous_relinks,
            })
            _emit_import_progress(step_snap)

        if total_added > 0 or total_relinked > 0:
            clear_file_probe_cache()
        if ctx is not None and hasattr(ctx, "is_set") and ctx.is_set():
            final_state = "cancelled"
        elif total_errors > 0 and total_added == 0 and total_relinked == 0 and total_sources > 0:
            final_state = "failed"
        else:
            final_state = "succeeded"
        done_snap = update_import_progress({
            "active": False,
            "state": final_state,
            "phase": "done",
            "current": total_sources,
            "total": total_sources,
            "added": total_added,
            "relinked": total_relinked,
            "skipped": total_skipped,
            "ambiguous": total_ambiguous,
            "errors": total_errors,
            "relinked_items": all_relinked_items,
            "pending_relinks": all_pending_relinks,
            "ambiguous_relinks": all_ambiguous_relinks,
        })
        _emit_import_progress(done_snap)
        _report_ctx(
            ctx,
            phase="done",
            current=total_sources,
            total=total_sources,
            message=f"Import complete: {total_added} added, {total_relinked} relinked",
        )
        return {
            "added": total_added,
            "found": total_found,
            "relinked": total_relinked,
            "skipped": total_skipped,
            "ambiguous": total_ambiguous,
            "errors": error_messages,
        }

    job = JOB_MANAGER.submit(
        job_name,
        worker,
        replace=True,
        operation_type="import.scan",
        input_data={"mode": clean_mode, "sources": sources},
    )
    job_id = str(job.get("job_id") or "")
    queued_snap = init_import_progress_if_new(_initial_import_snapshot(job_id, clean_mode, sources))
    if queued_snap is not None:
        _emit_import_progress(queued_snap)
    return {
        "ok": True,
        "job_id": job_id,
        "status": "queued",
        "mode": clean_mode,
        "sources": sources,
    }

def _require_native_storefronts(source):
    # GOG, EA, and Ubisoft importers read Windows registry/PATH state (ADR 0086).
    if not platform_features()["native_storefronts"]:
        raise BadRequest(f"{source.upper()} import is only available on Windows.")

def _required_folder_path(payload):
    value = payload.get("folder", "")
    if value is None:
        raise BadRequest("Folder path is required.")
    folder = str(value)
    if not folder.strip():
        raise BadRequest("Folder path is required.")
    return folder
def _existing_source_path(raw, label):
    """Expand ``~`` and require an existing import source file.

    LaunchBox and ES-DE importers rejected ``~/LaunchBox/Metadata.xml`` outright:
    the tilde was never expanded, so the file "did not exist".
    """
    text = str(raw or "").strip()
    if not text:
        raise BadRequest("xml_path is required.")
    path = Path(text).expanduser()
    if not path.is_file():
        raise BadRequest(f"{label} not found: {text}")
    return str(path)


def _extract_import_options(payload, supplied_plan=None, *, invalid_code=None):
    if "options" in payload and payload["options"] is not None:
        if not isinstance(payload["options"], dict):
            raise BadRequest("options must be an object.", code=invalid_code)
        return payload["options"]
    if isinstance(supplied_plan, dict) and "options" in supplied_plan and supplied_plan["options"] is not None:
        if not isinstance(supplied_plan["options"], dict):
            raise BadRequest("plan.options must be an object.", code=invalid_code)
        return supplied_plan["options"]
    return {}


def _optional_non_empty_str(payload, key, *, invalid_code=None):
    if key not in payload:
        return None
    val = payload[key]
    if not isinstance(val, str) or not val.strip():
        raise BadRequest(f"{key} must be a non-empty string.", code=invalid_code)
    return val.strip()


def _send_import_result(handler, added, found, **extra):
    clear_file_probe_cache()
    payload = {"added": added, "found": found}
    payload.update(extra)
    handler.send_json(200, payload)


class ImportsHandlers:
    @route("GET", "/api/v2/storefronts")
    def _api_get_api_v2_storefronts(self, parsed):
        """Built-in and plugin storefronts with redacted plugin settings."""
        features = platform_features()
        # Only list built-ins this host can import from (ADR 0086).
        builtin_sources = ["steam", "gameyfin"]
        if features["heroic"]:
            builtin_sources.append("heroic")
        if features["lutris"]:
            builtin_sources.append("lutris")
        if features["native_storefronts"]:
            builtin_sources.extend(("gog", "ea", "ubisoft"))
        builtins = [
            {"id": source, "name": source.title(), "kind": "builtin", "installed": True}
            for source in builtin_sources
        ]
        plugins = [
            {**item, "kind": "plugin", "installed": None}
            for item in list_storefront_plugins(DATA.parent / "plugins")
        ]
        self.send_json(200, {"storefronts": builtins + plugins})
        return

    @route("POST", "/api/v2/storefronts/plugin/catalog")
    def _api_post_api_v2_storefronts_plugin_catalog(self, payload):
        plugin_id = str(payload.get("plugin_id") or "").strip()
        entries = plugin_storefront_catalog(
            plugin_id,
            installed_only=bool(payload.get("installed_only")),
            uninstalled_only=bool(payload.get("uninstalled_only")),
            plugins_dir=DATA.parent / "plugins",
        )
        self.send_json(200, {"plugin_id": plugin_id, "entries": entries[:2000]})
        return

    @route("POST", "/api/v2/storefronts/plugin/import")
    def _api_post_api_v2_storefronts_plugin_import(self, payload):
        plugin_id = str(payload.get("plugin_id") or "").strip()
        imported = plugin_storefront_import(
            plugin_id,
            installed_only=bool(payload.get("installed_only")),
            uninstalled_only=bool(payload.get("uninstalled_only")),
            plugins_dir=DATA.parent / "plugins",
        )
        def identity(game):
            return ("plugin", plugin_id, str(game.get("game_id", "")))

        added, found = merge_imported_games(imported, identity)
        _send_import_result(self, added, found, imported=len(imported), plugin_id=plugin_id)
        return

    @route("GET", "/api/v2/storefront/status")
    def _api_get_api_v2_storefront_status(self, parsed):
        self.send_json(200, read_storefront_status())
        return

    @route("POST", "/api/v2/storefront/scan")
    def _api_post_api_v2_storefront_scan(self, payload):
        known = storefront_source_ids(DATA.parent / "plugins")
        raw_sources = payload.get("sources")
        if raw_sources is None:
            sources = list(known)
        elif isinstance(raw_sources, list) and len(raw_sources) <= 20:
            sources = []
            for value in raw_sources:
                source = str(value or "").strip().casefold()
                if source not in known:
                    raise BadRequest(f"Unknown storefront source: {source or '(blank)'}")
                if source not in sources:
                    sources.append(source)
        else:
            raise BadRequest("sources must be a list of storefront ids.")
        include_uninstalled = bool(payload.get("include_uninstalled", True))
        if not sources:
            raise BadRequest("At least one storefront source is required.")

        def worker(cancel_event):
            return storefront_scan_worker(
                cancel_event, sources=sources, include_uninstalled=include_uninstalled
            )

        job = JOB_MANAGER.submit("storefront-scan", worker, replace=True)
        self.send_json(202, {"job_id": job["job_id"], "sources": sources})
        return

    @route("GET", "/api/storefront/catalog")
    def _api_get_api_storefront_catalog(self, parsed):
        source = parse_qs(parsed.query).get("source", [""])[0]
        try:
            self.send_json(200, {"catalog": storefront_catalog(source, settings=load_state_view().get("settings", {}))})
        except (ValueError, OSError, FileNotFoundError, subprocess.SubprocessError) as error:
            raise BadRequest(str(error)) from None
        return
    @route("GET", "/api/import/exclusions")
    def _api_get_api_import_exclusions(self, parsed):
        self.send_json(200, {"exclusions": list_exclusions(load_state_view())})
        return

    @route("GET", "/api/v2/import/progress")
    def _api_get_api_v2_import_progress(self, parsed):
        self.send_json(200, get_import_progress())
        return

    @route("POST", "/api/v2/import/run")
    def _api_post_api_v2_import_run(self, payload):
        mode = str(payload.get("mode") or "").strip()
        folder = payload.get("folder")
        relink_mode = payload.get("relink_mode")
        inspect_archives = payload.get("inspect_archives")
        if relink_mode is not None and not isinstance(relink_mode, str):
            relink_mode = None
        if inspect_archives is not None and not isinstance(inspect_archives, bool):
            inspect_archives = None
        result = queue_import_job(
            mode,
            folder=str(folder) if isinstance(folder, str) else None,
            relink_mode=relink_mode,
            inspect_archives=inspect_archives,
        )
        self.send_json(202, result)

    @route("POST", "/api/v2/import/relink")
    def _api_post_api_v2_import_relink(self, payload):
        selections = payload.get("selections")
        if not isinstance(selections, list):
            raise BadRequest("selections must be an array.")
        result = apply_relink_selections(selections)
        if result.get("relinked"):
            clear_file_probe_cache()
        self.send_json(200, result)

    @route("POST", "/api/import")
    def _api_post_api_import(self, payload):
        self.import_folder(payload)

    @route("POST", "/api/import/wizard")
    def _api_post_api_import_wizard(self, payload):
        self.import_wizard(payload)

    @route("POST", "/api/import/xbox360")
    def _api_post_api_import_xbox360(self, payload):
        self.import_xbox360(payload)

    @route("POST", "/api/import/loose-arcade")
    def _api_post_api_import_loose_arcade(self, payload):
        self.import_loose_arcade_route(payload)

    @route("POST", "/api/import/watch")
    def _api_post_api_import_watch(self, payload):
        self.scan_watch_folders(payload)

    @route("POST", "/api/import/steam")
    def _api_post_api_import_steam(self, payload):
        self.import_steam_games()

    @route("POST", "/api/import/heroic")
    def _api_post_api_import_heroic(self, payload):
        self.import_heroic_games()

    @route("POST", "/api/import/lutris")
    def _api_post_api_import_lutris(self, payload):
        self.import_lutris_games()

    @route("POST", "/api/import/epic")
    def _api_post_api_import_epic(self, payload):
        self.import_epic_games()

    @route("POST", "/api/v2/import/gog")
    def _api_post_api_v2_import_gog(self, payload):
        if not isinstance(payload, dict):
            raise BadRequest("body must be an object")
        self.import_gog_games()

    @route("POST", "/api/v2/import/ea")
    def _api_post_api_v2_import_ea(self, payload):
        if not isinstance(payload, dict):
            raise BadRequest("body must be an object")
        self.import_ea_games()

    @route("POST", "/api/v2/import/ubisoft")
    def _api_post_api_v2_import_ubisoft(self, payload):
        if not isinstance(payload, dict):
            raise BadRequest("body must be an object")
        self.import_ubisoft_games()

    @route("POST", "/api/import/arcade")
    def _api_post_api_import_arcade(self, payload):
        self.import_arcade_games(payload)

    @route("POST", "/api/import/scummvm")
    def _api_post_api_import_scummvm(self, payload):
        self.import_scummvm_games()

    @route("POST", "/api/import/rpcs3")
    def _api_post_api_import_rpcs3(self, payload):
        self.import_rpcs3_games()

    @route("POST", "/api/import/vita3k")
    def _api_post_api_import_vita3k(self, payload):
        self.import_vita3k_games()

    @route("POST", "/api/v2/import/pico8")
    def _api_post_api_v2_import_pico8(self, payload):
        self.import_legacy_games(payload, import_pico8, "PICO-8")

    @route("POST", "/api/v2/import/msu1")
    def _api_post_api_v2_import_msu1(self, payload):
        self.import_legacy_games(payload, import_msu1, "MSU-1")

    @route("POST", "/api/v2/import/whdload")
    def _api_post_api_v2_import_whdload(self, payload):
        self.import_legacy_games(payload, import_whdload, "WHDLoad")

    @route("POST", "/api/storefront/import")
    def _api_post_api_storefront_import(self, payload):
        self.import_storefront_catalog(payload)

    @route("POST", "/api/import/exclusions")
    def _api_post_api_import_exclusions(self, payload):
        self.add_import_exclusion(payload)

    @route("POST", "/api/import/exclusions/delete")
    def _api_post_api_import_exclusions_delete(self, payload):
        self.remove_import_exclusion(payload)

    @route("POST", "/api/v2/import/launchbox/preview")
    def _api_post_api_v2_import_launchbox_preview(self, payload):
        from pkg.parity.parity_launchbox_import import LaunchBoxImportError, preview_import

        xml_path = _existing_source_path(payload.get("xml_path"), "LaunchBox XML")
        options = _extract_import_options(payload)
        state = load_state_view()
        try:
            report = preview_import(xml_path, state, options=options)
        except LaunchBoxImportError as error:
            raise BadRequest(str(error)) from None
        self.send_json(200, report)

    @route("POST", "/api/v2/import/launchbox/apply")
    def _api_post_api_v2_import_launchbox_apply(self, payload):
        from pkg.parity.parity_launchbox_import import (
            LaunchBoxImportError,
            StaleImportPlan,
            apply_compact_import_plan,
            apply_import_plan,
            build_import_plan,
            parse_launchbox_xml,
        )

        xml_path = _existing_source_path(payload.get("xml_path"), "LaunchBox XML")
        has_plan_key = "plan" in payload
        has_review_keys = any(k in payload for k in ("preview_token", "source_digest", "state_revision"))
        supplied_plan = None
        if has_plan_key:
            raw_plan = payload.get("plan")
            if (
                not isinstance(raw_plan, dict)
                or not isinstance(raw_plan.get("preview_token"), str)
                or not raw_plan["preview_token"].strip()
            ):
                raise BadRequest("A valid LaunchBox import plan is required.")
            supplied_plan = raw_plan
        options = _extract_import_options(payload, supplied_plan)
        req_token = _optional_non_empty_str(payload, "preview_token")
        req_digest = _optional_non_empty_str(payload, "source_digest")
        req_revision = _optional_non_empty_str(payload, "state_revision")
        if supplied_plan is None and has_review_keys and (req_token is None or req_digest is None):
            raise BadRequest("Compact LaunchBox apply requires both preview_token and source_digest.")
        try:
            parsed = parse_launchbox_xml(xml_path)
        except LaunchBoxImportError as error:
            raise BadRequest(str(error)) from None
        parsed_digest = str(parsed.get("source_digest") or "")
        if supplied_plan is not None:
            if supplied_plan.get("source_digest") is not None and str(supplied_plan.get("source_digest")) != parsed_digest:
                raise Conflict(
                    "LaunchBox XML changed since the preview; review it again.",
                    code="LAUNCHBOX_STALE_PLAN",
                )
            if req_digest is not None and req_digest != parsed_digest:
                raise Conflict(
                    "LaunchBox XML changed since the preview; review it again.",
                    code="LAUNCHBOX_STALE_PLAN",
                )

            def mutate(current):
                if req_revision is not None:
                    canonical = build_import_plan(parsed, current, options=options)
                    if str(canonical.get("state_revision") or "") != req_revision:
                        raise StaleImportPlan(
                            "OpenBox library or exclusions changed since the LaunchBox preview; review it again."
                        )
                result_state = apply_import_plan(
                    supplied_plan,
                    current,
                    preview_token=req_token or supplied_plan.get("preview_token"),
                    source_digest=req_digest or parsed_digest,
                    source=parsed,
                    options=options,
                )
                current["games"] = result_state["games"]
                current["import_counts"] = result_state.get("import_counts", {})
                return result_state.get("import_counts", {})

            try:
                result = transact_state(mutate)[1]
            except StaleImportPlan as error:
                raise Conflict(str(error), code="LAUNCHBOX_STALE_PLAN") from None
            except ValueError as error:
                raise BadRequest(str(error)) from None
        elif has_review_keys:
            if req_digest != parsed_digest:
                raise Conflict(
                    "LaunchBox XML changed since the preview; review it again.",
                    code="LAUNCHBOX_STALE_PLAN",
                )

            def mutate(current):
                result_state = apply_compact_import_plan(
                    parsed,
                    current,
                    preview_token=req_token,
                    source_digest=req_digest,
                    state_revision=req_revision,
                    options=options,
                )
                current["games"] = result_state["games"]
                current["import_counts"] = result_state.get("import_counts", {})
                return result_state.get("import_counts", {})

            try:
                result = transact_state(mutate)[1]
            except StaleImportPlan as error:
                raise Conflict(str(error), code="LAUNCHBOX_STALE_PLAN") from None
            except ValueError as error:
                raise BadRequest(str(error)) from None
        else:
            def mutate(current):
                canonical = build_import_plan(parsed, current, options=options)
                result_state = apply_import_plan(
                    canonical,
                    current,
                    preview_token=canonical["preview_token"],
                    source_digest=parsed_digest,
                    options=options,
                )
                current["games"] = result_state["games"]
                current["import_counts"] = result_state.get("import_counts", {})
                return result_state.get("import_counts", {})

            try:
                result = transact_state(mutate)[1]
            except StaleImportPlan as error:
                raise Conflict(str(error), code="LAUNCHBOX_STALE_PLAN") from None
        clear_file_probe_cache()
        broadcast_event("library.imported", {"source": "launchbox", "added": result.get("added", 0)})
        self.send_json(200, result)

    @route("POST", "/api/v2/import/esde/preview")
    def _api_post_api_v2_import_esde_preview(self, payload):
        from pkg.parity.parity_esde_import import ESDEImportError, build_import_plan, parse_gamelist

        xml_path = _existing_source_path(payload.get("xml_path", payload.get("gamelist", "")), "ES-DE gamelist")
        options = _extract_import_options(payload, invalid_code="ESDE_INVALID_PLAN")
        try:
            parsed = parse_gamelist(xml_path)
            plan = build_import_plan(parsed, load_state_view(), options=options)
        except ESDEImportError as error:
            raise BadRequest(str(error), code="ESDE_INVALID_SOURCE") from error
        self.send_json(200, plan)

    @route("POST", "/api/v2/import/esde/apply")
    def _api_post_api_v2_import_esde_apply(self, payload):
        from pkg.parity.parity_esde_import import (
            ESDEImportError,
            StaleESDEPlan,
            apply_compact_import_plan,
            apply_import_plan,
            build_import_plan,
            parse_gamelist,
        )

        xml_path = _existing_source_path(payload.get("xml_path", payload.get("gamelist", "")), "ES-DE gamelist")
        has_plan_key = "plan" in payload
        has_review_keys = any(k in payload for k in ("preview_token", "source_digest", "state_revision"))
        submitted = None
        if has_plan_key:
            raw_plan = payload.get("plan")
            if (
                not isinstance(raw_plan, dict)
                or not isinstance(raw_plan.get("preview_token"), str)
                or not raw_plan["preview_token"].strip()
            ):
                raise BadRequest("A valid ES-DE import plan is required.", code="ESDE_INVALID_PLAN")
            submitted = raw_plan
        options = _extract_import_options(payload, submitted, invalid_code="ESDE_INVALID_PLAN")
        req_token = _optional_non_empty_str(payload, "preview_token", invalid_code="ESDE_INVALID_PLAN")
        req_digest = _optional_non_empty_str(payload, "source_digest", invalid_code="ESDE_INVALID_PLAN")
        req_revision = _optional_non_empty_str(payload, "state_revision", invalid_code="ESDE_INVALID_PLAN")
        if submitted is None and has_review_keys and (req_token is None or req_digest is None):
            raise BadRequest(
                "Compact ES-DE apply requires both preview_token and source_digest.",
                code="ESDE_INVALID_PLAN",
            )
        try:
            parsed = parse_gamelist(xml_path)
        except ESDEImportError as error:
            raise BadRequest(str(error), code="ESDE_INVALID_SOURCE") from error
        parsed_digest = str(parsed.get("source_digest") or "")
        try:
            if submitted is not None:
                if submitted.get("source_digest") is not None and str(submitted.get("source_digest")) != parsed_digest:
                    raise StaleESDEPlan("ES-DE gamelist changed since the preview; review it again.")
                if req_digest is not None and req_digest != parsed_digest:
                    raise StaleESDEPlan("ES-DE gamelist changed since the preview; review it again.")

                def mutate(current):
                    if req_revision is not None:
                        canonical = build_import_plan(parsed, current, options=options)
                        if str(canonical.get("state_revision") or "") != req_revision:
                            raise StaleESDEPlan(
                                "OpenBox library or exclusions changed since the ES-DE preview; review it again."
                            )
                    result = apply_import_plan(
                        submitted,
                        current,
                        preview_token=req_token or submitted.get("preview_token"),
                        source_digest=req_digest or parsed_digest,
                        source=parsed,
                        options=options,
                    )
                    current["games"] = result["games"]
                    counts = result.get("counts", result.get("import_counts", {}))
                    current["import_counts"] = counts
                    return counts
            elif has_review_keys:
                if req_digest != parsed_digest:
                    raise StaleESDEPlan("ES-DE gamelist changed since the preview; review it again.")

                def mutate(current):
                    result = apply_compact_import_plan(
                        parsed,
                        current,
                        preview_token=req_token,
                        source_digest=req_digest,
                        state_revision=req_revision,
                        options=options,
                    )
                    current["games"] = result["games"]
                    counts = result.get("counts", result.get("import_counts", {}))
                    current["import_counts"] = counts
                    return counts
            else:
                def mutate(current):
                    plan = build_import_plan(parsed, current, options=options)
                    result = apply_import_plan(
                        plan,
                        current,
                        preview_token=plan["preview_token"],
                        source_digest=parsed_digest,
                        options=options,
                    )
                    current["games"] = result["games"]
                    counts = result.get("counts", result.get("import_counts", {}))
                    current["import_counts"] = counts
                    return counts
            result = transact_state(mutate)[1]
        except StaleESDEPlan as error:
            raise Conflict(str(error), code="ESDE_STALE_PLAN") from error
        except (ESDEImportError, ValueError) as error:
            raise BadRequest(str(error), code="ESDE_INVALID_PLAN") from error
        clear_file_probe_cache()
        broadcast_event("library.imported", {"source": "esde", "added": result.get("added", 0)})
        self.send_json(200, result)

    def import_folder(self, payload):
        folder = _required_folder_path(payload)
        raw_relink = payload.get("relink_mode")
        relink_mode = normalize_relink_mode(raw_relink) if isinstance(raw_relink, str) else None
        raw_inspect = payload.get("inspect_archives")
        inspect_archives = raw_inspect if isinstance(raw_inspect, bool) else None
        start_snap = set_import_progress({
            "type": "import.scan",
            "active": True,
            "job_id": "",
            "mode": "folder",
            "state": "running",
            "phase": "scanning",
            "source_path": folder,
            "current_path": folder,
            "current_title": folder.replace("\\", "/").rsplit("/", 1)[-1],
            "current": 0,
            "total": 0,
            "added": 0,
            "relinked": 0,
            "skipped": 0,
            "ambiguous": 0,
            "errors": 0,
            "sources": [folder],
            "relinked_items": [],
            "pending_relinks": [],
            "ambiguous_relinks": [],
        })
        _emit_import_progress(start_snap)

        def progress_cb(ev):
            if isinstance(ev, dict):
                _emit_import_progress(update_import_progress(ev))

        try:
            res = import_folder_path_detailed(
                folder,
                chosen_emulators=payload.get("chosen_emulators"),
                relink_mode=relink_mode,
                inspect_archives=inspect_archives,
                progress_cb=progress_cb,
            )
        except Exception:
            _emit_import_progress(update_import_progress({
                "active": False,
                "state": "failed",
                "phase": "done",
                "errors": 1,
            }))
            raise
        done_snap = update_import_progress({
            "active": False,
            "state": "succeeded",
            "phase": "done",
            "current": res["found"],
            "total": res["found"],
            "added": res["added"],
            "relinked": res["relinked"],
            "skipped": res["skipped"],
            "ambiguous": len(res["ambiguous_relinks"]),
            "relinked_items": res["relinked_items"],
            "pending_relinks": res["pending_relinks"],
            "ambiguous_relinks": res["ambiguous_relinks"],
        })
        _emit_import_progress(done_snap)
        _send_import_result(
            self,
            res["added"],
            res["found"],
            recommendations=res["recommendations"],
            relinked=res["relinked"],
            relinked_items=res["relinked_items"],
            pending_relinks=res["pending_relinks"],
            ambiguous_relinks=res["ambiguous_relinks"],
            skipped=res["skipped"],
        )

    def import_wizard(self, payload):
        folder = _required_folder_path(payload)
        chosen = payload.get("chosen_emulators", {})
        if not isinstance(chosen, dict):
            raise BadRequest("chosen_emulators must be an object.")
        added, found, recommendations = import_folder_path(folder, chosen_emulators=chosen)
        installs = []
        profiles = {}
        managed = set()
        canonical_ids = {"org.mamedev.MAME": "mame", "org.libretro.RetroArch": "retroarch"}
        for app_id in chosen.values():
            if not app_id:
                continue
            try:
                installed_profiles = install_emulator(str(app_id)) or {}
                profiles.update(installed_profiles)
                canonical = canonical_ids.get(str(app_id))
                if canonical:
                    managed.add(canonical)
                installs.append(str(app_id))
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
                LOGGER.warning("install_emulator %s: %s", app_id, e)
        if profiles or managed:
            def mutate(state):
                for platform, command in profiles.items():
                    state["profiles"].setdefault(platform, command)
                for emulator_id in managed:
                    state.setdefault("emulator_settings", {}).setdefault(emulator_id, {})["managed"] = True
            transact_state(mutate)
        _send_import_result(self, added, found, recommendations=recommendations, installed=installs)

    def import_xbox360(self, payload):
        folder = _required_folder_path(payload)
        imported = import_xbox360_folder(folder, str(payload.get("command", "")))
        added, found = merge_imported_games(imported, lambda game: ("path", game.get("path", "")))
        _send_import_result(self, added, found)

    def import_loose_arcade_route(self, payload):
        folder = _required_folder_path(payload)
        imported = import_loose_arcade(folder, str(payload.get("command", "")))
        added, found = merge_imported_games(imported, lambda game: ("path", game.get("path", "")))
        _send_import_result(self, added, found)
    def scan_watch_folders(self, payload=None):
        folders = load_state().get("settings", {}).get("watch_folders", [])
        raw_relink = payload.get("relink_mode") if isinstance(payload, dict) else None
        relink_mode = normalize_relink_mode(raw_relink) if isinstance(raw_relink, str) else None
        added = found = relinked = skipped = 0
        errors = []
        relinked_items = []
        pending_relinks = []
        ambiguous_relinks = []
        _emit_import_progress(set_import_progress(_initial_import_snapshot("", "watch", list(folders))))
        for idx, folder in enumerate(folders):
            base_a, base_r, base_s, base_amb, base_e = added, relinked, skipped, len(ambiguous_relinks), len(errors)

            def progress_cb(ev, _ba=base_a, _br=base_r, _bs=base_s, _bamb=base_amb, _be=base_e):
                if isinstance(ev, dict):
                    patch = {"active": True, "state": "running"}
                    for k in ("phase", "source_path", "current_path", "current_title", "current", "total"):
                        if k in ev:
                            patch[k] = ev[k]
                    patch["added"] = _ba + int(ev.get("added") or 0)
                    patch["relinked"] = _br + int(ev.get("relinked") or 0)
                    patch["skipped"] = _bs + int(ev.get("skipped") or 0)
                    patch["ambiguous"] = _bamb + int(ev.get("ambiguous") or 0)
                    patch["errors"] = _be
                    _emit_import_progress(update_import_progress(patch))

            try:
                res = import_folder_path_detailed(
                    folder,
                    recommend=False,
                    relink_mode=relink_mode,
                    progress_cb=progress_cb,
                )
                added += res["added"]
                found += res["found"]
                relinked += res["relinked"]
                skipped += res["skipped"]
                relinked_items.extend(res["relinked_items"])
                pending_relinks.extend(res["pending_relinks"])
                ambiguous_relinks.extend(res["ambiguous_relinks"])
            except (OSError, ValueError) as error:
                errors.append(str(error))
            update_import_progress({"current": idx + 1, "total": len(folders)})
        if added or relinked:
            clear_file_probe_cache()
        done_snap = update_import_progress({
            "active": False,
            "state": "succeeded",
            "phase": "done",
            "added": added,
            "relinked": relinked,
            "skipped": skipped,
            "ambiguous": len(ambiguous_relinks),
            "errors": len(errors),
            "relinked_items": relinked_items,
            "pending_relinks": pending_relinks,
            "ambiguous_relinks": ambiguous_relinks,
        })
        _emit_import_progress(done_snap)
        self.send_json(200, {
            "added": added,
            "found": found,
            "errors": errors,
            "relinked": relinked,
            "relinked_items": relinked_items,
            "pending_relinks": pending_relinks,
            "ambiguous_relinks": ambiguous_relinks,
            "skipped": skipped,
        })

    def import_steam_games(self):
        errors = []
        imported = import_steam(errors=errors)
        added, found = merge_imported_games(imported, lambda game: ("steam", str(game.get("steam_app_id", ""))))
        _send_import_result(self, added, found, errors=errors)

    def import_heroic_games(self):
        imported = import_heroic()
        added, found = merge_imported_games(
            imported,
            lambda game: ("heroic", str(game.get("source", "")), str(game.get("heroic_app_id", ""))),
        )
        _send_import_result(self, added, found)

    def import_epic_games(self):
        imported = import_epic()
        added, found = merge_imported_games(
            imported,
            lambda game: ("epic", str(game.get("heroic_app_id", ""))),
        )
        _send_import_result(self, added, found)

    def _import_windows_store(self, discover, source, id_field):
        _require_native_storefronts(source)
        errors = []
        imported = discover(errors=errors)
        added, found = merge_imported_games(
            imported,
            lambda game: (source, str(game.get(id_field, ""))),
        )
        _send_import_result(self, added, found, errors=errors)

    def import_gog_games(self):
        self._import_windows_store(import_gog_windows, "gog", "gog_id")

    def import_ea_games(self):
        self._import_windows_store(import_ea_windows, "ea", "ea_id")

    def import_ubisoft_games(self):
        self._import_windows_store(import_ubisoft_windows, "ubisoft", "ubisoft_id")

    def import_lutris_games(self):
        imported = import_lutris()
        added, found = merge_imported_games(imported, lambda game: ("lutris", str(game.get("lutris_id", ""))))
        _send_import_result(self, added, found)
    def import_arcade_games(self, payload):
        folder = _required_folder_path(payload)
        skip_inputs = payload.get("skip_inputs") or []
        if not isinstance(skip_inputs, list) or len(skip_inputs) > 20:
            raise BadRequest("skip_inputs must be a list of input types.")
        imported = import_arcade(
            folder,
            str(payload.get("dat", "")),
            str(payload.get("command", "")),
            str(payload.get("source", "MAME")),
            players=str(payload.get("players", "any")),
            skip_chd=bool(payload.get("skip_chd")),
            skip_inputs=skip_inputs,
        )
        make_playlists = bool(payload.get("make_playlists"))
        def mutate(state):
            # Every other importer applies the exclusion list inside
            # merge_imported_games; this path wrote the rows itself and ignored it.
            imported_games = filter_imported(imported, state)
            existing = {
                (game.get("source"), str(game.get("rom_name")))
                for game in state["games"] if game.get("rom_name")
            }
            new_games = [game for game in imported_games if (game.get("source"), game.get("rom_name")) not in existing]
            timestamp = datetime.now().isoformat(timespec="seconds")
            for game in new_games:
                game["added_at"] = timestamp
            state["games"].extend(new_games)
            if make_playlists:
                playlists = state.setdefault("playlists", [])
                names = {str(item.get("name")) for item in playlists if isinstance(item, dict)}
                for name, rules in (
                    ("Vertical", {"vertical": True}),
                    ("Requires CHD", {"requires_chd": True}),
                ):
                    if name not in names:
                        playlists.append({"name": name, "type": "filter", "rules": rules})
            return len(new_games)
        _, added = transact_state(mutate)
        clear_file_probe_cache()
        counts = {kind: sum(game["set_type"] == kind for game in imported) for kind in ("parent", "merged", "split", "non-merged")}
        self.send_json(200, {"added": added, "found": len(imported), "sets": counts, "playlists": ["Vertical", "Requires CHD"] if make_playlists else []})

    def add_import_exclusion(self, payload):
        source = str(payload.get("source", "")).strip()
        external_id = str(payload.get("external_id", "")).strip()
        if not source or not external_id:
            raise BadRequest("source and external_id are required.")
        heroic_source = str(payload.get("heroic_source", "")).strip()
        def mutate(state):
            return add_exclusion(state, source, external_id, heroic_source=heroic_source)
        _, entry = transact_state(mutate)
        self.send_json(200, {"exclusion": entry})

    def remove_import_exclusion(self, payload):
        source = str(payload.get("source", "")).strip()
        external_id = str(payload.get("external_id", "")).strip()
        if not source or not external_id:
            raise BadRequest("source and external_id are required.")
        def mutate(state):
            return remove_exclusion(state, source, external_id)
        _, count = transact_state(mutate)
        self.send_json(200, {"removed": count > 0, "count": count})

    def _merge_imported_games(self, imported, identity_fn):
        return merge_imported_games(imported, identity_fn)

    def import_scummvm_games(self):
        added, found = self._merge_imported_games(
            import_scummvm(),
            lambda game: ("scummvm", str(game.get("scummvm_id", ""))),
        )
        _send_import_result(self, added, found)

    def import_rpcs3_games(self):
        added, found = self._merge_imported_games(
            import_rpcs3_hdd(),
            lambda game: ("rpcs3", str(game.get("path", ""))),
        )
        _send_import_result(self, added, found)

    def import_vita3k_games(self):
        added, found = self._merge_imported_games(
            import_vita3k(),
            lambda game: ("vita3k", str(game.get("path", ""))),
        )
        _send_import_result(self, added, found)

    def import_legacy_games(self, payload, importer, label):
        folder = _required_folder_path(payload)
        errors = []
        imported = importer(folder, errors)
        added, found = self._merge_imported_games(
            imported,
            lambda game: (label.casefold(), str(game.get("path", ""))),
        )
        if added:
            clear_file_probe_cache()
        self.send_json(200, {"added": added, "found": found, "errors": errors[:100]})
        return

    def import_storefront_catalog(self, payload):
        source = str(payload.get("source", "")).strip()
        if not source:
            raise BadRequest("source is required.")
        source_key = source.casefold()
        if source_key not in SUPPORTED_STOREFRONT_IMPORT_SOURCES:
            raise BadRequest("Storefront source must be steam, heroic, lutris, or gameyfin.")
        settings = load_state().get("settings", {})
        catalog = storefront_catalog(source, settings=settings)
        imported = catalog_entries_to_games(
            catalog,
            uninstalled_only=bool(payload.get("uninstalled_only")),
            installed_only=bool(payload.get("installed_only")),
        )
        if source_key == "steam":
            def identity(game):
                return ("steam", str(game.get("steam_app_id", "")))
        elif source_key == "heroic":
            def identity(game):
                return ("heroic", str(game.get("source", "")), str(game.get("heroic_app_id", "")))
        elif source_key == "lutris":
            def identity(game):
                return ("lutris", str(game.get("lutris_id", "")))
        else:
            def identity(game):
                return ("gameyfin", str(game.get("gameyfin_id", "")))
        if payload.get("only_new"):
            existing = {
                identity(game)
                for game in load_state().get("games", [])
                if isinstance(game, dict)
            }
            imported = [game for game in imported if identity(game) not in existing]
        added, found = merge_imported_games(imported, identity)
        _send_import_result(self, added, found, imported=len(imported))
