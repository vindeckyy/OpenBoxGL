"""MetadataHandlers capability handlers. Metadata search, status, apply, sync, Steam, IGDB, and batch auto-match."""

import copy
import re
import sqlite3
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import parse_qs

from api_errors import BadRequest, Conflict, PreviewExpired, PreviewNotFound
from metadata import (
    DEFAULT_MATCH_ITEMS_LIMIT,
    MAX_MATCH_ITEMS_LIMIT,
    IMAGE_URL,
    MEDIA_TYPE_MAP,
    apply_game_metadata,
    apply_match_decisions,
    apply_match_preview,
    batch_match,
    create_match_preview_record,
    list_match_preview_items,
    load_match_preview,
    match_preview_document,
    persist_never_rejections,
    run_match_preview_job,
    save_match_preview,
    search_games,
    sync_database,
)
from openbox import load_state
from pkg.parity.parity_backup import create_backup
from pkg.parity.parity_igdb import apply_to_game as apply_igdb_metadata, credentials as igdb_credentials, fetch_game as fetch_igdb_game, search_games as search_igdb_games
from pkg.parity.parity_screenscraper import (
    HASH_TIER_DUAL,
    apply_to_game as apply_screenscraper_metadata,
    confident_hash_match,
    is_configured as screenscraper_configured,
    system_id_for_platform,
)
from pkg.parity.parity_steamgrid import (
    choose_media as choose_steamgrid_media,
    clean_media_url as clean_steamgrid_url,
    game_info as steamgrid_game_info,
    is_configured as steamgrid_configured,
    search_games as search_steamgrid_games,
)
from pkg.parity.parity_metadata_providers import APPLY_FIELDS, apply_candidate, search_all
from pkg.parity.parity_premium import download_bytes
from pkg.state.imports import start_media_queue_worker
from pkg.state.machines import MACHINES, job_result_state
from pkg.state.operations import get_operation_service
from routes.registry import route
from webapp_state import DATA, JOB_MANAGER, MATCH_JOB, METADATA_DATABASE, METADATA_JOB, MEDIA_TYPES_ALL, PROCESS_LOCK, RUNNING, bump_media_epoch, game_from_payload, game_from_query, load_state_view, transact_state, update_steam_metadata


def _parse_limit(raw, *, default: int, maximum: int) -> int:
    if raw in (None, ""):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError) as error:
        raise BadRequest("limit must be an integer.") from error
    return max(1, min(value, maximum))


def _match_preview_state_for_job(job_id: str | None) -> str:
    if not job_id:
        return "ready"
    operation = get_operation_service().get(job_id)
    if not operation:
        return "ready"
    return job_result_state(str(operation.get("state") or ""), MACHINES["match_preview"].states)


class MetadataHandlers:
    @route("GET", "/api/metadata/status")
    def _api_get_api_metadata_status(self, parsed):
        with PROCESS_LOCK:
            job = dict(METADATA_JOB)
            match_job = dict(MATCH_JOB)
        state_view = load_state_view()
        games = state_view["games"]
        matched = sum(bool(game.get("launchbox_db_id")) for game in games)
        fields = sorted(MEDIA_TYPES_ALL)
        # Coverage counts a game as covered when one of its stored paths is an
        # *approved* media path that still exists. Two bugs hid behind the old
        # `Path(str(game.get(field) or "")).is_file()` probe: `screenshots` is a
        # list on every game, so `str(list)` never named a file and
        # `with_screenshots` was permanently 0, and raw paths outside the media
        # roots were counted as present. The shared batch probe sanitizes every
        # path once and reads through the file-probe cache, so polling this
        # endpoint no longer stats the whole library.
        from pkg.state.media_probe import media_probe_paths_batch

        values = []
        for field in fields:
            for game in games:
                value = game.get(field)
                if isinstance(value, (list, tuple)):
                    values.extend(str(item or "") for item in value)
                else:
                    values.append(str(value or ""))
        probed = media_probe_paths_batch(values)

        def _covered(game, field):
            value = game.get(field)
            values = value if isinstance(value, (list, tuple)) else [value]
            return any(probed.get(str(item or ""), False) for item in values if item)

        coverage = {
            "games": len(games),
            "matched_games": matched,
            "matched_ratio": round(matched / len(games), 4) if games else 0.0,
        }
        for field in fields:
            coverage[f"with_{field}"] = sum(1 for game in games if _covered(game, field))
        self.send_json(200, {"ready":METADATA_DATABASE.is_file(), "job":job, "match_job":match_job, "coverage":coverage})
        return

    @route("GET", "/api/metadata/search")
    def _api_get_api_metadata_search(self, parsed):
        if not METADATA_DATABASE.is_file():
            raise Conflict("Download the LaunchBox metadata database first.")
        try:
            query = parse_qs(parsed.query)
            game = game_from_query(load_state_view(), query)
            title = query.get("q", [game.get("name", "")])[0]
            results = search_games(METADATA_DATABASE, title, game.get("platform", ""))
            try:
                candidates = search_all(load_state_view(), {**game, "name": title}, limit=20)
            except Exception:  # noqa: BLE001 - optional providers never block local search
                candidates = []
            self.send_json(200, {"results":results, "candidates":candidates})
        except (KeyError, IndexError, ValueError, sqlite3.Error) as error:
            raise BadRequest(str(error)) from None
        return

    @route("GET", "/api/metadata/igdb/search")
    def _api_get_api_metadata_igdb_search(self, parsed):
        query = parse_qs(parsed.query).get("q", [""])[0]
        platform = parse_qs(parsed.query).get("platform", [""])[0]
        try:
            results = search_igdb_games(query, platform=platform)
        except (OSError, ValueError) as error:
            raise BadRequest(str(error)) from None
        self.send_json(200, {"results": results})
        return

    @route("POST", "/api/metadata/steam")
    def _api_post_api_metadata_steam(self, payload):
        self.steam_metadata(payload)

    @route("POST", "/api/metadata/sync")
    def _api_post_api_metadata_sync(self, payload):
        self.sync_metadata(payload)

    @route("POST", "/api/metadata/apply")
    def _api_post_api_metadata_apply(self, payload):
        self.apply_metadata(payload)

    @route("POST", "/api/metadata/match")
    def _api_post_api_metadata_match(self, payload):
        self.match_metadata(payload)

    @route("POST", "/api/metadata/igdb/apply")
    def _api_post_api_metadata_igdb_apply(self, payload):
        self.apply_igdb_metadata(payload)

    @route("POST", "/api/v2/metadata/candidates/apply")
    def _api_post_api_v2_metadata_candidates_apply(self, payload):
        if not isinstance(payload, dict):
            raise BadRequest("body must be an object")
        candidate = payload.get("candidate")
        if not isinstance(candidate, dict):
            raise BadRequest("candidate must be an object")
        overwrite = bool(payload.get("overwrite"))
        game_id = payload.get("game_id")
        state = load_state()
        target = copy.deepcopy(game_from_payload(state, {"game_id": game_id}))
        plugin_id = str(candidate.get("plugin_id") or "").strip()
        if plugin_id:
            from pkg.parity.parity_plugin_providers import plugin_metadata_apply

            updated = plugin_metadata_apply(plugin_id, target, candidate.get("id"), overwrite=overwrite)
            # The plugin apply queues media instead of writing paths; without
            # waking the worker the queue sat idle until an unrelated action
            # started it (PP-182).
            start_media_queue_worker()
        else:
            updated = apply_candidate(target, candidate, overwrite=overwrite)
        def mutate(state):
            game = game_from_payload(state, {"game_id": target.get("game_id")})
            for key in APPLY_FIELDS:
                if key in updated and updated.get(key) not in (None, "", []):
                    if overwrite or game.get(key) in (None, "", []):
                        game[key] = updated[key]
            provider = str(updated.get("metadata_provider") or "").strip()
            if provider and (overwrite or not game.get("metadata_provider")):
                game["metadata_provider"] = provider
        transact_state(mutate)
        self.send_json(200, {"ok": True, "game_id": target.get("game_id")})
        return

    @route("POST", "/api/v2/achievements/refresh")
    def _api_post_api_v2_achievements_refresh(self, payload):
        if not isinstance(payload, dict):
            raise BadRequest("body must be an object")
        game_id = str(payload.get("game_id") or "").strip()
        source = str(payload.get("source") or "").strip()
        if not game_id or not source:
            raise BadRequest("game_id and source are required.")
        if source == "retroachievements":
            raise BadRequest("Use the RetroAchievements route to match a ROM.")
        state = load_state()
        game = game_from_payload(state, {"game_id": game_id})
        if source == "steam":
            app_id = str(game.get("steam_app_id") or "").strip()
            if not app_id:
                raise BadRequest("This game has no Steam app id.")
            from pkg.parity.parity_steam_achievements import get_achievements, load_steam_credentials
            credentials = load_steam_credentials(DATA.parent)
            if not credentials.get("api_key") or not credentials.get("steam_id"):
                raise BadRequest("Configure the Steam API key and Steam ID first.")
            get_achievements(
                app_id,
                credentials["steam_id"],
                data_dir=DATA.parent,
                use_cache=False,
                api_key=credentials["api_key"],
            )
        elif source.startswith("plugin:"):
            parts = source.split(":", 2)
            if len(parts) != 3 or not parts[1] or not parts[2]:
                raise BadRequest("Plugin achievement sources must be plugin:<id>:<source>.")
            from pkg.parity.parity_plugin_stats import refresh_plugin_stats
            refresh_plugin_stats(parts[1], state)
        else:
            raise BadRequest("Unknown achievement source.")
        from pkg.state.cache import invalidate_state_cache
        invalidate_state_cache()
        self.send_json(200, {"ok": True, "game_id": game_id, "source": source})
        return

    @route("POST", "/api/v2/achievements/override")
    def _api_post_api_v2_achievements_override(self, payload):
        if not isinstance(payload, dict):
            raise BadRequest("body must be an object")
        game_id = str(payload.get("game_id") or "").strip()
        source = str(payload.get("source") or "").strip()
        if not game_id:
            raise BadRequest("game_id is required.")
        if source not in {"retroachievements", "steam", "gog"} and not source.startswith("plugin:"):
            raise BadRequest("Unknown achievement source.")
        clear = bool(payload.get("clear"))
        if clear:
            def clear_mutate(state):
                overrides = state.setdefault("achievement_overrides", {})
                per_game = overrides.get(game_id) if isinstance(overrides, dict) else None
                if isinstance(per_game, dict):
                    per_game.pop(source, None)
                    if not per_game:
                        overrides.pop(game_id, None)
                return {"cleared": True}

            transact_state(clear_mutate)
            self.send_json(200, {"ok": True, "cleared": True})
            return
        try:
            earned = int(payload.get("earned", 0))
            total = int(payload.get("total", 0))
        except (TypeError, ValueError):
            raise BadRequest("earned and total must be whole numbers.") from None
        if earned < 0 or total < 0 or earned > total or total > 10000:
            raise BadRequest("Achievement totals must satisfy 0 <= earned <= total <= 10000.")

        def mutate(state):
            game_from_payload(state, {"game_id": game_id})
            overrides = state.setdefault("achievement_overrides", {})
            if not isinstance(overrides, dict):
                overrides = state["achievement_overrides"] = {}
            per_game = overrides.setdefault(game_id, {})
            per_game[source] = {
                "earned": earned,
                "total": total,
                "mastered": bool(payload.get("mastered", total > 0 and earned >= total)),
                "manual": True,
            }
            return {"source": source, **per_game[source]}

        _, result = transact_state(mutate)
        self.send_json(200, result)
        return

    @route("POST", "/api/v2/metadata/matches/preview")
    def _api_post_api_v2_metadata_matches_preview(self, payload):
        if not METADATA_DATABASE.is_file():
            raise Conflict("Download the metadata database first.")
        payload = payload or {}
        scope_raw = payload.get("scope")
        scope = None
        if scope_raw is not None:
            if not isinstance(scope_raw, str) or scope_raw.strip() != "library":
                raise BadRequest("scope must be 'library'.")
            scope = "library"
        game_ids = payload.get("game_ids")
        import_batch_id = payload.get("import_batch_id")
        if game_ids is not None and not isinstance(game_ids, list):
            raise BadRequest("game_ids must be an array or null.")
        batch_clean = str(import_batch_id or "").strip()
        if scope is not None:
            if game_ids is not None or batch_clean:
                raise BadRequest("scope='library' is mutually exclusive with game_ids and import_batch_id.")
            state_view = load_state_view()
            seen = set()
            resolved_library_ids = []
            for game in state_view.get("games") or []:
                if isinstance(game, dict):
                    gid = str(game.get("game_id") or "").strip()
                    if gid and gid not in seen:
                        seen.add(gid)
                        resolved_library_ids.append(gid)
            target_count = len(resolved_library_ids)
            preview = create_match_preview_record(
                scope="library",
                target_count=target_count,
            )
        else:
            if game_ids and batch_clean:
                raise BadRequest("Provide either game_ids, import_batch_id, or scope='library'.")
            has_games = bool(game_ids)
            has_batch = bool(batch_clean)
            if has_games == has_batch:
                raise BadRequest("Provide either game_ids, import_batch_id, or scope='library'.")
            resolved_library_ids = None
            target_count = len(game_ids) if has_games else 0
            preview = create_match_preview_record(
                game_ids=game_ids if has_games else None,
                import_batch_id=batch_clean or None,
                target_count=target_count,
            )

        preview_id = preview["preview_id"]
        submit_tid = threading.get_ident()
        job_id_ready = threading.Event()

        def worker(cancel_event):
            if threading.get_ident() != submit_tid:
                job_id_ready.wait()
            checkpoint = None
            current_preview = load_match_preview(preview_id, allow_expired=True)
            operation = get_operation_service().get(current_preview.get("job_id") or "")
            if operation:
                checkpoint = operation.get("checkpoint")
            return run_match_preview_job(
                preview_id,
                database_path=METADATA_DATABASE,
                transact_state=transact_state,
                cancel_event=cancel_event,
                checkpoint=checkpoint,
                resolved_game_ids=resolved_library_ids,
            )

        try:
            job = JOB_MANAGER.submit(
                f"metadata-match-preview:{preview_id}",
                worker,
                replace=True,
                operation_type="metadata.match_preview",
                input_data={"preview_id": preview_id, "scope": scope, "target_count": target_count},
            )
            preview = load_match_preview(preview_id, allow_expired=True)
            preview["job_id"] = job["job_id"]
            save_match_preview(preview)
        finally:
            job_id_ready.set()
        state = _match_preview_state_for_job(job["job_id"])
        self.send_json(
            202,
            {
                "preview_id": preview["preview_id"],
                "revision": preview["revision"],
                "job_id": job["job_id"],
                "state": state,
                "scope": scope,
                "target_count": target_count,
            },
        )

    @route("GET", "/api/v2/metadata/matches/preview")
    def _api_get_api_v2_metadata_matches_preview(self, parsed):
        query = parse_qs(parsed.query)
        preview_id = str(query.get("preview_id", [""])[0]).strip()
        if not preview_id:
            raise BadRequest("preview_id is required.")
        try:
            preview = load_match_preview(preview_id)
        except PreviewNotFound:
            raise
        except PreviewExpired:
            raise
        doc = match_preview_document(preview)
        doc["state"] = _match_preview_state_for_job(preview.get("job_id"))
        if preview.get("state") in {"ready", "cancelled"}:
            doc["state"] = preview["state"]
        self.send_json(200, doc)

    @route("GET", "/api/v2/metadata/matches/items")
    def _api_get_api_v2_metadata_matches_items(self, parsed):
        query = parse_qs(parsed.query)
        preview_id = str(query.get("preview_id", [""])[0]).strip()
        if not preview_id:
            raise BadRequest("preview_id is required.")
        cursor = query.get("cursor", [None])[0]
        limit = _parse_limit(query.get("limit", [None])[0], default=DEFAULT_MATCH_ITEMS_LIMIT, maximum=MAX_MATCH_ITEMS_LIMIT)
        match_class = query.get("class", [None])[0]
        if match_class and match_class not in {"exact_review", "likely", "possible", "unmatched"}:
            raise BadRequest("Invalid class filter.")
        undecided_raw = str(query.get("undecided", [""])[0]).strip().casefold()
        undecided_only = undecided_raw in {"1", "true", "yes"}
        payload = list_match_preview_items(
            preview_id,
            cursor=cursor,
            limit=limit,
            match_class=match_class,
            undecided_only=undecided_only,
        )
        self.send_json(200, payload)

    @route("GET", "/api/v2/metadata/media-candidates")
    def _api_get_api_v2_metadata_media_candidates(self, parsed):
        """Image candidates for one LaunchBox database id (thumbnail chooser)."""
        query = parse_qs(parsed.query)
        try:
            database_id = int(str(query.get("database_id", [""])[0]).strip() or 0)
        except (TypeError, ValueError):
            database_id = 0
        if database_id <= 0:
            raise BadRequest("database_id is required.")
        if not METADATA_DATABASE.is_file():
            raise Conflict("Download the metadata database first.")
        kind_for_type = {}
        for kind, lbdb_types in MEDIA_TYPE_MAP.items():
            for lbdb_type in lbdb_types:
                kind_for_type.setdefault(lbdb_type, kind)
        candidates = _lbdb_media_candidates(database_id, kind_for_type)
        self.send_json(200, {"database_id": database_id, "candidates": candidates})

    @route("POST", "/api/v2/metadata/matches/decisions")
    def _api_post_api_v2_metadata_matches_decisions(self, payload):
        payload = payload or {}
        preview_id = str(payload.get("preview_id") or "").strip()
        if not preview_id:
            raise BadRequest("preview_id is required.")
        raw_revision = payload.get("revision")
        revision = None
        if raw_revision is not None:
            if isinstance(raw_revision, bool) or not isinstance(raw_revision, int):
                raise BadRequest("revision must be an integer.")
            revision = raw_revision
        items = payload.get("items")
        if not isinstance(items, list) or not items:
            raise BadRequest("items must be a non-empty array.")
        result, never_rejections = apply_match_decisions(preview_id, items, revision=revision)
        persist_never_rejections(transact_state, never_rejections)
        self.send_json(200, {"preview_id": preview_id, **result})

    @route("POST", "/api/v2/metadata/matches/apply")
    def _api_post_api_v2_metadata_matches_apply(self, payload):
        if not METADATA_DATABASE.is_file():
            raise Conflict("Download the metadata database first.")
        payload = payload or {}
        preview_id = str(payload.get("preview_id") or "").strip()
        if not preview_id:
            raise BadRequest("preview_id is required.")
        revision = payload.get("revision")
        if revision is None:
            raise BadRequest("revision is required.")
        game_ids = payload.get("game_ids")
        if game_ids is not None and not isinstance(game_ids, list):
            raise BadRequest("game_ids must be an array or null.")
        field_allow_list = payload.get("field_allow_list")
        media_allow_list = payload.get("media_allow_list")
        replace_existing = bool(payload.get("replace_existing"))
        if replace_existing and not field_allow_list and not media_allow_list:
            raise BadRequest("replace_existing requires a non-empty allow-list.")
        try:
            load_match_preview(preview_id)
        except PreviewNotFound:
            raise
        except PreviewExpired:
            raise

        def worker(cancel_event):
            return apply_match_preview(
                preview_id,
                revision=int(revision),
                game_ids=game_ids,
                field_allow_list=field_allow_list,
                media_allow_list=media_allow_list,
                replace_existing=replace_existing,
                database_path=METADATA_DATABASE,
                data_dir=DATA,
                transact_state=transact_state,
                create_backup=create_backup,
                data_parent=DATA.parent,
                running_map=RUNNING,
                cancel_event=cancel_event,
            )

        job = JOB_MANAGER.submit(
            f"metadata-match-apply:{preview_id}",
            worker,
            replace=True,
            operation_type="metadata.apply",
            input_data={"preview_id": preview_id, "revision": int(revision)},
        )
        self.send_json(
            202,
            {
                "job_id": job["job_id"],
                "preview_id": preview_id,
                "revision": int(revision),
            },
        )

    def steam_metadata(self, payload):
        state = load_state()
        original = copy.deepcopy(game_from_payload(state, payload))
        target = copy.deepcopy(original)
        update_steam_metadata(target)
        changed = {k: v for k, v in target.items() if original.get(k) != v}

        def mutate(state):
            game = game_from_payload(state, {"game_id": target.get("game_id")})
            game.update(changed)

        transact_state(mutate)
        self.send_json(200, {"ok": True})

    def sync_metadata(self, payload=None):
        # ``reset_checksum`` is the opt-in recovery path for a recorded
        # trust-on-first-use digest that no longer matches a rebuilt database;
        # without it every later sync failed forever.
        reset_checksum = (payload or {}).get("reset_checksum") is True
        with PROCESS_LOCK:
            if METADATA_JOB.get("state") == "downloading":
                self.send_json(200, METADATA_JOB)
                return
            METADATA_JOB.clear()
            METADATA_JOB.update({"state":"downloading"})

        def progress(event):
            with PROCESS_LOCK:
                METADATA_JOB.update({
                    "phase": event.get("phase", ""),
                    "bytes": int(event.get("bytes") or 0),
                    "total": int(event.get("total") or 0),
                })

        def worker():
            try:
                sync_database(METADATA_DATABASE, progress=progress, reset_checksum=reset_checksum)
                job = {"state":"done", "phase":"done"}
            except (OSError, ValueError, zipfile.BadZipFile, sqlite3.Error) as error:
                job = {"state":"error", "error":str(error)}
            with PROCESS_LOCK:
                METADATA_JOB.clear()
                METADATA_JOB.update(job)

        submitted = JOB_MANAGER.submit("metadata", worker)
        resp = {"state": "downloading"}
        if isinstance(submitted, dict) and submitted.get("job_id"):
            resp["job_id"] = submitted["job_id"]
        self.send_json(202, resp)

    def match_metadata(self, payload):
        """Auto-match every unmatched game by exact title to the LBDB."""
        if not METADATA_DATABASE.is_file():
            raise Conflict("Download the metadata database first.")
        platform = str(payload.get("platform", "all"))
        with PROCESS_LOCK:
            if MATCH_JOB.get("state") == "running":
                self.send_json(200, MATCH_JOB)
                return
            MATCH_JOB.clear()
            MATCH_JOB.update({"state":"running", "matched":0, "scanned":0, "errors":[]})

        def _match():
            state = load_state()
            candidates = [
                game for game in state["games"]
                if not game.get("launchbox_db_id")
                and (platform == "all" or game.get("platform") == platform)
                and str(game.get("name") or "").strip()
            ]
            if not candidates:
                with PROCESS_LOCK:
                    MATCH_JOB.update({"state":"done", "scanned":0, "matched":0})
                return
            titles = [(str(game["name"]).strip(), str(game.get("platform") or "")) for game in candidates]
            matches = batch_match(METADATA_DATABASE, titles)
            matched_records = {}
            for game in candidates:
                stable_id = str(game.get("game_id"))
                key = (str(game["name"]).strip(), str(game.get("platform") or ""))
                record = matches.get(key)
                if record:
                    matched_records[stable_id] = (str(record["database_id"]), game.get("name", stable_id))

            matched = 0
            errors = []
            if matched_records:
                def mutate(state):
                    nonlocal matched
                    for stable_id, (db_id, name) in matched_records.items():
                        try:
                            game_from_payload(state, {"game_id": stable_id})["launchbox_db_id"] = db_id
                            matched += 1
                        except (IndexError, KeyError, ValueError) as error:
                            errors.append(f"{name}: {error}")
                try:
                    transact_state(mutate)
                except Exception as error:
                    errors.append(f"Batch state update error: {error}")
            with PROCESS_LOCK:
                MATCH_JOB.update({"state":"done", "scanned":len(candidates), "matched":matched, "errors":errors[-20:]})

        def worker():
            try:
                _match()
            except Exception as error:
                with PROCESS_LOCK:
                    MATCH_JOB.update({"state": "error", "error": str(error)})
                raise

        JOB_MANAGER.submit("metadata-match", worker)
        self.send_json(202, {"state":"running"})

    def apply_metadata(self, payload):
        if not METADATA_DATABASE.is_file():
            raise ValueError("Download the metadata database first.")
        media_types = payload.get("media", [])
        if not isinstance(media_types, list) or not set(media_types) <= MEDIA_TYPES_ALL:
            raise ValueError("Invalid media selection.")
        # Exact-candidate apply from the thumbnail chooser: these kinds skip
        # the top-pick and download the chosen URL instead. URLs are only
        # accepted when they match a candidate the database carries for the
        # chosen record (trust boundary — no arbitrary client URLs).
        database_id = int(payload["database_id"])
        exact_urls = _clean_exact_media_urls(
            payload.get("media_urls"), _lbdb_candidate_urls(database_id)
        ) if payload.get("media_urls") else {}
        media_types = [kind for kind in media_types if kind not in exact_urls]
        state = load_state()
        original_game = game_from_payload(state, payload)
        if "manual" in media_types and not str(original_game.get("path") or "").strip():
            raise ValueError("This game has no file path, so no manual can be imported.")
        stable_game_id = original_game.get("game_id")
        original = dict(original_game)
        updated = apply_game_metadata(
            dict(original), METADATA_DATABASE, database_id, media_types,
            DATA.parent / "media/launchbox", bool(payload.get("overwrite")),
            region_priority=load_state().get("settings", {}).get("region_priority"),
        )
        if exact_urls:
            media_root = DATA.parent / "media/launchbox" / str(database_id)
            for kind, url in exact_urls.items():
                if not bool(payload.get("overwrite")) and original.get(kind):
                    continue
                try:
                    path = download_bytes(url, media_root / f"{kind}{_auto_scrape_ext(url)}")
                except (OSError, ValueError):
                    continue
                updated[kind] = [path] if kind == "screenshots" else path
        notes = list(updated.pop("_media_notes") or []) if "_media_notes" in updated else []
        changes = {key:value for key,value in updated.items() if original.get(key) != value}
        def mutate(state):
            game_from_payload(state, {"game_id": stable_game_id}).update(changes)
        transact_state(mutate)
        bump_media_epoch()
        self.send_json(200, {"updated":sorted(changes), "notes":notes})

    def apply_igdb_metadata(self, payload):
        igdb_id = int(payload["igdb_id"])
        state = load_state()
        original = copy.deepcopy(game_from_payload(state, payload))
        stable_game_id = str(original.get("game_id") or "")
        metadata = fetch_igdb_game(igdb_id)
        def mutate(state):
            game = game_from_payload(state, {"game_id": stable_game_id})
            apply_igdb_metadata(game, metadata)
            return game.get("name", "")
        _, name = transact_state(mutate)
        self.send_json(200, {"applied": True, "game": name})


_EXACT_MEDIA_URL_RE = re.compile(r"^https?://\S+$", re.IGNORECASE)


# ── Automatic post-import scrape (Flagship 2, ADR 0056) ────────────────────
# queue_auto_scrape() submits exactly two jobs per import batch:
#   metadata-match:{batch}  (operation_type metadata.match_auto)
#   metadata-media:{batch}  (operation_type metadata.media_auto)
# Both surface in Activity/SSE through the standard operation machinery.
# Default is OFFLINE: an online provider runs only when its opt-in setting
# is true AND the provider is configured, with per-run budgets. A single
# game's failure never aborts a pass.

AUTO_SCRAPE_SS_BUDGET = 50
AUTO_SCRAPE_IGDB_BUDGET = 50
AUTO_SCRAPE_SGDB_BUDGET = 50
AUTO_SCRAPE_MATCH_WAIT_SECONDS = 600
AUTO_SCRAPE_MATCH_POLL_SECONDS = 5
AUTO_SCRAPE_SGDB_KINDS = ("cover", "background", "clear_logo", "icon", "banner")
AUTO_SCRAPE_DEFAULT_MEDIA = ("cover", "background", "screenshots")


def _auto_scrape_settings():
    settings = load_state().get("settings", {})
    return {
        "scrape_after_import": bool(settings.get("scrape_after_import", True)),
        "screenscraper": bool(settings.get("scrape_screenscraper_enabled", False)),
        "igdb": bool(settings.get("scrape_igdb_enabled", False)),
        "steamgrid": bool(settings.get("scrape_steamgrid_enabled", False)),
    }


def _igdb_configured():
    try:
        igdb_credentials()
    except ValueError:
        return False
    return True


def _normalize_scrape_title(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def _auto_scrape_unmatched(state, import_batch_id):
    """Batch games with no confident provider id yet."""
    return [
        game for game in state.get("games", [])
        if str(game.get("import_batch_id") or "") == import_batch_id
        and not game.get("launchbox_db_id")
        and not game.get("igdb_id")
        and not game.get("screenscraper_id")
    ]


def _auto_scrape_screenscraper_pass(import_batch_id, cancel_event, summary):
    if not _auto_scrape_settings()["screenscraper"] or not screenscraper_configured():
        summary["screenscraper"] = {"skipped": True}
        return
    games = [
        game for game in _auto_scrape_unmatched(load_state(), import_batch_id)
        if Path(str(game.get("path") or "")).is_file()
    ][:AUTO_SCRAPE_SS_BUDGET]
    matched, errors = 0, []
    for game in games:
        if cancel_event is not None and cancel_event.is_set():
            break
        name = str(game.get("name") or "")
        try:
            metadata, tier = confident_hash_match(
                str(game.get("path")),
                system_id=system_id_for_platform(game.get("platform")),
                cache_dir=DATA.parent / "cache",
            )
        except (OSError, ValueError) as error:
            errors.append(f"{name}: {error}")
            continue
        if tier != HASH_TIER_DUAL:
            continue
        stable_id = str(game.get("game_id") or "")
        def mutate(state, stable_id=stable_id, metadata=metadata):
            target = game_from_payload(state, {"game_id": stable_id})
            apply_screenscraper_metadata(target, metadata)
            target["screenscraper_id"] = metadata.get("id")
            target["matched_by"] = "hash"
            target["match_confidence"] = HASH_TIER_DUAL
        try:
            transact_state(mutate)
            matched += 1
        except Exception as error:
            errors.append(f"{name}: {error}")
    summary["screenscraper"] = {"matched": matched, "errors": errors[-10:]}


def _auto_scrape_igdb_pass(import_batch_id, cancel_event, summary):
    if not _auto_scrape_settings()["igdb"] or not _igdb_configured():
        summary["igdb"] = {"skipped": True}
        return
    games = _auto_scrape_unmatched(load_state(), import_batch_id)[:AUTO_SCRAPE_IGDB_BUDGET]
    matched, errors = 0, []
    for game in games:
        if cancel_event is not None and cancel_event.is_set():
            break
        name = str(game.get("name") or "").strip()
        if not name:
            continue
        try:
            candidates = search_igdb_games(name, platform=str(game.get("platform") or ""), limit=5)
        except (OSError, ValueError) as error:
            errors.append(f"{name}: {error}")
            continue
        wanted = _normalize_scrape_title(name)
        top = next((item for item in candidates if _normalize_scrape_title(item.get("name")) == wanted), None)
        if top is None:
            continue
        game_year = str(game.get("year") or "").strip()
        top_year = str(top.get("year") or "").strip()
        if game_year and top_year and game_year != top_year:
            continue
        try:
            metadata = fetch_igdb_game(top["id"])
        except (OSError, ValueError) as error:
            errors.append(f"{name}: {error}")
            continue
        stable_id = str(game.get("game_id") or "")
        def mutate(state, stable_id=stable_id, metadata=metadata):
            target = game_from_payload(state, {"game_id": stable_id})
            apply_igdb_metadata(target, metadata)
            target["matched_by"] = "igdb"
            target["match_confidence"] = "exact_title"
        try:
            transact_state(mutate)
            matched += 1
        except Exception as error:
            errors.append(f"{name}: {error}")
    summary["igdb"] = {"matched": matched, "errors": errors[-10:]}


def _auto_scrape_match_worker(cancel_event, import_batch_id, preview_id):
    summary = {"batch": import_batch_id, "preview_id": preview_id}
    if not METADATA_DATABASE.is_file() or not preview_id:
        summary["lbdb"] = {"skipped": "metadata database not downloaded"}
    else:
        run_match_preview_job(
            preview_id,
            database_path=METADATA_DATABASE,
            transact_state=transact_state,
            cancel_event=cancel_event,
        )
        preview = load_match_preview(preview_id, allow_expired=True)
        summary["lbdb"] = {
            "counts": dict(preview.get("counts") or {}),
            "auto_applied": list(preview.get("auto_applied") or []),
        }
    _auto_scrape_screenscraper_pass(import_batch_id, cancel_event, summary)
    _auto_scrape_igdb_pass(import_batch_id, cancel_event, summary)
    return summary


def _wait_for_match_job(import_batch_id, cancel_event):
    deadline = time.monotonic() + AUTO_SCRAPE_MATCH_WAIT_SECONDS
    name = f"metadata-match:{import_batch_id}"
    while time.monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            return "cancelled"
        state = str((JOB_MANAGER.snapshot(name) or {}).get("state") or "")
        if state and state not in {"queued", "running", "cancelling"}:
            return state
        time.sleep(AUTO_SCRAPE_MATCH_POLL_SECONDS)
    return "timeout"


def _auto_scrape_ext(url):
    candidate = Path(str(url).split("?")[0]).suffix.casefold()
    return candidate if candidate else ".jpg"


def _auto_scrape_steamgrid_fill(import_batch_id, media_types, cancel_event):
    """Fill still-missing artwork kinds from SteamGridDB for matched games."""
    if not _auto_scrape_settings()["steamgrid"] or not steamgrid_configured():
        return {"skipped": True}
    kinds = [kind for kind in AUTO_SCRAPE_SGDB_KINDS if kind in media_types]
    if not kinds:
        return {"skipped": "no steamgrid kinds requested"}
    state = load_state()
    targets = [
        game for game in state.get("games", [])
        if str(game.get("import_batch_id") or "") == import_batch_id
        and (game.get("launchbox_db_id") or game.get("igdb_id") or game.get("screenscraper_id"))
        and any(not game.get(kind) for kind in kinds)
    ][:AUTO_SCRAPE_SGDB_BUDGET]
    filled, errors = 0, []
    for game in targets:
        if cancel_event is not None and cancel_event.is_set():
            break
        name = str(game.get("name") or "")
        missing = [kind for kind in kinds if not game.get(kind)]
        try:
            found = search_steamgrid_games(name, limit=1, cache_dir=DATA.parent / "cache")
            if not found:
                continue
            metadata = steamgrid_game_info(found[0].get("id"), cache_dir=DATA.parent / "cache")
            urls = choose_steamgrid_media(metadata, missing)
        except (OSError, ValueError) as error:
            errors.append(f"{name}: {error}")
            continue
        slug = "".join(char if char.isalnum() or char in "-_ " else "" for char in name).strip().replace(" ", "-")[:60]
        media_root = DATA.parent / "media" / "steamgrid" / (slug or str(game.get("game_id")))
        downloaded = {}
        for kind, url in urls.items():
            url = clean_steamgrid_url(url)
            if not url:
                continue
            try:
                downloaded[kind] = download_bytes(url, media_root / f"{kind}{_auto_scrape_ext(url)}")
            except (OSError, ValueError):
                continue
        if not downloaded:
            continue
        stable_id = str(game.get("game_id") or "")
        def mutate(state, stable_id=stable_id, downloaded=downloaded):
            game_from_payload(state, {"game_id": stable_id}).update(downloaded)
        try:
            transact_state(mutate)
            filled += 1
        except Exception as error:
            errors.append(f"{name}: {error}")
    if filled:
        bump_media_epoch()
    return {"filled": filled, "errors": errors[-10:]}


def _auto_scrape_media_worker(cancel_event, import_batch_id, media_types, overwrite):
    summary = {"batch": import_batch_id, "media_types": list(media_types)}
    summary["match_wait"] = _wait_for_match_job(import_batch_id, cancel_event)
    state = load_state()
    targets = [
        game for game in state.get("games", [])
        if str(game.get("import_batch_id") or "") == import_batch_id and game.get("launchbox_db_id")
    ]
    summary["targets"] = len(targets)
    if not METADATA_DATABASE.is_file():
        summary["lbdb"] = {"skipped": "metadata database not downloaded"}
    else:
        changes_by_id, errors = {}, []
        for game in targets:
            if cancel_event is not None and cancel_event.is_set():
                break
            stable_id = str(game.get("game_id") or "")
            original = dict(game)
            try:
                updated = apply_game_metadata(
                    dict(original), METADATA_DATABASE, int(game["launchbox_db_id"]),
                    list(media_types), DATA.parent / "media/launchbox", overwrite,
                )
                updated.pop("_media_notes", None)
                changes = {key: value for key, value in updated.items() if original.get(key) != value}
                if changes:
                    changes_by_id[stable_id] = changes
            except Exception as error:
                errors.append(f"{original.get('name', stable_id)}: {error}")
        applied_ids, gone_ids = [], []
        if changes_by_id:
            def mutate(state, changes_by_id=changes_by_id):
                applied_ids.clear()
                gone_ids.clear()
                for stable_id, changes in changes_by_id.items():
                    try:
                        game_from_payload(state, {"game_id": stable_id}).update(changes)
                    except (IndexError, KeyError, ValueError):
                        # The game was deleted (or re-ided) while the scrape ran.
                        # One vanished game must not roll back the media every
                        # other game in the batch just downloaded.
                        gone_ids.append(stable_id)
                        continue
                    applied_ids.append(stable_id)

            transact_state(mutate)
            for stable_id in gone_ids:
                errors.append(f"{stable_id}: game is no longer in the library")
            # Media landed for at least one game, so every client has to refetch.
            if applied_ids:
                bump_media_epoch()
        summary["lbdb"] = {"updated": len(applied_ids), "errors": errors[-10:]}
    # Optional SteamGridDB fill runs regardless of LBDB availability.
    summary["steamgrid"] = _auto_scrape_steamgrid_fill(import_batch_id, media_types, cancel_event)
    return summary


def queue_auto_scrape(import_batch_id, *, media_types=None, overwrite=False):
    """Submit exactly the two auto-scrape jobs for one import batch.

    Returns (match_job_id, media_job_id, preview_id). preview_id is None
    when the metadata database is not downloaded; the match job then only
    runs the opted-in online passes.
    """
    batch = str(import_batch_id or "").strip()
    if not batch:
        raise ValueError("import_batch_id is required for auto-scrape.")
    if media_types is None:
        settings = load_state().get("settings", {})
        media_types = sorted(set(settings.get("auto_import_media_types") or AUTO_SCRAPE_DEFAULT_MEDIA))
    media_types = [str(kind) for kind in media_types]
    if not set(media_types) <= set(MEDIA_TYPES_ALL):
        raise ValueError("Invalid media type selection.")
    preview_id = None
    if METADATA_DATABASE.is_file():
        preview_id = create_match_preview_record(import_batch_id=batch)["preview_id"]

    def match_worker(cancel_event, batch=batch, preview_id=preview_id):
        return _auto_scrape_match_worker(cancel_event, batch, preview_id)

    def media_worker(cancel_event, batch=batch, media_types=media_types, overwrite=overwrite):
        return _auto_scrape_media_worker(cancel_event, batch, media_types, overwrite)

    match_job = JOB_MANAGER.submit(
        f"metadata-match:{batch}",
        match_worker,
        replace=True,
        operation_type="metadata.match_auto",
        input_data={"import_batch_id": batch, "preview_id": preview_id},
    )
    media_job = JOB_MANAGER.submit(
        f"metadata-media:{batch}",
        media_worker,
        replace=True,
        operation_type="metadata.media_auto",
        input_data={"import_batch_id": batch, "media_types": media_types},
    )
    return match_job["job_id"], media_job["job_id"], preview_id


@route("POST", "/api/v2/metadata/auto-scrape", spec="handlers.metadata.metadata_auto_scrape")
def metadata_auto_scrape(handler, payload):
    """Queue the two auto-scrape jobs for one import batch. 202 on success; v2 only."""
    payload = payload or {}
    batch = str(payload.get("import_batch_id") or "").strip()
    if not batch:
        raise BadRequest("import_batch_id is required.")
    if not _auto_scrape_settings()["scrape_after_import"]:
        handler.send_json(200, {"queued": False, "reason": "scrape_after_import is disabled"})
        return
    try:
        match_job_id, media_job_id, preview_id = queue_auto_scrape(
            batch,
            media_types=payload.get("media_types"),
            overwrite=bool(payload.get("overwrite")),
        )
    except ValueError as error:
        raise BadRequest(str(error)) from None
    handler.send_json(202, {
        "queued": True,
        "import_batch_id": batch,
        "match_job_id": match_job_id,
        "media_job_id": media_job_id,
        "preview_id": preview_id,
    })


SCRAPE_SETTING_KEYS = (
    "scrape_after_import",
    "scrape_screenscraper_enabled",
    "scrape_igdb_enabled",
    "scrape_steamgrid_enabled",
)
SCRAPE_SETTING_DEFAULTS = {
    "scrape_after_import": True,
    "scrape_screenscraper_enabled": False,
    "scrape_igdb_enabled": False,
    "scrape_steamgrid_enabled": False,
}


@route("GET", "/api/v2/metadata/scrape-settings", spec="handlers.metadata._api_get_api_v2_metadata_scrape_settings")
def _api_get_api_v2_metadata_scrape_settings(handler, parsed):
    """Read the auto-scrape master toggle + provider opt-ins (owned persistence).

    These live in raw state settings so the feature never touches the
    settings-handler normalization or the public-settings projection.
    """
    settings = load_state().get("settings", {})
    handler.send_json(200, {
        key: bool(settings.get(key, SCRAPE_SETTING_DEFAULTS[key]))
        for key in SCRAPE_SETTING_KEYS
    })


@route("POST", "/api/v2/metadata/scrape-settings", spec="handlers.metadata._api_post_api_v2_metadata_scrape_settings")
def _api_post_api_v2_metadata_scrape_settings(handler, payload):
    """Persist the auto-scrape master toggle + provider opt-ins (owned persistence).

    Only the four known keys are written, bool-coerced; anything else in the
    payload is ignored.
    """
    payload = payload or {}
    updates = {
        key: bool(payload.get(key, SCRAPE_SETTING_DEFAULTS[key]))
        for key in SCRAPE_SETTING_KEYS
        if key in payload
    }
    def mutate(state):
        settings = state.setdefault("settings", {})
        settings.update(updates)
    transact_state(mutate)
    settings = load_state().get("settings", {})
    handler.send_json(200, {
        key: bool(settings.get(key, SCRAPE_SETTING_DEFAULTS[key]))
        for key in SCRAPE_SETTING_KEYS
    })


def _lbdb_media_candidates(database_id, kind_for_type):
    """Image candidates for one LaunchBox database id, as ``{kind, type, url, region}`` dicts."""
    try:
        connection = sqlite3.connect(METADATA_DATABASE)
        try:
            rows = connection.execute(
                "SELECT type, filename, region FROM images WHERE database_id = ? ORDER BY type, region",
                (database_id,),
            ).fetchall()
        finally:
            connection.close()
    except sqlite3.Error as error:
        # A missing, truncated, or locked database used to escape as a plain
        # sqlite3.Error and surface as a 500. It is the same "download the
        # database again" condition the routes already answer with 409.
        raise Conflict("The metadata database could not be read; download it again.") from error
    return [
        {
            "kind": kind_for_type[str(image_type or "")],
            "type": str(image_type or ""),
            "url": IMAGE_URL + str(filename or ""),
            "region": str(region or ""),
        }
        for image_type, filename, region in rows
        if filename and str(image_type or "") in kind_for_type
    ]


def _lbdb_candidate_urls(database_id):
    """``{(kind, url)}`` pairs the server may download for one LaunchBox record.

    Trust boundary for exact-thumbnail apply: a ``media_urls`` value is only
    downloaded when it matches a candidate the database itself carries for the
    chosen record, so a client cannot make the server fetch an arbitrary URL.
    """
    kind_for_type = {}
    for kind, lbdb_types in MEDIA_TYPE_MAP.items():
        for lbdb_type in lbdb_types:
            kind_for_type.setdefault(lbdb_type, kind)
    return {
        (entry["kind"], entry["url"])
        for entry in _lbdb_media_candidates(database_id, kind_for_type)
    }


def _clean_exact_media_urls(value, allowed):
    """Validate an exact-candidate ``{kind: url}`` map for thumbnail chooser apply.

    Only http(s) URLs for known media kinds that appear in ``allowed``
    (the candidate set for the chosen provider record) survive; anything
    else is dropped so the client cannot pick an arbitrary download URL.
    """
    cleaned = {}
    if isinstance(value, dict):
        for kind, url in value.items():
            kind = str(kind or "").strip()
            url = str(url or "").strip()
            if kind in MEDIA_TYPES_ALL and _EXACT_MEDIA_URL_RE.match(url) and (kind, url) in allowed:
                cleaned[kind] = url
    return cleaned
