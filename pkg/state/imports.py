"""Import consolidation, folder scanning, and cloud sync logic for OpenBox.

Extracted from webapp_state.py to keep that module a thin re-export shim.
"""

import copy
from datetime import datetime, timezone
import json
import logging
import multiprocessing
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path

from cloud_sync import apply_synced_stats, sync_statistics
from importers import heroic_bases, import_heroic, import_lutris, import_steam, steam_roots
from openbox import DATA, EXTENSIONS, PLATFORM_BY_EXTENSION, load_state, update_state
from plugins import emit_plugin_event
from pkg.parity.parity_emulator_defs import list_scan_configs, scan_folder as scan_emulator_folder
from pkg.parity.launch_tokens import build_launch_args
from pkg.platform_compat import IS_WINDOWS, join_command
from pkg.parity.parity_gameyfin import GameyfinError, catalog_gameyfin
from pkg.parity.parity_identity import cross_source_identity, source_family, source_identities
from pkg.parity.parity_import import import_multi_platform, recommend_emulators
from pkg.parity.parity_import_policy import filter_imported
from pkg.parity.parity_media import (
    MEDIA_QUEUE_BUILTIN_SOURCES,
    enqueue_media_job,
    media_queue_worker,
    media_types_from_settings,
    normalize_video_fields,
)
from pkg.parity.parity_premium import import_with_emulator_choice
from pkg.parity.parity_storefront import catalog_entries_to_games, storefront_catalog
from settings_schema import normalize_relink_mode

LOGGER = logging.getLogger("openbox")

WATCH_STOP = threading.Event()

_GENERIC_FILENAMES = frozenset({
    "eboot.bin",
    "default.xex",
    "boot.bin",
    "game.iso",
    "game.bin",
    "game.cue",
    "game.chd",
    "rom.bin",
    "disc1.iso",
    "disc 1.iso",
    "disk1.iso",
    "disk 1.iso",
    "index.html",
    "main.exe",
    "setup.exe",
    "data.bin",
})

_IMPORT_PROGRESS_LOCK = threading.Lock()
_IMPORT_PROGRESS_BY_DATA: dict[str, dict] = {}


def _progress_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _progress_store_key(data_dir=None) -> str:
    base = Path(data_dir) if data_dir is not None else DATA.parent
    try:
        return os.path.realpath(str(base))
    except OSError:
        return str(base)


def empty_import_progress() -> dict:
    return {
        "type": "import.scan",
        "active": False,
        "job_id": "",
        "mode": "",
        "state": "idle",
        "phase": "done",
        "source_path": "",
        "current_path": "",
        "current_title": "",
        "current": 0,
        "total": 0,
        "added": 0,
        "relinked": 0,
        "skipped": 0,
        "ambiguous": 0,
        "errors": 0,
        "sources": [],
        "relinked_items": [],
        "pending_relinks": [],
        "ambiguous_relinks": [],
        "updated_at": _progress_now_iso(),
    }


def get_import_progress(data_dir=None) -> dict:
    key = _progress_store_key(data_dir)
    with _IMPORT_PROGRESS_LOCK:
        snap = _IMPORT_PROGRESS_BY_DATA.get(key)
        return copy.deepcopy(snap) if snap is not None else empty_import_progress()


def set_import_progress(snapshot: dict, data_dir=None) -> dict:
    key = _progress_store_key(data_dir)
    stored = copy.deepcopy(snapshot)
    stored.setdefault("type", "import.scan")
    stored["updated_at"] = _progress_now_iso()
    with _IMPORT_PROGRESS_LOCK:
        _IMPORT_PROGRESS_BY_DATA[key] = stored
        return copy.deepcopy(stored)


def init_import_progress_if_new(snapshot: dict, data_dir=None) -> dict | None:
    """Insert an initial queued snapshot unless a worker already stored this job_id."""
    key = _progress_store_key(data_dir)
    stored = copy.deepcopy(snapshot)
    job_id = str(stored.get("job_id") or "")
    stored.setdefault("type", "import.scan")
    stored["updated_at"] = _progress_now_iso()
    with _IMPORT_PROGRESS_LOCK:
        current = _IMPORT_PROGRESS_BY_DATA.get(key)
        if job_id and current is not None and str(current.get("job_id") or "") == job_id:
            return None
        _IMPORT_PROGRESS_BY_DATA[key] = stored
        return copy.deepcopy(stored)


def update_import_progress(patch: dict, data_dir=None) -> dict:
    key = _progress_store_key(data_dir)
    with _IMPORT_PROGRESS_LOCK:
        current = _IMPORT_PROGRESS_BY_DATA.get(key)
        if current is None:
            current = empty_import_progress()
            _IMPORT_PROGRESS_BY_DATA[key] = current
        current.update(copy.deepcopy(patch))
        current["updated_at"] = _progress_now_iso()
        return copy.deepcopy(current)


def remove_resolved_relinks_from_progress(resolved_game_ids, resolved_new_paths, data_dir=None) -> None:
    if not resolved_game_ids and not resolved_new_paths:
        return
    key = _progress_store_key(data_dir)
    with _IMPORT_PROGRESS_LOCK:
        current = _IMPORT_PROGRESS_BY_DATA.get(key)
        if not current:
            return
        pending = current.get("pending_relinks")
        if isinstance(pending, list):
            current["pending_relinks"] = [
                item for item in pending
                if str(item.get("game_id") or "") not in resolved_game_ids
                and str(item.get("new_path") or "") not in resolved_new_paths
            ]
        ambiguous = current.get("ambiguous_relinks")
        if isinstance(ambiguous, list):
            kept = []
            for item in ambiguous:
                if str(item.get("new_path") or "") in resolved_new_paths:
                    continue
                matches = item.get("matches") or []
                if any(str(m.get("game_id") or "") in resolved_game_ids for m in matches if isinstance(m, dict)):
                    continue
                kept.append(item)
            current["ambiguous_relinks"] = kept
        current["updated_at"] = _progress_now_iso()


def _has_uri_scheme(raw: str) -> bool:
    return "://" in str(raw or "").strip()


def _normalize_local_path(raw: str) -> str:
    trimmed = str(raw or "").strip()
    if not trimmed:
        return ""
    if _has_uri_scheme(trimmed):
        return trimmed
    try:
        expanded = Path(trimmed).expanduser()
        resolved = os.path.realpath(str(expanded)) if expanded.exists() else str(expanded)
    except OSError:
        resolved = trimmed
    while len(resolved) > 1 and resolved.endswith(("/", "\\")):
        resolved = resolved[:-1]
    return resolved


def _basename_casefolded(raw: str) -> str:
    trimmed = str(raw or "").strip().rstrip("/\\")
    base = trimmed.replace("\\", "/").rsplit("/", 1)[-1]
    return base.casefold()


def _is_generic_platform(lower_plat: str) -> bool:
    return not lower_plat or lower_plat in ("disc image", "arcade")


def _game_id_str(game: dict) -> str:
    val = game.get("game_id")
    if val is None or val == "":
        val = game.get("id")
    return "" if val is None else str(val)


def _game_public_id(game: dict):
    if game.get("id") is not None:
        return game.get("id")
    if game.get("game_id") is not None:
        return game.get("game_id")
    return ""


def _game_title(game: dict) -> str:
    return str(game.get("name") or game.get("title") or "")


def collect_import_sources(state: dict) -> list[str]:
    """Collect unique existing directories from watch_folders and emulator_scan_configs."""
    settings = state.get("settings") if isinstance(state, dict) else {}
    if not isinstance(settings, dict):
        return []
    out: list[str] = []
    seen: set[str] = set()

    def push_dir(raw):
        trimmed = str(raw or "").strip()
        if not trimmed:
            return
        try:
            if not Path(trimmed).expanduser().is_dir():
                return
        except OSError:
            return
        norm = _normalize_local_path(trimmed)
        if norm not in seen:
            seen.add(norm)
            out.append(trimmed)

    for folder in settings.get("watch_folders") or []:
        push_dir(folder)
    for cfg in settings.get("emulator_scan_configs") or []:
        if isinstance(cfg, dict):
            push_dir(cfg.get("folder"))
    return out


def apply_relink_selections(selections: list[dict]) -> dict:
    """Apply user-selected manual relinks inside a state transaction."""
    from webapp_state import transact_state

    relinked = 0
    skipped = 0
    results: list[dict] = []
    resolved_ids: set[str] = set()
    resolved_paths: set[str] = set()

    def mutate(state):
        nonlocal relinked, skipped
        games = state.get("games")
        if not isinstance(games, list):
            return
        path_owners: dict[str, int] = {}
        for idx, g in enumerate(games):
            if not isinstance(g, dict):
                continue
            norm = _normalize_local_path(g.get("path") or "")
            if norm:
                path_owners[norm] = idx
        for sel in selections:
            if not isinstance(sel, dict):
                skipped += 1
                results.append({"game_id": "", "new_path": "", "ok": False, "reason": "invalid_selection"})
                continue
            gid = str(sel.get("game_id") if sel.get("game_id") is not None else "").strip()
            new_path = str(sel.get("new_path") or "").strip()
            new_platform = str(sel.get("platform") or "").strip()
            if not gid or not new_path:
                skipped += 1
                results.append({"game_id": gid, "new_path": new_path, "ok": False, "reason": "invalid_selection"})
                continue
            try:
                exists = Path(new_path).expanduser().exists()
            except OSError:
                exists = False
            if not exists:
                skipped += 1
                results.append({"game_id": gid, "new_path": new_path, "ok": False, "reason": "missing_target"})
                continue
            idx = next(
                (i for i, g in enumerate(games) if isinstance(g, dict) and _game_id_str(g) == gid),
                None,
            )
            if idx is None:
                skipped += 1
                results.append({"game_id": gid, "new_path": new_path, "ok": False, "reason": "game_not_found"})
                continue
            norm_new = _normalize_local_path(new_path)
            owner = path_owners.get(norm_new)
            if owner is not None and owner != idx:
                skipped += 1
                results.append({"game_id": gid, "new_path": new_path, "ok": False, "reason": "path_already_owned"})
                continue
            old_path = str(games[idx].get("path") or "")
            old_norm = _normalize_local_path(old_path)
            if old_norm:
                path_owners.pop(old_norm, None)
            games[idx]["path"] = new_path
            if new_platform:
                old_plat = str(games[idx].get("platform") or "").strip().casefold()
                if not old_plat or old_plat == "disc image":
                    games[idx]["platform"] = new_platform
            path_owners[norm_new] = idx
            relinked += 1
            resolved_ids.add(gid)
            resolved_paths.add(new_path)
            results.append({"game_id": gid, "old_path": old_path, "new_path": new_path, "ok": True})

    transact_state(mutate)
    remove_resolved_relinks_from_progress(resolved_ids, resolved_paths)
    return {"ok": True, "relinked": relinked, "skipped": skipped, "results": results}


def game_identity(game):
    if game.get("steam_app_id"):
        return "steam", str(game["steam_app_id"])
    if game.get("heroic_app_id"):
        return "heroic", str(game.get("source", "")), str(game["heroic_app_id"])
    if game.get("lutris_id"):
        return "lutris", str(game["lutris_id"])
    # source_identities() already keys Gameyfin and Faugus by provider id; leaving
    # them out here made the key fall back to "path", which changes for a Gameyfin
    # title between its uninstalled folder and its installed file (RH-188).
    if game.get("gameyfin_id"):
        return "gameyfin", str(game["gameyfin_id"])
    if game.get("faugus_id"):
        return "faugus", str(game["faugus_id"])
    if game.get("gog_id"):
        return "gog", str(game["gog_id"])
    if game.get("ea_id"):
        return "ea", str(game["ea_id"])
    if game.get("ubisoft_id"):
        return "ubisoft", str(game["ubisoft_id"])
    if game.get("rom_name"):
        return "arcade", str(game.get("source", "")), str(game["rom_name"])
    return "path", str(Path(game.get("path", "")).expanduser())


def _launcher_label(game):
    if game.get("steam_app_id"):
        return "Steam"
    if game.get("heroic_app_id"):
        source = str(game.get("heroic_source") or game.get("source") or "").strip()
        return f"Heroic ({source})" if source else "Heroic"
    if game.get("lutris_id"):
        return "Lutris"
    if game.get("gameyfin_id"):
        return "Gameyfin"
    if game.get("faugus_id"):
        return "Faugus"
    if game.get("gog_id"):
        return "GOG"
    if game.get("ea_id"):
        return "EA app"
    if game.get("ubisoft_id"):
        return "Ubisoft Connect"
    return str(game.get("source") or "Imported").strip() or "Imported"


def _filled_launch_command(game):
    command = str(game.get("launch") or "").strip()
    if not command:
        return ""
    args = build_launch_args(command, game, data_dir=str(DATA.parent))
    return join_command(args)


def _application_for_game(game):
    path = str(game.get("path") or "").strip()
    if not path:
        return None
    return {
        "name": f"Launch with {_launcher_label(game)}",
        "path": path,
        "command": _filled_launch_command(game),
    }


def _append_unique_application(target, application):
    if not application:
        return False
    applications = target.setdefault("applications", [])
    key = (application.get("path", ""), application.get("command", ""))
    for existing in applications:
        if (existing.get("path", ""), existing.get("command", "")) == key:
            return False
    applications.append(application)
    return True


def _merge_source_fields(target, source):
    source_ids = set(source_identities(target))
    source_ids.update(source_identities(source))
    if source_ids:
        target["source_identities"] = sorted(source_ids)
    if source.get("heroic_app_id") and source.get("source") and not target.get("heroic_source"):
        target["heroic_source"] = str(source.get("source"))
    for field in (
        "steam_app_id", "heroic_app_id", "lutris_id", "gameyfin_id", "gameyfin_provider",
        "faugus_id", "gog_id", "ea_id", "ubisoft_id", "install_dir",
    ):
        if source.get(field) and not target.get(field):
            target[field] = source[field]
    for flag in ("owned", "store_catalog", "store_installed"):
        # Presence, not truthiness: a rescanned install that vanished must be
        # able to clear store_installed so the game becomes Missing.
        if flag in source and source[flag] is not None:
            target[flag] = source[flag]
    alternate_names = target.get("alternate_names")
    if not isinstance(alternate_names, list):
        alternate_names = []
    source_name = str(source.get("name") or "").strip()
    if source_name and source_name != target.get("name") and source_name not in alternate_names:
        alternate_names.append(source_name)
        target["alternate_names"] = alternate_names[:20]


# Every key `_merge_imported_game` can write. Compared before/after so callers
# can tell an idempotent re-match (the normal case on every auto-import tick)
# from a merge that actually changed the stored game.
_MERGE_TRACKED_KEYS = (
    "applications", "source_identities", "heroic_source",
    "steam_app_id", "heroic_app_id", "lutris_id", "gameyfin_id", "gameyfin_provider",
    "faugus_id", "gog_id", "ea_id", "ubisoft_id", "install_dir",
    "owned", "store_catalog", "store_installed", "alternate_names",
    "cover", "background", "clear_logo", "fanart", "banner", "icon",
    "path", "launch", "platform",
)


def _merge_tracked_snapshot(game):
    return {key: copy.deepcopy(game[key]) for key in _MERGE_TRACKED_KEYS if key in game}


def _merge_imported_game(target, source, *, add_launcher):
    """Merge *source* into *target*; True when the merged game changed."""
    before = _merge_tracked_snapshot(target)
    was_installed = bool(target.get("store_installed"))
    if add_launcher:
        _append_unique_application(target, _application_for_game(source))
    _merge_source_fields(target, source)
    for field in ("cover", "background", "clear_logo", "fanart", "banner", "icon"):
        if source.get(field) and not target.get(field):
            target[field] = source[field]
    if source.get("store_installed") and not was_installed:
        for field in ("path", "launch", "platform", "install_dir"):
            if source.get(field):
                target[field] = source[field]
        target["store_installed"] = True
    elif was_installed and add_launcher:
        # Cross-source merge of an uninstalled entry must not mark an installed game uninstalled (PC-50).
        target["store_installed"] = True
    return before != _merge_tracked_snapshot(target)


def _index_existing_games(games):
    exact, cross = {}, {}
    for game in games:
        for identity in source_identities(game):
            exact.setdefault(identity, game)
        title_identity = cross_source_identity(game)
        if title_identity:
            cross.setdefault(title_identity, game)
    return exact, cross


def consolidate_existing_games(games):
    exact, cross = {}, {}
    kept, removed = [], []
    for game in games:
        source_keys = source_identities(game)
        target = next((exact[key] for key in source_keys if key in exact), None)
        exact_match = target is not None
        title_identity = cross_source_identity(game)
        if (
            target is None
            and title_identity
            and title_identity in cross
            and source_family(cross[title_identity]) != source_family(game)
        ):
            target = cross.get(title_identity)
        if target is None:
            kept.append(game)
            for key in source_keys:
                exact.setdefault(key, game)
            if title_identity:
                cross.setdefault(title_identity, game)
            continue
        _merge_imported_game(target, game, add_launcher=not exact_match)
        removed.append(game.get("name", ""))
        for key in source_identities(target):
            exact.setdefault(key, target)
        title_identity = cross_source_identity(target)
        if title_identity:
            cross.setdefault(title_identity, target)
    games[:] = kept
    return removed


def import_folder_path(
    folder,
    recommend=True,
    chosen_emulators=None,
    *,
    relink_mode=None,
    inspect_archives=None,
    progress_cb=None,
    return_details=False,
):
    folder_str = str(folder)
    folder = Path(folder).expanduser()
    if not folder.is_dir():
        raise ValueError(f"Folder does not exist: {folder}")
    if progress_cb is not None:
        try:
            progress_cb({
                "phase": "scanning",
                "source_path": folder_str,
                "current_path": folder_str,
                "current_title": folder.name or folder_str,
                "current": 0,
                "total": 0,
            })
        except Exception:
            pass

    def _scan_progress(**kwargs):
        if progress_cb is None:
            return
        try:
            current = kwargs.get("current")
            if current is None:
                current = kwargs.get("processed_count")
            total = kwargs.get("total")
            if total is None:
                total = kwargs.get("total_count")
            found_count = kwargs.get("found_count")
            patch = {
                "phase": kwargs.get("phase") or "scanning",
                "source_path": kwargs.get("source_path") or folder_str,
            }
            for key in ("current_path", "current_title"):
                if key in kwargs and kwargs[key] is not None:
                    patch[key] = str(kwargs[key])
            if current is not None:
                patch["current"] = int(current)
            if total is not None:
                patch["total"] = int(total)
            elif found_count is not None:
                patch["total"] = int(found_count)
            progress_cb(patch)
        except Exception:
            pass

    if inspect_archives is None:
        try:
            stored_inspect = (
                load_state().get("settings", {}).get("inspect_archives_on_import", True)
            )
        except (OSError, ValueError):
            stored_inspect = True
        eff_inspect = True if stored_inspect is None else bool(stored_inspect)
    else:
        eff_inspect = bool(inspect_archives)
    if chosen_emulators:
        candidates, recommendations = import_with_emulator_choice(
            folder, EXTENSIONS, PLATFORM_BY_EXTENSION, chosen_emulators
        )
    else:
        if progress_cb is not None:
            candidates = import_multi_platform(
                folder,
                EXTENSIONS,
                PLATFORM_BY_EXTENSION,
                progress_callback=_scan_progress,
                inspect_archives=eff_inspect,
            )
        else:
            candidates = import_multi_platform(
                folder,
                EXTENSIONS,
                PLATFORM_BY_EXTENSION,
                inspect_archives=eff_inspect,
            )
        recommendations = {}
        for item in candidates:
            platform = item.get("platform", "")
            recommendations.setdefault(platform, recommend_emulators(platform))

    result = {
        "additions": [],
        "settings": {},
        "recommendations": recommendations,
        "relinked": 0,
        "relinked_items": [],
        "pending_relinks": [],
        "ambiguous_relinks": [],
        "skipped": 0,
    }
    found = len(candidates)
    progress_step = 1 if found <= 200 else 20

    def mutate(state):
        settings = state.get("settings", {})
        mode = (
            normalize_relink_mode(relink_mode)
            if relink_mode is not None
            else normalize_relink_mode(settings.get("relink_moved_on_import"))
        )
        existing: set[str] = set()
        missing_by_filename: dict[str, list[dict]] = {}
        for game in state["games"]:
            if not isinstance(game, dict):
                continue
            raw_path = str(game.get("path") or "").strip()
            if not raw_path:
                continue
            existing.add(raw_path)
            norm = _normalize_local_path(raw_path)
            if norm:
                existing.add(norm)
            if _has_uri_scheme(raw_path):
                continue
            try:
                exists = Path(raw_path).expanduser().exists()
            except OSError:
                exists = False
            if not exists:
                fname = _basename_casefolded(raw_path)
                if fname:
                    missing_by_filename.setdefault(fname, []).append({
                        "game": game,
                        "id": _game_public_id(game),
                        "game_id": _game_id_str(game),
                        "title": _game_title(game),
                        "old_path": raw_path,
                        "platform": str(game.get("platform") or ""),
                    })

        additions = []
        relinked_items = []
        pending_relinks = []
        ambiguous_relinks = []
        skipped = 0
        selected_recommendations = recommendations if recommend else {}

        for i, item in enumerate(candidates):
            p = str(item.get("path") or "").strip()
            norm_p = _normalize_local_path(p)
            cand_title = _game_title(item) or p.replace("\\", "/").rsplit("/", 1)[-1]
            if p in existing or (norm_p and norm_p in existing):
                skipped += 1
            else:
                fname = _basename_casefolded(p)
                cand_plat = str(item.get("platform") or "").strip()
                cand_plat_lower = cand_plat.casefold()
                matches = [] if (mode == "off" or not fname) else missing_by_filename.get(fname, [])
                if len(matches) == 1:
                    m = matches[0]
                    old_plat_lower = m["platform"].strip().casefold()
                    compat = (
                        _is_generic_platform(old_plat_lower)
                        or old_plat_lower == cand_plat_lower
                        or not cand_plat_lower
                        or fname not in _GENERIC_FILENAMES
                    )
                    if compat:
                        if mode == "auto":
                            target = m["game"]
                            target["path"] = p
                            final_plat = m["platform"]
                            if (
                                (not old_plat_lower or old_plat_lower == "disc image")
                                and cand_plat_lower
                                and cand_plat_lower != "disc image"
                            ):
                                target["platform"] = cand_plat
                                final_plat = cand_plat
                            for extra_key in ("archive_member", "extract_archive"):
                                if extra_key in item:
                                    target[extra_key] = item[extra_key]
                            missing_by_filename.pop(fname, None)
                            existing.add(p)
                            if norm_p:
                                existing.add(norm_p)
                            relinked_items.append({
                                "id": m["id"],
                                "game_id": m["game_id"],
                                "title": m["title"],
                                "old_path": m["old_path"],
                                "new_path": p,
                                "platform": final_plat,
                            })
                        else:
                            pending_relinks.append({
                                "game_id": m["game_id"],
                                "title": m["title"],
                                "old_path": m["old_path"],
                                "new_path": p,
                                "platform": cand_plat,
                                "filename": fname,
                                "candidates": [{
                                    "id": m["id"],
                                    "game_id": m["game_id"],
                                    "title": m["title"],
                                    "old_path": m["old_path"],
                                    "platform": m["platform"],
                                }],
                            })
                    else:
                        normalize_video_fields(item)
                        existing.add(p)
                        if norm_p:
                            existing.add(norm_p)
                        additions.append(item)
                        if recommend:
                            selected_recommendations.setdefault(cand_plat, recommend_emulators(cand_plat))
                elif len(matches) > 1:
                    ambiguous_relinks.append({
                        "new_path": p,
                        "filename": fname,
                        "platform": cand_plat,
                        "matches": [
                            {
                                "id": m["id"],
                                "game_id": m["game_id"],
                                "title": m["title"],
                                "old_path": m["old_path"],
                                "platform": m["platform"],
                            }
                            for m in matches
                        ],
                    })
                else:
                    normalize_video_fields(item)
                    existing.add(p)
                    if norm_p:
                        existing.add(norm_p)
                    additions.append(item)
                    if recommend:
                        selected_recommendations.setdefault(cand_plat, recommend_emulators(cand_plat))

            if progress_cb is not None and (i % progress_step == 0 or i + 1 == found):
                try:
                    progress_cb({
                        "phase": "importing",
                        "source_path": folder_str,
                        "current_path": p,
                        "current_title": cand_title,
                        "current": i + 1,
                        "total": found,
                        "added": len(additions),
                        "relinked": len(relinked_items),
                        "skipped": skipped,
                        "ambiguous": len(ambiguous_relinks),
                        "errors": 0,
                    })
                except Exception:
                    pass

        if additions:
            state["games"].extend(additions)
        result.update({
            "additions": additions,
            "settings": dict(settings),
            "recommendations": selected_recommendations,
            "relinked": len(relinked_items),
            "relinked_items": relinked_items,
            "pending_relinks": pending_relinks,
            "ambiguous_relinks": ambiguous_relinks,
            "skipped": skipped,
        })

    committed = update_state(mutate)
    added_paths = {str(game.get("path")) for game in result["additions"]}
    result["additions"] = [
        game for game in committed["games"] if isinstance(game, dict) and str(game.get("path")) in added_paths
    ]
    try:
        enqueue_import_media(result["additions"], result["settings"])
    except (OSError, ValueError):
        LOGGER.exception("Could not queue media for the imported folder")
    # Lifecycle event (F1e): a folder scan finished. game_added for the new
    # entries is emitted separately by the update_state diff.
    emit_plugin_event(DATA.parent / "plugins", "scan_finished", {
        "folder": str(folder),
        "added": len(result["additions"]),
        "scanned": len(candidates),
        "relinked": result["relinked"],
    })
    if return_details:
        return {
            "added": len(result["additions"]),
            "found": found,
            "skipped": result["skipped"],
            "relinked": result["relinked"],
            "recommendations": result["recommendations"],
            "relinked_items": result["relinked_items"],
            "pending_relinks": result["pending_relinks"],
            "ambiguous_relinks": result["ambiguous_relinks"],
        }
    return len(result["additions"]), len(candidates), result["recommendations"]


def import_folder_path_detailed(
    folder,
    recommend=True,
    chosen_emulators=None,
    *,
    relink_mode=None,
    inspect_archives=None,
    progress_cb=None,
):
    return import_folder_path(
        folder,
        recommend=recommend,
        chosen_emulators=chosen_emulators,
        relink_mode=relink_mode,
        inspect_archives=inspect_archives,
        progress_cb=progress_cb,
        return_details=True,
    )


def merge_imported_games(imported, identity_fn):
    result = {"added": 0, "found": 0}
    tracked_identities = set()
    tracked_ids = set()

    def track(game):
        tracked_identities.add(identity_fn(game))
        game_id = str(game.get("game_id") or "").strip()
        if game_id:
            tracked_ids.add(game_id)

    def mutate(state):
        filtered = filter_imported(imported, state)
        exact, cross = _index_existing_games(state["games"])
        legacy_existing = {identity_fn(game) for game in state["games"]}
        new_games = []
        timestamp = datetime.now().isoformat(timespec="seconds")
        for game in filtered:
            # Keep caller-owned importer records detached from the committed
            # state.  The warm state store retains the transaction object, so
            # appending this dict directly would leak generated fields such as
            # ``game_id`` back into the importer and affect later identity
            # decisions.
            game = copy.deepcopy(game)
            source_keys = source_identities(game)
            target = next((exact[key] for key in source_keys if key in exact), None)
            if target is not None or identity_fn(game) in legacy_existing:
                if target is not None:
                    if _merge_imported_game(target, game, add_launcher=False):
                        # Queue media only for a merge that changed something.
                        # Tracking every matched game re-enqueued the whole
                        # storefront library into media-queue.json on every
                        # auto-import tick (PC-105).
                        track(target)
                    for key in source_identities(target):
                        exact.setdefault(key, target)
                continue
            title_identity = cross_source_identity(game)
            if (
                title_identity
                and title_identity in cross
                and source_family(cross[title_identity]) != source_family(game)
            ):
                target = cross[title_identity]
                if _merge_imported_game(target, game, add_launcher=True):
                    track(target)
                for key in source_identities(target):
                    exact.setdefault(key, target)
                continue
            game["added_at"] = timestamp
            normalize_video_fields(game)
            new_games.append(game)
            legacy_existing.add(identity_fn(game))
            # A brand-new game needs provider media; an unchanged re-match does
            # not, or every auto-import tick re-enqueued the whole storefront
            # library (PC-105).
            track(game)
            for key in source_identities(game):
                exact.setdefault(key, game)
            if title_identity:
                cross.setdefault(title_identity, game)
        state["games"].extend(new_games)
        result.update({"added": len(new_games), "found": len(filtered)})

    committed = update_state(mutate)
    if tracked_identities and isinstance(committed, dict):
        queued_games = []
        for game in committed.get("games", []) or []:
            game_id = str(game.get("game_id") or "").strip()
            if game_id in tracked_ids or identity_fn(game) in tracked_identities:
                queued_games.append(game)
        if queued_games:
            try:
                enqueue_import_media(queued_games, committed.get("settings") or {})
            except (OSError, ValueError):
                LOGGER.exception("Could not queue media for imported games")
    return result["added"], result["found"]


def enqueue_import_media(games, settings=None, *, queue_path=None):
    """Queue provider media for imported games using the configured kinds."""
    settings = settings or {}
    queue_path = Path(queue_path) if queue_path else DATA.parent / "media-queue.json"
    media_types = sorted(media_types_from_settings(settings))
    try:
        limit = int(settings.get("media_download_limit", 0) or 0)
    except (TypeError, ValueError):
        limit = 0
    queued_games = 0
    for game in games or []:
        if limit and queued_games >= limit:
            break
        if not isinstance(game, dict):
            continue
        game_id = str(game.get("game_id") or "").strip()
        if not game_id:
            continue
        launchbox_id = game.get("launchbox_db_id")
        provider = str(game.get("metadata_provider") or "").strip()
        if not launchbox_id and not provider:
            continue
        source = provider or "launchbox"
        if source not in MEDIA_QUEUE_BUILTIN_SOURCES and not source.startswith("plugin:"):
            LOGGER.warning("Skipping unsupported media source for %s: %s", game_id, source)
            continue
        try:
            enqueue_media_job(queue_path, {
                "name": game.get("name"),
                "path": game.get("path"),
                "game_id": game_id,
                "source": source,
                "media": media_types,
            })
        except (OSError, ValueError) as error:
            LOGGER.warning("Could not queue media for %s: %s", game_id, error)
            if "queue is full" in str(error).casefold():
                break
            continue
        queued_games += 1
    return queued_games


_MEDIA_WORKER = {
    "thread": None,
    "cancel": None,
    "pause": None,
    "completed": 0,
    "failed": 0,
}
# The media worker handle is shared between the routes that start, pause,
# resume, and cancel it, so every read/write goes through one lock: two
# concurrent starts used to spawn two workers consuming the same queue, and a
# resume could clear the events of the worker it was racing.
_MEDIA_QUEUE_LOCK = threading.Lock()


def _media_worker_snapshot():
    with _MEDIA_QUEUE_LOCK:
        return dict(_MEDIA_WORKER)


def _media_worker_progress(event):
    if isinstance(event, dict):
        with _MEDIA_QUEUE_LOCK:
            if event.get("status") == "completed":
                _MEDIA_WORKER["completed"] += 1
            elif event.get("status") == "failed":
                _MEDIA_WORKER["failed"] += 1
    try:
        from pkg.state.sse import broadcast_event

        broadcast_event("media-queue", event)
    except Exception:  # noqa: BLE001 - progress must never break the worker
        pass


def start_media_queue_worker(cancel_event=None):
    """Start the durable media queue worker after the auto-import worker."""
    with _MEDIA_QUEUE_LOCK:
        thread = _MEDIA_WORKER.get("thread")
        if thread is not None and thread.is_alive():
            return thread
        cancel = cancel_event or threading.Event()
        if cancel.is_set():
            # Resuming after a cancel used to hand the new worker the cancelled
            # event, so it exited before its first tick.
            cancel = threading.Event()
        pause = threading.Event()
        _MEDIA_WORKER.update({"cancel": cancel, "pause": pause, "completed": 0, "failed": 0})
        thread = threading.Thread(
            target=media_queue_worker,
            kwargs={
                "cancel_event": cancel,
                "pause_event": pause,
                "progress": _media_worker_progress,
                "queue_path": DATA.parent / "media-queue.json",
            },
            name="media-queue",
            daemon=True,
        )
        _MEDIA_WORKER["thread"] = thread
        # Start under the lock: `is_alive()` is False until start() runs, so a
        # second caller would otherwise see no worker and create a duplicate.
        thread.start()
        return thread


def media_queue_worker_state():
    """Runtime status for the media queue routes (no thread joins)."""
    worker = _media_worker_snapshot()
    thread = worker.get("thread")
    pause = worker.get("pause")
    cancel = worker.get("cancel")
    running = thread is not None and thread.is_alive()
    paused = bool(pause is not None and pause.is_set())
    cancelled = bool(cancel is not None and cancel.is_set())
    # An exited worker is stopped, not "paused": the pause flag outlives the
    # thread, so the old order reported a dead worker as pausable forever.
    if running and cancelled:
        state = "cancelled"
    elif running and paused:
        state = "paused"
    elif running:
        state = "running"
    elif cancelled:
        state = "cancelled"
    else:
        state = "stopped"
    return {
        "state": state,
        "running": running,
        "paused": paused,
        "cancelled": cancelled,
        "completed": int(worker.get("completed") or 0),
        "failed": int(worker.get("failed") or 0),
    }


def pause_media_queue_worker():
    with _MEDIA_QUEUE_LOCK:
        pause = _MEDIA_WORKER.get("pause")
        if pause is not None:
            pause.set()
    return media_queue_worker_state()


def resume_media_queue_worker():
    with _MEDIA_QUEUE_LOCK:
        pause = _MEDIA_WORKER.get("pause")
        cancel = _MEDIA_WORKER.get("cancel")
        if pause is not None:
            pause.clear()
        if cancel is not None:
            cancel.clear()
        thread = _MEDIA_WORKER.get("thread")
        needs_start = thread is None or not thread.is_alive()
    if needs_start:
        start_media_queue_worker()
    return media_queue_worker_state()


def cancel_media_queue_worker():
    with _MEDIA_QUEUE_LOCK:
        cancel = _MEDIA_WORKER.get("cancel")
        pause = _MEDIA_WORKER.get("pause")
        if cancel is not None:
            cancel.set()
        if pause is not None:
            pause.clear()
    return media_queue_worker_state()


# How long one slice of the inter-tick sleep may last. The loop re-checks the
# cancel event and WATCH_STOP between slices, so a stopped worker no longer
# sleeps out the full 300 s backoff.
IMPORT_WAIT_SLICE = 0.5


def _wait_for_next_tick(delay, cancel_event=None):
    """Sleep up to *delay* seconds; True when the worker should stop.

    Without a cancel event this is exactly the old single ``WATCH_STOP`` wait.
    With one, the sleep is sliced so a stop request during a 300 s backoff is
    honoured in about ``IMPORT_WAIT_SLICE`` seconds instead of minutes.
    """
    if cancel_event is None:
        return WATCH_STOP.wait(delay)
    deadline = time.monotonic() + max(0.0, float(delay))
    while True:
        if cancel_event.is_set():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if WATCH_STOP.wait(min(remaining, IMPORT_WAIT_SLICE)):
            return True


def auto_import_worker(cancel_event=None):
    delay = 10
    # A tick that imported nothing backs off instead of retrying at the floor.
    # The scan cost is real -- a Steam import walks the whole library, and each
    # provider merge runs a transaction -- and on a default install with one
    # watch folder almost every tick finds nothing. Backing off keeps a
    # newly-dropped ROM from waiting minutes, while an idle install stops
    # paying for the tick at all. The state store now also skips the write when
    # a mutation changes nothing, so an idle tick is cheap; this is about not
    # doing the scan in the first place.
    idle_delay = 10
    while not _wait_for_next_tick(delay, cancel_event):
        if cancel_event and cancel_event.is_set():
            return
        try:
            found = _auto_import_tick(cancel_event)
        except Exception:  # noqa: BLE001 - one bad importer must never end the worker
            LOGGER.exception("Automatic import tick failed; retrying")
            found = 0

        # Back off only when the whole tick found nothing, and return to the
        # floor as soon as it does, so a new ROM is still picked up promptly.
        delay = 10 if found else min(idle_delay * 2, 300)
        idle_delay = delay


def _auto_import_tick(cancel_event=None):
    """Run one import pass and return how many games it added."""
    try:
        state = load_state()
    except Exception as error:
        LOGGER.exception("Automatic import paused because library state could not be read: %s", error)
        return 0
    if cancel_event is not None and cancel_event.is_set():
        return 0
    settings = state.get("settings", {})
    folders = settings.get("watch_folders", [])
    found = 0
    for folder in folders:
        try:
            added, _scanned, _recommendations = import_folder_path(folder)
            found += int(added or 0)
        except (OSError, ValueError) as error:
            LOGGER.warning("Watched-folder import failed for %s: %s", folder, error)
    storefront = settings.get("storefront_auto_import", {})
    if not isinstance(storefront, dict):
        # A hand-edited state (or an older shape) can hold a bool or a
        # string here; iterating it crashed the worker thread for good.
        LOGGER.warning("storefront_auto_import is not an object; skipping storefront imports")
        storefront = {}
    excluded_platforms = auto_import_excluded_platforms(settings)

    def source_config(key, storefront=storefront):
        value = storefront.get(key, {})
        if isinstance(value, bool):
            return {"enabled": value, "platform": "", "include_uninstalled": False}
        return value if isinstance(value, dict) else {}

    def configured_import(key, importer, identity, excluded_platforms=excluded_platforms):
        nonlocal found
        config = source_config(key)
        if not config.get("enabled"):
            return
        try:
            imported = importer()
            platform = str(config.get("platform") or "").strip()[:80]
            if platform:
                for game in imported:
                    game["platform"] = platform
            if not config.get("include_uninstalled"):
                imported = [game for game in imported if game.get("store_installed") is not False]
            imported = [
                game for game in imported
                if str(game.get("platform") or "").strip().casefold() not in excluded_platforms
            ]
            found += merge_imported_games(imported, identity)[0]
        except (OSError, ValueError, GameyfinError, subprocess.SubprocessError) as error:
            LOGGER.warning("%s auto-import failed: %s", key, error)

    configured_import("steam", import_steam, lambda game: ("steam", str(game.get("steam_app_id", ""))))
    configured_import(
        "heroic", import_heroic,
        lambda game: ("heroic", str(game.get("source", "")), str(game.get("heroic_app_id", ""))),
    )
    configured_import("lutris", import_lutris, lambda game: ("lutris", str(game.get("lutris_id", ""))))
    if IS_WINDOWS:  # pragma: no cover - Windows branch exercised on windows CI
        from pkg.parity.parity_storefront_windows import import_ea, import_gog, import_ubisoft

        configured_import("gog", import_gog, lambda game: ("gog", str(game.get("gog_id", ""))))
        configured_import("ea", import_ea, lambda game: ("ea", str(game.get("ea_id", ""))))
        configured_import("ubisoft", import_ubisoft, lambda game: ("ubisoft", str(game.get("ubisoft_id", ""))))
    if source_config("gameyfin").get("enabled"):
        try:
            config = source_config("gameyfin")
            catalog, _providers = catalog_gameyfin(settings)
            imported = catalog_entries_to_games(
                catalog, installed_only=not config.get("include_uninstalled")
            )
            platform = str(config.get("platform") or "").strip()[:80]
            if platform:
                for game in imported:
                    game["platform"] = platform
            imported = [
                game for game in imported
                if str(game.get("platform") or "").strip().casefold() not in excluded_platforms
            ]
            found += merge_imported_games(
                imported, lambda game: ("gameyfin", str(game.get("gameyfin_id", "")))
            )[0]
        except (OSError, ValueError, GameyfinError, subprocess.SubprocessError) as error:
            LOGGER.warning("Gameyfin auto-import failed: %s", error)
    for key in storefront:
        plugin_id = plugin_storefront_id(key)
        if not plugin_id:
            continue
        config = source_config(key)
        if not config.get("enabled"):
            continue
        try:
            from pkg.parity.parity_plugin_storefront import plugin_storefront_import

            imported = plugin_storefront_import(plugin_id)
            platform = str(config.get("platform") or "").strip()[:80]
            if platform:
                for game in imported:
                    game["platform"] = platform
            if not config.get("include_uninstalled"):
                imported = [game for game in imported if game.get("store_installed") is not False]
            imported = [
                game for game in imported
                if str(game.get("platform") or "").strip().casefold() not in excluded_platforms
            ]
            found += merge_imported_games(
                imported, lambda game, plugin_id=plugin_id: (
                    "plugin", plugin_id, str(game.get("game_id") or "")
                )
            )[0]
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            LOGGER.warning("%s auto-import failed: %s", key, error)
    for config in list_scan_configs(state):
        if not config.get("auto_update"):
            continue
        folder = str(config.get("folder", "")).strip()
        if not folder:
            continue
        try:
            imported = scan_emulator_folder(
                folder,
                emulator_id=str(config.get("emulator_id", "")).strip() or None,
            )
            found += merge_imported_games(
                imported, lambda game: ("path", str(game.get("path", "")))
            )[0]
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            LOGGER.warning("Emulator scan auto-update failed for %s: %s", folder, error)
    return found


STOREFRONT_SCAN_TIMEOUT = 30
STOREFRONT_SOURCES = ("steam", "heroic", "lutris", "gameyfin")
_STOREFRONT_STATUS_FILE = "storefront-status.json"
_STOREFRONT_NAMES = {"steam": "Steam", "heroic": "Heroic", "lutris": "Lutris", "gameyfin": "Gameyfin"}


def plugin_storefront_id(source):
    """Return the plugin id for a ``plugin:<id>`` source, or ``""``."""
    value = str(source or "").strip()
    return value.split(":", 1)[1] if value.startswith("plugin:") and len(value) > 7 else ""


def storefront_plugin_map(plugins_dir=None):
    """Return enabled storefront plugins keyed by source id."""
    from pkg.parity.parity_plugin_storefront import list_storefront_plugins

    root = Path(plugins_dir) if plugins_dir is not None else DATA.parent / "plugins"
    try:
        items = list_storefront_plugins(root)
    except (OSError, ValueError):
        return {}
    return {f"plugin:{item['plugin_id']}": item for item in items}


def storefront_source_ids(plugins_dir=None):
    """Return built-in storefront ids plus enabled plugin storefronts."""
    return (*STOREFRONT_SOURCES, *storefront_plugin_map(plugins_dir))


def _storefront_source_present(source, settings, home=None, plugin_sources=None):
    home = home or Path.home()
    if source == "steam":
        return any((root / "steamapps").is_dir() for root in steam_roots(home))
    if source == "heroic":
        return any(base.is_dir() for base in heroic_bases(home))
    if source == "lutris":
        return bool(shutil.which("lutris") or shutil.which("flatpak"))
    if source == "gameyfin":
        return bool(str(settings.get("gameyfin_url") or "").strip())
    if plugin_storefront_id(source):
        return source in (plugin_sources or {})
    return False


def _storefront_catalog_job(source, settings, include_uninstalled, plugins_dir, result_queue):
    """Spawn-safe child: never returns non-plain data and never mutates state."""
    try:
        plugin_id = plugin_storefront_id(source)
        if plugin_id:
            from pkg.parity.parity_plugin_storefront import plugin_storefront_import

            games = plugin_storefront_import(
                plugin_id,
                installed_only=not include_uninstalled,
                plugins_dir=plugins_dir,
            )
            result_queue.put({"games": games, "error": ""})
            return
        entries = storefront_catalog(source, settings=settings)
        result_queue.put({"entries": entries, "error": ""})
    except Exception as error:  # child boundary: report, do not traceback into the queue
        result_queue.put({"entries": [], "games": [], "error": str(error)[:500]})


def _stop_child_process(process, grace=5.0):
    """End a scan child, escalating terminate -> kill so it cannot outlive the scan."""
    if process.is_alive():
        process.terminate()
        process.join(grace)
    if process.is_alive():
        process.kill()
        process.join(2)


def _call_with_timeout(fn, args, timeout=STOREFRONT_SCAN_TIMEOUT):
    """Run a top-level callable in a child process, with a hard wall clock.

    Read the queue before joining: a catalog large enough to fill the pipe would
    otherwise deadlock the parent while it waits for the child to exit.
    """
    context = multiprocessing.get_context("spawn")
    result_queue = context.Queue()
    process = context.Process(target=fn, args=(*args, result_queue), daemon=True)
    process.start()
    try:
        payload = result_queue.get(timeout=timeout)
    except queue.Empty:
        _stop_child_process(process, grace=5)
        raise TimeoutError(f"Storefront scan timed out after {timeout}s.") from None
    except BaseException:
        # EOFError when the child died before posting its result, a closed queue,
        # or an interrupt: the child used to keep running past the scan that gave
        # up on it, holding its own copy of the storefront client until exit.
        _stop_child_process(process, grace=2)
        raise
    finally:
        result_queue.close()
        result_queue.join_thread()
    process.join(5)
    _stop_child_process(process, grace=2)
    return payload


def _source_game_identity(source, game):
    """Match key for one catalog game / library game of *source*.

    ``None`` means "this row has no usable id" and must not be matched at all:
    the Heroic key used to be ``(source, "", "")``-ish and could match unrelated
    games. Heroic also stores its platform store in ``heroic_source``, so a
    consolidated game whose primary ``source`` is ``"Steam"`` was never matched.
    """
    plugin_id = plugin_storefront_id(source)
    if plugin_id:
        return ("plugin", plugin_id, str(game.get("game_id") or ""))
    if source == "steam":
        app_id = str(game.get("steam_app_id") or "").strip()
        return ("steam", app_id) if app_id else None
    if source == "heroic":
        app_id = str(game.get("heroic_app_id") or "").strip()
        store = str(game.get("heroic_source") or "").strip() or str(game.get("source") or "").strip()
        return ("heroic", store, app_id) if app_id and store else None
    if source == "lutris":
        lutris_id = str(game.get("lutris_id") or "").strip()
        return ("lutris", lutris_id) if lutris_id else None
    gameyfin_id = str(game.get("gameyfin_id") or "").strip()
    return ("gameyfin", gameyfin_id) if gameyfin_id else None


def _storefront_status_path():
    return DATA.parent / _STOREFRONT_STATUS_FILE


def read_storefront_status():
    try:
        payload = json.loads(_storefront_status_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"sources": []}
    return payload if isinstance(payload, dict) and isinstance(payload.get("sources"), list) else {"sources": []}


def _write_storefront_status(sources):
    from backend_io import atomic_write_text
    atomic_write_text(_storefront_status_path(), json.dumps({"sources": sources}, indent=2) + "\n", mode=0o600)


def storefront_scan_worker(cancel_event=None, sources=None, include_uninstalled=True, timeout=STOREFRONT_SCAN_TIMEOUT):
    """Refresh installed state for every configured storefront without deleting games.

    Each source is scanned in a child process. A timeout or provider error records
    that source and leaves the library untouched; earlier sources stay applied.
    """
    state = load_state()
    settings = state.get("settings", {})
    plugins_dir = DATA.parent / "plugins"
    plugin_sources = storefront_plugin_map(plugins_dir)
    known = (*STOREFRONT_SOURCES, *plugin_sources)
    requested = [str(source).casefold() for source in (sources or known)]
    unknown = [source for source in requested if source not in known]
    if unknown:
        raise ValueError(f"Unknown storefront source: {unknown[0]}")
    def pending_status(source):
        plugin_id = plugin_storefront_id(source)
        plugin = plugin_sources.get(source, {}) if plugin_id else {}
        return {
            "id": source,
            "name": plugin.get("name") or _STOREFRONT_NAMES.get(source, source),
            "status": "pending",
            "installed": False,
            "last_scan": datetime.now().isoformat(timespec="seconds"),
            "error": "",
            "games": 0,
        }

    summary = []
    pending = [pending_status(source) for source in requested]
    _write_storefront_status(pending)
    for index, source in enumerate(requested):
        if cancel_event and cancel_event.is_set():
            break
        plugin_id = plugin_storefront_id(source)
        status = pending[index]
        def persist(status=status, remaining=pending[index + 1:]):
            current = summary if status in summary else summary + [status]
            _write_storefront_status(current + remaining)
        present = _storefront_source_present(source, settings, plugin_sources=plugin_sources)
        status["installed"] = present
        library_has_source = any(
            (isinstance(game, dict) and (
                (source == "steam" and game.get("steam_app_id"))
                or (source == "heroic" and game.get("heroic_app_id"))
                or (source == "lutris" and game.get("lutris_id"))
                or (source == "gameyfin" and game.get("gameyfin_id"))
                or (plugin_id and (
                    game.get("plugin_source") == plugin_id
                    or str(game.get("game_id") or "").startswith(f"plugin:{plugin_id}:")
                ))
            ))
            for game in state.get("games", [])
        )
        if not present and not library_has_source:
            status["status"] = "skipped"
            summary.append(status)
            persist()
            continue
        status["status"] = "running"
        persist()
        try:
            payload = _call_with_timeout(
                _storefront_catalog_job,
                (source, settings, include_uninstalled, plugins_dir),
                timeout=timeout,
            )
        except TimeoutError as error:
            status.update({"status": "timeout", "error": str(error)})
            summary.append(status)
            persist()
            continue
        if payload.get("error"):
            status.update({"status": "error", "error": str(payload["error"])[:500]})
            summary.append(status)
            persist()
            continue
        if plugin_id:
            imported = payload.get("games") or []
            if not include_uninstalled:
                imported = [game for game in imported if game.get("store_installed") is not False]
            candidates = [game for game in imported if isinstance(game, dict)]
        else:
            entries = payload.get("entries") or []
            if not include_uninstalled:
                entries = [entry for entry in entries if entry.get("installed")]
            candidates = []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                converted = catalog_entries_to_games([entry])
                if not converted:
                    continue
                candidates.append(converted[0])
        update_map = {}
        for game in candidates:
            key = _source_game_identity(source, game)
            if key is not None:
                update_map[key] = game
        changed = 0

        def mutate(current, source=source, update_map=update_map):
            nonlocal changed
            for game in current.get("games", []):
                if not isinstance(game, dict):
                    continue
                key = _source_game_identity(source, game)
                fresh = update_map.get(key) if key is not None else None
                if not fresh:
                    continue
                for field in ("store_installed", "install_dir", "path", "launch", "install_uri", "repair_uri"):
                    if field in fresh:
                        game[field] = fresh[field]
                changed += 1

        try:
            update_state(mutate)
        except Exception as error:  # noqa: BLE001 - reported, never swallowed
            # Reporting "ok" while the write failed told the UI the library was
            # refreshed when nothing had been persisted.
            status.update({"status": "error", "error": str(error), "games": 0})
        else:
            status.update({"status": "ok" if changed else "skipped", "games": changed})
        summary.append(status)
        persist()
    _write_storefront_status(summary)
    return {"sources": summary, "checked": len(summary)}


def auto_import_excluded_platforms(settings):
    values = settings.get("auto_import_excluded_platforms", [])
    return {str(value).strip().casefold() for value in values if str(value).strip()} if isinstance(values, list) else set()


def sync_cloud():
    state = load_state()
    folder = state.get("settings", {}).get("cloud_folder", "")
    if not folder:
        raise ValueError("Configure a mounted cloud sync folder first.")
    working_state = copy.deepcopy(state)
    result = sync_statistics(working_state, folder)

    def mutate(current):
        source_by_id = {str(game.get("game_id")): game for game in working_state.get("games", [])}
        for game in current.get("games", []):
            source = source_by_id.get(str(game.get("game_id")))
            if not source:
                continue
            # Merge against `current`, not against the snapshot taken before the
            # network read. A file sync over a network folder takes seconds to
            # minutes; a finish_session increment landing in that window was
            # overwritten by the stale value here, and the playtime was lost.
            #
            # The merge is monotonic -- counters take the max, last_played takes
            # the newer, progress/rating/favorite fill only when empty -- so it
            # is safe to re-apply here: `source` already holds
            # max(snapshot, cloud), and `current` is never below the snapshot, so
            # the result is max(current, cloud). A session played during the sync
            # now wins instead of being discarded.
            apply_synced_stats(game, source)
        current.setdefault("settings", {})["last_cloud_sync"] = result["synced_at"]

    update_state(mutate)
    return result
