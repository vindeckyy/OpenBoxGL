"""Setup preview scan, classification, retention, and commit helpers."""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from api_errors import (
    BadRequest,
    PreviewEntryLimitExceeded,
    PreviewExpired,
    PreviewLibraryChanged,
    PreviewLimitExceeded,
    PreviewNotFound,
    PreviewStale,
    UnresolvedCandidates,
)
from backend_io import atomic_write_text
from openbox import EXTENSIONS, PLATFORM_BY_EXTENSION, load_state
from pkg.platform_compat import flatpak_app_installed
from pkg.parity.parity_emulator_defs import (
    _registry,
    adapter_executable,
    detect_adapter_prefix,
    find_adapter,
    platform_options_for_extension,
)
from pkg.parity.parity_identity import (
    cross_source_identity,
    normalize_path_identity,
    source_family,
    source_identities,
)
from pkg.parity.parity_import import generated_m3u_dir, import_multi_platform
from pkg.parity import parity_rom_detect as _rom_detect
from pkg.parity.parity_import_policy import add_exclusion, exclusion_set, is_excluded
from pkg.platform_compat import contained_path, resolve_native_executable, safe_identifier
from pkg.state.imports import _index_existing_games, _merge_imported_game
from pkg.state.operations import ACTIVE_STATES, get_operation_service
from state_store import JsonStateStore

MAX_PREVIEWS = 10
PREVIEW_TTL_HOURS = 24
MAX_ENTRIES = 100_000
MAX_DECISION_BATCH = 200
DEFAULT_ITEMS_LIMIT = 50
MAX_ITEMS_LIMIT = 200

SETUP_JOB_TYPES = frozenset({"setup.scan", "setup.revalidate", "setup.commit"})


def _data_path(data_dir: Path | None = None) -> Path:
    if data_dir is not None:
        # A suffix, not `is_dir()`: a directory that does not exist yet (a fresh
        # profile, or a test's temp dir) is still a directory, and calling it a
        # file put `previews/` in its *parent*, outside `data_dir`.
        return data_dir if data_dir.suffix == ".json" else data_dir / "library.json"
    from openbox import DATA

    return DATA


def previews_dir(data_dir: Path | None = None) -> Path:
    return _data_path(data_dir).parent / "previews"


def preview_path(preview_id: str, data_dir: Path | None = None) -> Path:
    """Resolve a preview id to its file, refusing anything that is not one component.

    ``preview_id`` is minted server-side but supplied by the client on every
    read and write, so it is request input. Joining it unchecked let
    ``../../../../home/user/.config/.../settings`` select any ``*.json`` on the
    filesystem: the read path parses the result as JSON, so ``settings.json``
    -- which holds provider credentials -- was reachable.
    """
    name = safe_identifier(preview_id, field="preview_id")
    return contained_path(previews_dir(data_dir), f"{name}.json")


def library_signature(data_path: Path | None = None) -> str:
    store = JsonStateStore(data_path or _data_path())
    signature = store.signature()
    if signature is None:
        return "missing"
    return ":".join(str(part) for part in signature)


def file_fingerprint(path: str | Path) -> str:
    target = Path(path)
    try:
        stat = target.stat()
        resolved = str(target.resolve())
    except OSError:
        return f"missing:{path}"
    return f"{resolved}:{stat.st_size}:{stat.st_mtime_ns}"


def folder_fingerprint(path: str | Path) -> str:
    target = Path(path).expanduser()
    if not target.is_dir():
        return f"missing:{path}"
    digest = hashlib.sha256()
    digest.update(str(target.resolve()).encode())
    try:
        stat = target.stat()
        digest.update(f"{stat.st_size}:{stat.st_mtime_ns}".encode())
    except OSError:
        pass
    return digest.hexdigest()


def folder_contents_fingerprint(folder: str | Path, games: list[dict]) -> str:
    """Fingerprint a folder source by the files it actually contains.

    ``folder_fingerprint`` hashes the directory's own ``stat``, which only changes
    when an entry is added or removed at the top level: a ROM added to
    ``roms/snes/`` left the preview looking unchanged and revalidation passed it
    (PP-245). The discovered games and their discs are folded in, so the same
    walk that produced them also decides the fingerprint.
    """
    digest = hashlib.sha256()
    digest.update(folder_fingerprint(folder).encode())
    entries = []
    for game in games:
        if not isinstance(game, dict):
            continue
        entries.append(str(game.get("path") or ""))
        for disc in game.get("discs") or []:
            entries.append(str(disc))
    for path in sorted(entries):
        digest.update(file_fingerprint(path).encode())
    return digest.hexdigest()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _expires_at(hours: int = PREVIEW_TTL_HOURS) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def _is_expired(expires_at: str) -> bool:
    if not expires_at:
        return False
    try:
        parsed = datetime.fromisoformat(expires_at)
    except (TypeError, ValueError):
        return False
    now = datetime.now() if parsed.tzinfo is None else datetime.now(timezone.utc)
    return parsed < now


def _candidate_id(source_type: str, source_id: str, identity: str, path: str | None = None) -> str:
    payload = f"{source_type}|{source_id}|{identity}|{path or ''}"
    return hashlib.sha256(payload.encode()).hexdigest()[:24]


def _identity_for_game(game: dict) -> str:
    identities = source_identities(game)
    if identities:
        return identities[0]
    if game.get("scummvm_id"):
        return f"scummvm:{game['scummvm_id']}"
    if game.get("path"):
        return f"path:{normalize_path_identity(game['path'])}"
    return f"name:{game.get('name', '')}:{game.get('platform', '')}"


def _adapter_choice(adapter: dict) -> dict:
    return {
        "adapter_id": adapter["adapter_id"],
        "emulator_id": adapter["emulator_id"],
        "label": adapter["label"],
        "recommended": bool(adapter.get("recommended")),
        "flatpak_app_id": adapter.get("flatpak_app_id"),
    }


def emulator_choices_for_platform(platform: str | None) -> list[dict]:
    if not platform:
        return []
    choices = []
    for adapter in _registry()["by_platform"].get(platform, []):
        choices.append(_adapter_choice(adapter))
    return choices


def _flatpak_installed(app_id: str, which=None) -> bool:
    which = which or shutil.which
    flatpak = which("flatpak")
    if not flatpak or not app_id:
        return False
    return flatpak_app_installed(app_id, flatpak=flatpak)


def _adapter_installed(adapter: dict | None, which=None) -> bool:
    if not adapter:
        return False
    which = which or shutil.which
    if detect_adapter_prefix(adapter, which=which):
        # `adapter_executable` is the binary for *this* host: the defs carry
        # `native_exe_windows` (`pcsx2-qt.exe`) and `native_exe_macos`
        # (`DuckStation.app`), so the Linux name never resolved on those platforms
        # and every installed Windows/macOS emulator was reported as a warning.
        native = adapter_executable(adapter) or ""
        if native and resolve_native_executable(native, which=which):
            return True
        for pattern in adapter.get("executable_patterns", []):
            if which(pattern):
                return True
        flatpak_id = adapter.get("flatpak_app_id") or ""
        if flatpak_id and _flatpak_installed(flatpak_id, which=which):
            return True
    return False


def classify_emulator_readiness(game: dict, *, which=None) -> str:
    which = which or shutil.which
    platform = str(game.get("platform") or "")
    custom_launch = str(game.get("launch") or "").strip()
    adapter_id = str(game.get("emulator_adapter_id") or "").strip()
    emulator_id = str(game.get("emulator_id") or "").strip()
    path = str(game.get("path") or "")
    adapter = find_adapter(adapter_id, emulator_id) if (adapter_id or emulator_id) else None
    if custom_launch and not adapter_id:
        return "unknown"
    if not adapter and not custom_launch:
        suffix = Path(path).suffix.lower() if path else ""
        if suffix in {".exe", ".sh", ".appimage"} and Path(path).is_file():
            return "ready"
        platform_adapters = _registry()["by_platform"].get(platform, [])
        if not platform_adapters:
            return "unknown"
        return "blocked"
    if adapter:
        if _adapter_installed(adapter, which=which):
            return "ready"
        return "warning"
    return "unknown"


def _game_has_media(game: dict) -> bool:
    """True when the game has at least one on-disk media asset.

    The library schema stores art under ``cover`` (single path) and
    ``screenshots`` (list of paths) — not LaunchBox-style ``box_front``.
    """
    if not isinstance(game, dict):
        return False
    cover = str(game.get("cover") or "").strip()
    if cover and Path(cover).is_file():
        return True
    shots = game.get("screenshots")
    if isinstance(shots, str):
        shots = [shots]
    if isinstance(shots, list):
        return any(Path(str(path)).is_file() for path in shots if str(path or "").strip())
    return False


def compute_summary(*, state: dict | None = None, which=None) -> dict:
    state = state or load_state()
    games = state.get("games", [])
    readiness = {"ready": 0, "warning": 0, "blocked": 0, "unknown": 0}
    missing_paths = 0
    duplicate_count = 0
    seen_paths: set[str] = set()
    for game in games:
        bucket = classify_emulator_readiness(game, which=which)
        readiness[bucket] = readiness.get(bucket, 0) + 1
        path = str(game.get("path") or "")
        if path and not Path(path).exists():
            missing_paths += 1
        norm = normalize_path_identity(path) if path else ""
        if norm:
            if norm in seen_paths:
                duplicate_count += 1
            seen_paths.add(norm)
    matched = sum(bool(game.get("launchbox_db_id")) for game in games)
    media_gaps = sum(1 for game in games if not _game_has_media(game))
    active_operations = sum(
        1
        for doc in get_operation_service().list_jobs(limit=MAX_PREVIEWS * 10).get("jobs", [])
        if doc.get("state") in ACTIVE_STATES
    )
    library_count = len(games)
    metadata_match_percent = round((matched / library_count) * 100, 2) if library_count else 0.0
    source_coverage = [
        {"source_id": "library", "label": "Library", "game_count": library_count, "coverage_percent": 100.0 if library_count else 0.0},
    ]
    next_action = _next_action(
        library_count=library_count,
        readiness=readiness,
        metadata_match_percent=metadata_match_percent,
        media_gaps=media_gaps,
        active_operations=active_operations,
    )
    return {
        "library_count": library_count,
        "source_coverage": source_coverage,
        "metadata_match_percent": metadata_match_percent,
        "media_gaps": media_gaps,
        "duplicate_count": duplicate_count,
        "missing_paths": missing_paths,
        "emulator_readiness": readiness,
        "active_operations": active_operations,
        "next_action": next_action,
    }


def _next_action(*, library_count, readiness, metadata_match_percent, media_gaps, active_operations):
    if library_count == 0:
        return {"id": "add_sources", "label": "Add game sources", "step": 2}
    if active_operations:
        return {"id": "health", "label": "Review active operations", "step": 1}
    if readiness.get("blocked", 0) or readiness.get("warning", 0):
        return {"id": "fix_launch", "label": "Fix launch readiness", "step": 5}
    if metadata_match_percent < 100:
        return {"id": "review_metadata", "label": "Review metadata matches", "step": 8}
    if media_gaps:
        return {"id": "download_media", "label": "Download missing media", "step": 8}
    return {"id": "none", "label": "Setup complete", "step": 8}


def _preview_job_pinned(preview: dict) -> bool:
    job_id = str(preview.get("job_id") or "").strip()
    if not job_id:
        return False
    operation = get_operation_service().get(job_id)
    if not operation:
        return False
    if operation.get("type") not in SETUP_JOB_TYPES:
        return False
    return operation.get("state") in ACTIVE_STATES


def _list_preview_records(data_dir: Path | None = None) -> list[dict]:
    directory = previews_dir(data_dir)
    if not directory.is_dir():
        return []
    records = []
    for path in directory.glob("*.json"):
        if path.name == "index.json":
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        payload["_path"] = path
        records.append(payload)
    return records


def _enforce_preview_cap(*, exclude_preview_id: str | None = None, data_dir: Path | None = None) -> None:
    records = []
    for preview in _list_preview_records(data_dir):
        preview_id = str(preview.get("preview_id") or preview["_path"].stem)
        if preview_id == exclude_preview_id:
            continue
        if _preview_job_pinned(preview):
            continue
        if _is_expired(str(preview.get("expires_at") or "")):
            continue
        records.append(preview)
    if len(records) >= MAX_PREVIEWS:
        raise PreviewLimitExceeded(
            f"At most {MAX_PREVIEWS} active previews are allowed.",
            code="PREVIEW_LIMIT_EXCEEDED",
        )


def load_preview(preview_id: str, *, data_dir: Path | None = None, allow_expired: bool = False) -> dict:
    preview_id = str(preview_id or "").strip()
    if not preview_id:
        raise PreviewNotFound("preview_id is required.")
    path = preview_path(preview_id, data_dir)
    if not path.is_file():
        raise PreviewNotFound("Preview not found.")
    try:
        preview = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise PreviewNotFound("Preview not found.") from None
    if not allow_expired and _is_expired(str(preview.get("expires_at") or "")) and not _preview_job_pinned(preview):
        raise PreviewExpired("Preview has expired.")
    return preview


def save_preview(preview: dict, *, data_dir: Path | None = None) -> None:
    preview_id = str(preview["preview_id"])
    path = preview_path(preview_id, data_dir)
    atomic_write_text(path, json.dumps(preview, ensure_ascii=False))


def attach_preview_job_id(preview_id: str, job_id: str, pending_state: str, *, data_dir: Path | None = None) -> dict:
    """Persist `job_id` onto a preview without clobbering the scan worker's work.

    The scan/revalidate worker loads, mutates, and saves the same document, so
    re-saving a snapshot taken before `JOB_MANAGER.submit` could revert a finished
    `ready` document — items, counts, revision, and state — whenever the worker won
    the race. Editing a freshly loaded copy and refusing to downgrade a finished
    state keeps both writers convergent (RH-19).
    """
    preview = load_preview(preview_id, data_dir=data_dir, allow_expired=True)
    preview["job_id"] = job_id
    if preview.get("state") not in {"ready", "error"}:
        preview["state"] = pending_state
    save_preview(preview, data_dir=data_dir)
    return preview


def _human_preview_message(preview: dict) -> str:
    counts = preview.get("counts") or {}
    scanned = int(preview.get("scanned_entries") or 0)
    total = scanned or sum(int(v or 0) for v in counts.values() if isinstance(v, int))
    # Pending picks: ambiguities and unsupported need explicit user decision
    pending = int(counts.get("ambiguities") or 0) + int(counts.get("unsupported") or 0)
    # Fallback to legacy keys for backwards compat
    if not pending:
        pending = int(counts.get("pending") or counts.get("needs_review") or 0)
    if pending:
        return f"Found {total} games — {pending} need your pick"
    if total:
        return f"Found {total} games — review and commit"
    return "Preview ready — review items and commit"


def preview_document(preview: dict) -> dict:
    doc = {
        "preview_id": preview["preview_id"],
        "revision": int(preview.get("revision") or 1),
        "expires_at": preview.get("expires_at"),
        "state": preview.get("state", "ready"),
        "scanned_entries": int(preview.get("scanned_entries") or 0),
        "counts": dict(preview.get("counts") or {}),
        "library_signature": preview.get("library_signature"),
        "job_id": preview.get("job_id"),
        "sources": list(preview.get("sources") or []),
        "options": dict(preview.get("options") or {}),
        "message": _human_preview_message(preview),
    }
    if preview.get("revalidated"):
        doc["revalidated"] = True
    return doc


def _encode_cursor(preview_id: str, revision: int, offset: int) -> str:
    raw = json.dumps({"preview_id": preview_id, "revision": revision, "offset": offset}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str, *, preview_id: str, revision: int) -> int:
    if not cursor:
        return 0
    padding = "=" * (-len(cursor) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor + padding).decode())
    except (ValueError, json.JSONDecodeError) as error:
        raise PreviewStale("Cursor is invalid or stale.") from error
    # Valid base64 JSON is not necessarily a cursor: `MTIz` decodes to `123`, and
    # `.get` on that raised AttributeError (a 500) instead of a stale cursor.
    if not isinstance(payload, dict):
        raise PreviewStale("Cursor is invalid or stale.")
    try:
        payload_revision = int(payload.get("revision") or 0)
        payload_offset = int(payload.get("offset") or 0)
    except (TypeError, ValueError) as error:
        raise PreviewStale("Cursor is invalid or stale.") from error
    if payload.get("preview_id") != preview_id or payload_revision != revision:
        raise PreviewStale("Cursor is bound to a different preview revision.")
    return max(0, payload_offset)


def list_preview_items(
    preview_id: str,
    *,
    cursor: str | None = None,
    limit: int = DEFAULT_ITEMS_LIMIT,
    data_dir: Path | None = None,
) -> dict:
    preview = load_preview(preview_id, data_dir=data_dir)
    revision = int(preview.get("revision") or 1)
    limit = max(1, min(int(limit or DEFAULT_ITEMS_LIMIT), MAX_ITEMS_LIMIT))
    offset = _decode_cursor(cursor or "", preview_id=preview_id, revision=revision)
    items = list(preview.get("items") or [])
    page = items[offset : offset + limit]
    next_offset = offset + len(page)
    next_cursor = _encode_cursor(preview_id, revision, next_offset) if next_offset < len(items) else None
    return {
        "preview_id": preview_id,
        "revision": revision,
        "cursor": cursor,
        "next_cursor": next_cursor,
        "items": [_public_item(item) for item in page],
    }


def _public_item(item: dict) -> dict:
    return {
        "candidate_id": item["candidate_id"],
        "group": item["group"],
        "source": dict(item.get("source") or {}),
        "detected_title": item.get("detected_title", ""),
        "detected_platform": item.get("detected_platform"),
        "intended_action": item.get("intended_action", "review"),
        "existing_game_target": item.get("existing_game_target"),
        "warnings": list(item.get("warnings") or []),
        "emulator_choices": list(item.get("emulator_choices") or []),
        "platform_options": list(item.get("platform_options") or []),
        "selected_emulator_id": item.get("selected_emulator_id"),
        "selected_adapter_id": item.get("selected_adapter_id"),
        "launch_setup": item.get("launch_setup"),
        "merge_diff": item.get("merge_diff"),
    }


def _scan_folder_source(source: dict, options: dict | None = None) -> tuple[list[dict], str]:
    options = options or {}
    folder = str(source.get("path") or "").strip()
    if not folder:
        raise BadRequest("Folder path is required for folder sources.")
    inspect_archives = bool(source.get("inspect_archives", options.get("inspect_archives", True)))
    # `static/setup.js` asks "Scan subfolders recursively? Yes / Top level only"
    # and sends the answer; ignoring it scanned recursively either way.
    games = import_multi_platform(
        folder, EXTENSIONS, PLATFORM_BY_EXTENSION, write_m3u=False,
        recursive=bool(source.get("recursive", True)),
        inspect_archives=inspect_archives,
    )
    fingerprint = folder_contents_fingerprint(folder, games)
    label = source.get("id") or Path(folder).name
    wrapped = []
    for game in games:
        game = dict(game)
        game["_source"] = {
            "type": "folder",
            "id": str(source.get("id") or label),
            "label": str(label),
            "path": folder,
        }
        wrapped.append(game)
    return wrapped, fingerprint


def _scan_files_source(source: dict, options: dict | None = None) -> tuple[list[dict], str]:
    options = options or {}
    paths = source.get("paths") or []
    if not isinstance(paths, list) or not paths:
        raise BadRequest("paths are required for files sources.")
    inspect_archives = bool(source.get("inspect_archives", options.get("inspect_archives", True)))
    games = []
    digest = hashlib.sha256()
    for raw in paths:
        path = Path(str(raw)).expanduser()
        digest.update(file_fingerprint(path).encode())
        if not path.is_file():
            continue
        from pkg.parity.parity_emulator_defs import match_extension, stem_for_extension

        matched_ext = match_extension(path.name, PLATFORM_BY_EXTENSION)
        platform = PLATFORM_BY_EXTENSION.get(matched_ext, "Imported") if matched_ext else "Imported"
        extra = {}
        if _rom_detect.is_ambiguous_suffix(path.name) or _rom_detect.is_archive_suffix(path.name):
            found = _rom_detect.detect_rom_platform(
                path, PLATFORM_BY_EXTENSION, inspect_archives=inspect_archives
            )
            if found.get("platform"):
                platform = found["platform"]
            if found.get("extract_archive") and found.get("archive_member"):
                extra["archive_member"] = found["archive_member"]
                extra["extract_archive"] = True
                if not found.get("platform"):
                    member_ext = match_extension(found["archive_member"], PLATFORM_BY_EXTENSION)
                    platform = PLATFORM_BY_EXTENSION.get(member_ext, "Disc image") if member_ext else "Disc image"
        games.append(
            {
                "name": stem_for_extension(path.name, matched_ext) if matched_ext else path.stem,
                "platform": platform,
                "genre": "",
                "path": str(path),
                "discs": [],
                **extra,
                "_source": {
                    "type": "files",
                    "id": str(source.get("id") or path.name),
                    "label": path.name,
                    "path": str(path),
                },
            }
        )
    return games, digest.hexdigest()


def _scan_list_source(source: dict, importer, *, source_type: str, label: str) -> tuple[list[dict], str]:
    games = importer()
    digest = hashlib.sha256()
    wrapped = []
    for game in games:
        game = dict(game)
        digest.update(_identity_for_game(game).encode())
        game["_source"] = {
            "type": source_type,
            "id": str(source.get("id") or _identity_for_game(game)),
            "label": label,
            "path": game.get("path"),
        }
        wrapped.append(game)
    return wrapped, digest.hexdigest()


def scan_sources(sources: list[dict], options: dict | None = None) -> tuple[list[dict], dict[str, str]]:
    options = options or {}
    scanned: list[dict] = []
    fingerprints: dict[str, str] = {}
    for index, source in enumerate(sources):
        if not isinstance(source, dict):
            raise BadRequest(f"Source {index} must be an object.")
        source_type = str(source.get("type") or "").strip()
        key = f"{index}:{source_type}:{source.get('id') or source.get('path') or ''}"
        if source_type == "folder":
            games, fingerprint = _scan_folder_source(source, options)
        elif source_type == "files":
            games, fingerprint = _scan_files_source(source, options)
        elif source_type == "steam":
            from importers import import_steam

            games, fingerprint = _scan_list_source(source, import_steam, source_type="steam", label="Steam")
        elif source_type == "heroic":
            from importers import import_heroic

            games, fingerprint = _scan_list_source(source, import_heroic, source_type="heroic", label="Heroic")
        elif source_type == "lutris":
            from importers import import_lutris

            games, fingerprint = _scan_list_source(source, import_lutris, source_type="lutris", label="Lutris")
        elif source_type == "faugus":
            from pkg.parity.parity_faugus import scan_faugus_games

            games, fingerprint = _scan_list_source(source, scan_faugus_games, source_type="faugus", label="Faugus")
        elif source_type == "scummvm":
            from pkg.parity.parity_import import import_scummvm

            # `static/setup.js` prompts for a custom folder for these three, and
            # the answer was dropped: the scan always used the default home.
            custom = str(source.get("path") or "").strip()
            games, fingerprint = _scan_list_source(
                source,
                lambda custom=custom: import_scummvm(path=custom) if custom else import_scummvm(),
                source_type="scummvm",
                label="ScummVM",
            )
        elif source_type == "rpcs3":
            from pkg.parity.parity_import import import_rpcs3_hdd

            custom = str(source.get("path") or "").strip()
            games, fingerprint = _scan_list_source(
                source,
                lambda custom=custom: import_rpcs3_hdd(path=custom) if custom else import_rpcs3_hdd(),
                source_type="rpcs3",
                label="RPCS3",
            )
        elif source_type == "vita3k":
            from pkg.parity.parity_import import import_vita3k

            custom = str(source.get("path") or "").strip()
            games, fingerprint = _scan_list_source(
                source,
                lambda custom=custom: import_vita3k(path=custom) if custom else import_vita3k(),
                source_type="vita3k",
                label="Vita3K",
            )
        elif source_type == "xbox360":
            from pkg.parity.parity_premium import import_xbox360_folder

            folder = str(source.get("path") or "").strip()
            if not folder:
                raise BadRequest("path is required for xbox360 sources.")
            games = import_xbox360_folder(folder)
            fingerprint = folder_contents_fingerprint(folder, games)
            for game in games:
                game = dict(game)
                game["_source"] = {
                    "type": "xbox360",
                    "id": str(source.get("id") or folder),
                    "label": "Xbox 360",
                    "path": folder,
                }
                scanned.append(game)
            fingerprints[key] = fingerprint
            continue
        elif source_type == "arcade":
            from arcade import import_arcade

            folder = str(source.get("path") or "").strip()
            dat_path = str(source.get("dat_path") or "").strip()
            set_type = str(source.get("set_type") or "split")
            adapter_id = str(source.get("adapter_id") or source.get("emulator_id") or "mame")
            if not folder:
                raise BadRequest("path is required for arcade sources.")
            games = import_arcade(folder, dat_path or None, adapter_id, set_type)
            fingerprint = folder_contents_fingerprint(folder, games)
            for game in games:
                game = dict(game)
                game["_source"] = {
                    "type": "arcade",
                    "id": str(source.get("id") or folder),
                    "label": "Arcade",
                    "path": folder,
                }
                scanned.append(game)
            fingerprints[key] = fingerprint
            continue
        elif source_type in {"steam", "heroic", "lutris", "gameyfin"}:
            from pkg.parity.parity_storefront import catalog_entries_to_games, storefront_catalog

            settings = load_state().get("settings", {})
            catalog = storefront_catalog(source_type, settings=settings)
            include_uninstalled = bool(
                source.get("include_uninstalled") or options.get("include_owned_uninstalled")
            )
            if include_uninstalled:
                games = catalog_entries_to_games(catalog)
            else:
                games = catalog_entries_to_games(catalog, installed_only=True)
            digest = hashlib.sha256(json.dumps(catalog, sort_keys=True, default=str).encode()).hexdigest()
            for game in games:
                game = dict(game)
                game["_source"] = {
                    "type": source_type,
                    "id": str(
                        game.get("steam_app_id")
                        or game.get("heroic_app_id")
                        or game.get("lutris_id")
                        or game.get("gameyfin_id")
                        or game.get("name")
                        or ""
                    ),
                    "label": source_type.title(),
                    "path": game.get("path"),
                }
                scanned.append(game)
            fingerprints[key] = digest
            continue
        else:
            raise BadRequest(f"Unsupported source type: {source_type}")
        scanned.extend(games)
        fingerprints[key] = fingerprint
    return scanned, fingerprints


# Platforms the scanner assigns from a file's extension alone, so they are guesses.
_GUESSED_DISC_PLATFORMS = {"Disc image", "Imported"}


def _missing_by_basename(games: list[dict]) -> dict[str, list[dict]]:
    """Existing library games whose local path is missing on disk, keyed by casefolded basename."""
    missing: dict[str, list[dict]] = {}
    for existing in games:
        raw_path = str(existing.get("path") or "").strip()
        if not raw_path or "://" in raw_path:
            continue
        try:
            exists = Path(raw_path).exists()
        except OSError:
            exists = False
        if exists:
            continue
        name = Path(raw_path).name.casefold()
        if name:
            missing.setdefault(name, []).append(existing)
    return missing


def classify_candidates(raw_games: list[dict], *, state: dict | None = None) -> list[dict]:
    state = state or load_state()
    # The candidates are *not* pre-filtered with `filter_imported`: that removed the
    # blocked games before the `"exclusions"` branch below could see them, so the group
    # and its count were always empty. `commit_preview` still skips
    # `intended_action == "exclude"`.
    existing_games = state.get("games", [])
    exact, cross = _index_existing_games(existing_games)
    missing_by_name = _missing_by_basename(existing_games)
    blocked = exclusion_set(state)
    items = []
    for game in raw_games:
        if len(items) >= MAX_ENTRIES:
            raise PreviewEntryLimitExceeded(
                f"Preview cannot exceed {MAX_ENTRIES} entries.",
                code="PREVIEW_ENTRY_LIMIT_EXCEEDED",
            )
        source = dict(game.pop("_source", {}))
        identity = _identity_for_game(game)
        candidate_id = _candidate_id(source.get("type", ""), str(source.get("id") or ""), identity, game.get("path"))
        platform = game.get("platform")
        raw_path = str(game.get("path") or "")
        archive_member = str(game.get("archive_member") or "")
        ext_target = archive_member or raw_path
        # A disc extension several systems share is never guessed: the user picks the platform.
        # Only a guessed or missing platform is replaced; one resolved by header/folder/serial
        # detection (issue #101) or named by a source is kept.
        options = platform_options_for_extension(Path(ext_target).suffix)
        if options and (not platform or platform in _GUESSED_DISC_PLATFORMS or platform in options):
            detected = ""
            if raw_path and "://" not in raw_path:
                try:
                    found = _rom_detect.detect_rom_platform(
                        raw_path,
                        PLATFORM_BY_EXTENSION,
                        inspect_archives=bool(archive_member),
                    )
                    detected = found.get("platform") or ""
                except (OSError, ValueError):
                    detected = ""
            if detected:
                platform = detected
                options = []
            else:
                platform = ""
        else:
            options = []
        choices = emulator_choices_for_platform(platform)
        warnings = []
        group = "additions"
        intended_action = "import"
        existing_target = None
        merge_diff = None
        source_keys = source_identities(game)
        target = next((exact[key] for key in source_keys if key in exact), None)
        title_identity = cross_source_identity(game)
        if target is None and title_identity and title_identity in cross:
            # A title match across *different* stores is a real alternate copy. On
            # the same store it is a different game (Steam `Prey` 2006 vs 2017), so
            # merging would destroy one of them -- `pkg/state/imports.py` checks
            # `source_family` for exactly this reason.
            candidate_target = cross[title_identity]
            if source_family(candidate_target) != source_family(game):
                target = candidate_target
        if (
            target is None
            and raw_path
            and "://" not in raw_path
            and source.get("type", "") in {"", "folder", "files"}
        ):
            # A new path whose basename uniquely matches a missing library game
            # is a moved file to relink, not a brand-new addition (issue #101).
            matches = missing_by_name.get(Path(raw_path).name.casefold(), [])
            if len(matches) == 1:
                target = matches[0]
        # The same predicate `filter_imported` uses: comparing a raw key against the
        # case-folded exclusion set meant a Heroic exclusion with an upper-case store
        # label never matched.
        if is_excluded(game, blocked):
            group = "exclusions"
            intended_action = "exclude"
        elif target is not None:
            if normalize_path_identity(str(target.get("path") or "")) == normalize_path_identity(str(game.get("path") or "")):
                group = "duplicates"
                intended_action = "skip"
            else:
                group = "merges"
                intended_action = "merge"
                existing_target = {
                    "game_id": str(target.get("game_id") or ""),
                    "title": str(target.get("name") or ""),
                    "platform": target.get("platform"),
                }
                merge_diff = _merge_diff(target, game)
        elif not platform:
            group = "ambiguities"
            intended_action = "review"
            message = "This file type belongs to several systems. Choose one." if options else "Platform could not be determined."
            warnings.append({"code": "AMBIGUOUS_PLATFORM", "message": message})
        elif not choices and not str(game.get("launch") or "").strip():
            group = "unsupported"
            intended_action = "review"
            warnings.append({"code": "UNSUPPORTED", "message": "No registry adapters for platform."})
        items.append(
            {
                "candidate_id": candidate_id,
                "group": group,
                "source": source,
                "detected_title": str(game.get("name") or ""),
                "detected_platform": platform,
                "platform_options": options,
                "intended_action": intended_action,
                "existing_game_target": existing_target,
                "warnings": warnings,
                "emulator_choices": choices,
                "selected_emulator_id": None,
                "selected_adapter_id": None,
                "launch_setup": None,
                "merge_diff": merge_diff,
                "_game": game,
                "_identity": identity,
            }
        )
    return items


def _merge_diff(target: dict, proposed: dict) -> list[dict]:
    fields = ("name", "platform", "path", "genre", "launch")
    diff = []
    for field in fields:
        current = target.get("name" if field == "name" else field)
        value = proposed.get("name" if field == "name" else field)
        if field == "name":
            current = target.get("name")
            value = proposed.get("name")
        if current == value or value in (None, ""):
            continue
        effect = "fill" if not current else "replace"
        if current and value and field != "launch":
            effect = "fill"
        diff.append({"field": field, "current": current, "proposed": value, "effect": effect})
    return diff or [{"field": "path", "current": target.get("path"), "proposed": proposed.get("path"), "effect": "fill"}]


def _count_groups(items: list[dict]) -> dict[str, int]:
    counts = {
        "additions": 0,
        "merges": 0,
        "duplicates": 0,
        "ambiguities": 0,
        "exclusions": 0,
        "unsupported": 0,
        "errors": 0,
    }
    for item in items:
        group = str(item.get("group") or "errors")
        counts[group] = counts.get(group, 0) + 1
    return counts


def create_preview_record(
    *,
    sources: list[dict],
    options: dict,
    source_fingerprints: dict[str, str] | None = None,
    items: list[dict] | None = None,
    data_dir: Path | None = None,
) -> dict:
    preview_id = uuid.uuid4().hex
    _enforce_preview_cap(data_dir=data_dir)
    preview = {
        "preview_id": preview_id,
        "revision": 1,
        "expires_at": _expires_at(),
        "state": "ready",
        "scanned_entries": len(items or []),
        "counts": _count_groups(items or []),
        "library_signature": library_signature(_data_path(data_dir)),
        "job_id": None,
        "sources": [
            {
                "type": str(source.get("type") or ""),
                "id": str(source.get("id") or source.get("path") or ""),
                "label": str(source.get("label") or source.get("type") or ""),
                "path": source.get("path"),
                **{
                    k: source[k]
                    for k in ("recursive", "inspect_archives", "paths", "dat_path", "set_type", "adapter_id", "emulator_id", "include_uninstalled")
                    if k in source
                },
            }
            for source in sources
        ],
        "options": dict(options or {}),
        "source_fingerprints": dict(source_fingerprints or {}),
        "items": items or [],
        "decisions": {},
        "commit_tokens": {},
        "revalidated": False,
    }
    save_preview(preview, data_dir=data_dir)
    return preview


def run_scan_job(preview_id: str, *, data_dir: Path | None = None, cancel_event=None) -> dict:
    preview = load_preview(preview_id, data_dir=data_dir, allow_expired=True)
    preview["state"] = "running"
    save_preview(preview, data_dir=data_dir)
    sources = preview.get("_request_sources") or preview.get("sources") or []
    options = preview.get("options") or {}
    try:
        raw_games, fingerprints = scan_sources(sources, options)
        items = classify_candidates(raw_games)
        preview["source_fingerprints"] = fingerprints
        preview["items"] = items
        preview["scanned_entries"] = len(items)
        preview["counts"] = _count_groups(items)
        preview["library_signature"] = library_signature(_data_path(data_dir))
        preview["state"] = "ready"
        preview.pop("_request_sources", None)
        save_preview(preview, data_dir=data_dir)
        return {"scanned_entries": len(items), "counts": preview["counts"]}
    except Exception as error:
        preview["state"] = "error"
        save_preview(preview, data_dir=data_dir)
        raise error


def apply_decisions(preview_id: str, decisions: list[dict], *, data_dir: Path | None = None) -> dict:
    if len(decisions) > MAX_DECISION_BATCH:
        raise BadRequest(f"At most {MAX_DECISION_BATCH} decisions are allowed per request.")
    preview = load_preview(preview_id, data_dir=data_dir)
    items_by_id = {item["candidate_id"]: item for item in preview.get("items") or []}
    accepted = 0
    for decision in decisions:
        if not isinstance(decision, dict):
            raise BadRequest("Each decision must be an object.")
        candidate_id = str(decision.get("candidate_id") or "").strip()
        item = items_by_id.get(candidate_id)
        if item is None:
            raise BadRequest(f"Unknown candidate_id: {candidate_id}")
        action = str(decision.get("action") or "").strip()
        if action not in {"import", "merge", "skip", "exclude"}:
            raise BadRequest("Invalid decision action.")
        chosen = str(decision.get("platform") or "").strip()
        if chosen:
            if chosen not in (item.get("platform_options") or []):
                raise BadRequest("That platform is not one of the options for this file.")
            item["detected_platform"] = chosen
            item["emulator_choices"] = emulator_choices_for_platform(chosen)
            item["group"] = "additions"
            item["warnings"] = [w for w in item.get("warnings") or [] if w.get("code") != "AMBIGUOUS_PLATFORM"]
        if action == "import" and item.get("platform_options") and not item.get("detected_platform"):
            raise BadRequest("Choose a platform for this file before importing it.")
        item["intended_action"] = action
        if action == "merge":
            merge_target = str(decision.get("merge_target") or "").strip()
            if not merge_target:
                raise BadRequest("merge_target is required for merge decisions.")
            item["existing_game_target"] = item.get("existing_game_target") or {
                "game_id": merge_target,
                "title": "",
                "platform": item.get("detected_platform"),
            }
            item["existing_game_target"]["game_id"] = merge_target
        emulator_id = decision.get("emulator_id")
        adapter_id = decision.get("adapter_id")
        launch_setup = decision.get("launch_setup")
        if launch_setup == "adapter" and (not emulator_id or not adapter_id):
            raise BadRequest("adapter launch_setup requires emulator_id and adapter_id.")
        item["selected_emulator_id"] = emulator_id
        item["selected_adapter_id"] = adapter_id
        item["launch_setup"] = launch_setup
        preview.setdefault("decisions", {})[candidate_id] = dict(decision)
        accepted += 1
    # Resolving an ambiguity moves the item into "additions", so the stored counts
    # have to be recomputed: they stayed non-zero and the UI kept showing
    # "N need your pick" for items the user had just decided.
    preview["counts"] = _count_groups(preview.get("items") or [])
    save_preview(preview, data_dir=data_dir)
    return {"accepted": accepted, "counts": dict(preview["counts"])}


def revalidate_preview_record(preview_id: str, *, data_dir: Path | None = None) -> dict:
    preview = load_preview(preview_id, data_dir=data_dir)
    current_signature = library_signature(_data_path(data_dir))
    if current_signature != preview.get("library_signature"):
        raise PreviewLibraryChanged("Library changed since preview was created.")
    sources = preview.get("sources") or []
    options = preview.get("options") or {}
    _, fingerprints = scan_sources(sources, options)
    if fingerprints != preview.get("source_fingerprints"):
        raise PreviewStale("Source fingerprints changed since preview was created.")
    preview["revalidated"] = True
    save_preview(preview, data_dir=data_dir)
    return preview_document(preview)


def _unresolved_items(preview: dict) -> list[dict]:
    unresolved = []
    for item in preview.get("items") or []:
        if item.get("group") == "ambiguities" and item.get("intended_action") == "review":
            unresolved.append(item)
    return unresolved


def _exclusion_entries(game: dict, source: dict) -> list[tuple[str, str, str]]:
    """The `import_exclusions` entries an excluded candidate should record.

    A preview decision of "exclude" used to be counted and then forgotten, so the
    next scan offered the same game again. Store ids are recorded in the shape
    `exclusion_set` matches; anything else records its source/id pair.
    """
    entries: list[tuple[str, str, str]] = []
    steam_id = str(game.get("steam_app_id") or "").strip()
    if steam_id:
        entries.append(("steam", steam_id, ""))
    heroic_id = str(game.get("heroic_app_id") or "").strip()
    if heroic_id:
        entries.append(("heroic", heroic_id, str(game.get("source") or "")))
    for field, name in (("lutris_id", "lutris"), ("gameyfin_id", "gameyfin"), ("gog_id", "gog"), ("ea_id", "ea"), ("ubisoft_id", "ubisoft")):
        value = str(game.get(field) or "").strip()
        if value:
            entries.append((name, value, ""))
    if not entries:
        rom_name = str(game.get("rom_name") or "").strip()
        src_name = str(game.get("source") or "").strip()
        if rom_name and src_name:
            entries.append((src_name, rom_name, ""))
    if not entries:
        source_key = str(source.get("type") or "").strip().casefold()
        external_id = str(source.get("id") or "").strip() or str(game.get("path") or "").strip()
        if source_key and external_id:
            entries.append((source_key, external_id, ""))
    return entries


def _apply_emulator_choice(item: dict, choice: dict | None) -> None:
    if not choice:
        return
    launch_setup = choice.get("launch_setup")
    item["selected_emulator_id"] = choice.get("emulator_id")
    item["selected_adapter_id"] = choice.get("adapter_id")
    item["launch_setup"] = launch_setup


def commit_preview(
    preview_id: str,
    *,
    revision: int,
    options: dict | None = None,
    emulator_choices: list[dict] | None = None,
    import_batch_id: str | None = None,
    data_dir: Path | None = None,
) -> dict:
    preview = load_preview(preview_id, data_dir=data_dir)
    if int(preview.get("revision") or 0) != int(revision):
        raise PreviewStale("Preview revision is stale.")
    revalidate_preview_record(preview_id, data_dir=data_dir)
    preview = load_preview(preview_id, data_dir=data_dir)
    if _unresolved_items(preview):
        raise UnresolvedCandidates("Unresolved candidates remain in preview.")
    token = f"{preview_id}:{revision}"
    if token in preview.get("commit_tokens", {}):
        return preview["commit_tokens"][token]
    choices_by_id = {
        entry["candidate_id"]: entry
        for entry in (emulator_choices or [])
        if isinstance(entry, dict) and entry.get("candidate_id")
    }
    for item in preview.get("items") or []:
        _apply_emulator_choice(item, choices_by_id.get(item["candidate_id"]) or preview.get("decisions", {}).get(item["candidate_id"]))
    import_batch_id = str(import_batch_id or uuid.uuid4().hex)
    generated_dir = generated_m3u_dir()
    counts = {"added": 0, "merged": 0, "skipped": 0, "excluded": 0, "failed": 0}
    from pkg.parity.parity_import import _disc_base, write_unique_m3u
    from openbox import update_state

    def mutate(state):
        exact, cross = _index_existing_games(state.get("games", []))
        timestamp = datetime.now().isoformat(timespec="seconds")
        for item in preview.get("items") or []:
            action = item.get("intended_action")
            game = dict(item.get("_game") or {})
            if action in {"skip", "exclude"}:
                if action == "exclude":
                    # Counted only, before: the game came back on the next scan.
                    for source_key, external_id, heroic_source in _exclusion_entries(game, item.get("source") or {}):
                        add_exclusion(state, source_key, external_id, heroic_source=heroic_source)
                counts["skipped" if action == "skip" else "excluded"] += 1
                continue
            if action not in {"import", "merge"}:
                counts["failed"] += 1
                continue
            launch_setup = item.get("launch_setup")
            if launch_setup == "adapter":
                if item.get("selected_emulator_id"):
                    game["emulator_id"] = item.get("selected_emulator_id")
                if item.get("selected_adapter_id"):
                    game["emulator_adapter_id"] = item.get("selected_adapter_id")
            elif launch_setup in {"keep_custom", "incomplete"}:
                # Only an explicit choice strips the adapter. `None` means the user
                # left it alone, and the importer's own adapter was being wiped.
                game.pop("emulator_id", None)
                game.pop("emulator_adapter_id", None)
            elif launch_setup == "install_flatpak":
                if item.get("selected_emulator_id"):
                    game["emulator_id"] = item.get("selected_emulator_id")
                if item.get("selected_adapter_id"):
                    game["emulator_adapter_id"] = item.get("selected_adapter_id")
            discs = list(game.get("discs") or [])
            if discs:
                # Named from the disc set, not from "Disc 1": `Path(...).stem` kept
                # "Game (Disc 1)" as the playlist name. The playlist is written
                # here, inside the transaction and before the row is appended, so
                # the library never points at a file from a staging dir that the
                # promote step might fail to move, and `write_unique_m3u` never
                # overwrites an existing playlist or collides with another game in
                # this same commit.
                base = _disc_base(discs[0])
                try:
                    written = write_unique_m3u([Path(d) for d in discs], base, generated_dir)
                except OSError:
                    written = None
                if written is not None:
                    game["path"] = str(written)
            game["import_batch_id"] = import_batch_id
            game["added_at"] = timestamp
            target = None
            if action == "merge":
                game_id = str((item.get("existing_game_target") or {}).get("game_id") or "")
                if game_id:
                    target = next((g for g in state["games"] if str(g.get("game_id")) == game_id), None)
                if target is None:
                    # A merge whose target is gone must not fall through to `add`:
                    # that silently created the duplicate the user asked to avoid.
                    counts["failed"] += 1
                    continue
            if target is not None:
                target_path = str(target.get("path") or "").strip()
                game_path = str(game.get("path") or "").strip()
                relink_local = (
                    bool(target_path)
                    and "://" not in target_path
                    and not Path(target_path).expanduser().exists()
                    and bool(game_path)
                    and "://" not in game_path
                    and Path(game_path).expanduser().exists()
                )
                if relink_local:
                    target["path"] = game_path
                    for extra_key in ("archive_member", "extract_archive"):
                        if extra_key in game:
                            target[extra_key] = game[extra_key]
                    old_plat = str(target.get("platform") or "").strip().casefold()
                    new_plat = str(game.get("platform") or "").strip()
                    new_plat_lower = new_plat.casefold()
                    if (not old_plat or old_plat == "disc image") and new_plat_lower and new_plat_lower != "disc image":
                        target["platform"] = new_plat
                    _merge_imported_game(target, game, add_launcher=False)
                else:
                    _merge_imported_game(target, game, add_launcher=True)
                counts["merged"] += 1
                continue
            source_keys = source_identities(game)
            if any(key in exact for key in source_keys):
                counts["skipped"] += 1
                continue
            state["games"].append(game)
            for key in source_keys:
                exact.setdefault(key, game)
            title_identity = cross_source_identity(game)
            if title_identity:
                cross.setdefault(title_identity, game)
            counts["added"] += 1

    update_state(mutate)
    # Nothing is staged any more: a leftover staging dir from an older version of
    # this function is cleaned up so a failed commit cannot leave one behind.
    shutil.rmtree(generated_dir / ".staging" / preview_id, ignore_errors=True)
    result = {"import_batch_id": import_batch_id, **counts}
    preview.setdefault("commit_tokens", {})[token] = result
    save_preview(preview, data_dir=data_dir)
    return result
