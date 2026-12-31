"""Pure, bounded ES-DE ``gamelist.xml`` import planning.

ES-DE exports are deliberately treated as a source snapshot.  Parsing and
planning are side-effect free; a handler can show the plan and apply it inside
the normal OpenBox state transaction after the source and library digests are
rechecked.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


MAX_XML_BYTES = 32 * 1024 * 1024


class ESDEImportError(ValueError):
    """An ES-DE source cannot be safely interpreted."""


class StaleESDEPlan(ValueError):
    """The source or library changed after a preview was produced."""


def _tag(value: Any) -> str:
    return str(value or "").rsplit("}", 1)[-1].casefold()


def _looks_like_xml(text: str) -> bool:
    """True when *text* is XML markup rather than a filesystem path.

    The BOM has to be skipped with the whitespace: a UTF-8 BOM survives
    ``str.lstrip()``, so ``"\ufeff<gameList>..."`` did not start with ``"<"`` and
    the whole document was handed to ``Path()`` as a filename.
    """
    return str(text).lstrip("\ufeff \t\r\n").startswith("<")


def _read_bounded(path: Path, max_bytes: int, error_type):
    """Read at most ``max_bytes`` from *path*, refusing anything longer.

    ``stat().st_size`` is a hint, not a bound: a FIFO, ``/dev/zero``, or a file
    that grows between the check and the read all report a small size and then
    read forever. Reading one byte past the limit is what actually caps memory.
    """
    try:
        with path.open("rb") as handle:
            data = handle.read(max_bytes + 1)
    except OSError as error:
        raise error_type(f"Could not read {path}: {error}") from error
    if len(data) > max_bytes:
        raise error_type(f"{path} is too large (limit is {max_bytes} bytes).")
    return data


def _source_bytes(source: str | bytes | Path, max_bytes: int) -> tuple[bytes, str, Path | None]:
    if max_bytes <= 0:
        raise ValueError("max_xml_bytes must be positive.")
    if isinstance(source, (bytes, bytearray)):
        data, label, source_path = bytes(source), "<memory>", None
    elif isinstance(source, Path) or (isinstance(source, str) and not _looks_like_xml(source)):
        source_path = Path(source).expanduser()
        label = str(source_path)
        try:
            size = source_path.stat().st_size
            if size > max_bytes:
                raise ESDEImportError(f"ES-DE XML is too large ({size} bytes; limit is {max_bytes} bytes).")
        except ESDEImportError:
            raise
        except OSError as error:
            raise ESDEImportError(f"Could not read ES-DE XML {source_path}: {error}") from error
        data = _read_bounded(source_path, max_bytes, ESDEImportError)
    else:
        data, label, source_path = str(source).encode("utf-8"), "<memory>", None
    if len(data) > max_bytes:
        raise ESDEImportError(f"ES-DE XML is too large ({len(data)} bytes; limit is {max_bytes} bytes).")
    return data, label, source_path


def _text(parent: ET.Element, name: str) -> str:
    for child in parent:
        if _tag(child.tag) == name.casefold():
            return (child.text or "").strip()
    return ""


def _year(value: str) -> str:
    text = str(value or "")
    compact = re.sub(r"[^0-9]", "", text)
    if len(compact) >= 8:
        candidate = int(compact[:4])
        return str(candidate) if 1000 <= candidate <= 9999 else ""
    match = re.search(r"(?<!\d)(\d{4})(?!\d)", text)
    if not match:
        return ""
    candidate = int(match.group(1))
    return str(candidate) if 1000 <= candidate <= 9999 else ""


def _bool(value: str) -> bool:
    return str(value or "").strip().casefold() in {"1", "true", "yes", "on"}


# A Windows drive prefix or UNC share is absolute on its own; joining it onto the
# gamelist's folder would produce nonsense on every platform.
_WINDOWS_ABSOLUTE_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|//|\\\\)")


def _source_path(value: str, parent: Path | None) -> str:
    """Resolve one gamelist path against the gamelist's own folder.

    ES-DE writes absolute paths, ``./``-relative ones, and bare relative ones
    (``../downloaded_media/cover.png``, ``SubDir/game.sfc``). Only the ``./`` form
    used to be resolved, so everything else stayed relative to the server's
    working directory: the media never matched and a ROM row pointed at nothing.
    A drive-letter or UNC prefix is absolute on its own and is left alone.
    """
    raw = str(value or "").strip().replace("\\", "/")
    if not raw:
        return ""
    if _WINDOWS_ABSOLUTE_RE.match(raw) or os.path.isabs(raw):
        return os.path.expanduser(raw)
    if raw.startswith("~") or parent is None:
        return os.path.expanduser(raw)
    return str((parent / raw).resolve())


def parse_gamelist(
    source: str | bytes | Path, *, max_xml_bytes: int = MAX_XML_BYTES
) -> dict[str, Any]:
    """Parse one ES-DE gamelist into normalized game rows."""
    data, label, source_path = _source_bytes(source, max_xml_bytes)
    digest = hashlib.sha256(data).hexdigest()
    try:
        root = ET.fromstring(data)
    except ET.ParseError as error:
        raise ESDEImportError(f"Could not parse ES-DE XML {label}: {error}") from error
    if _tag(root.tag) not in {"gamelist", "game_list"}:
        raise ESDEImportError(f"Could not parse ES-DE XML {label}: root element must be gameList.")

    parent = source_path.parent if source_path is not None else None
    games: list[dict[str, Any]] = []
    errors: list[str] = []
    skipped = 0
    for row_number, element in enumerate(root, 1):
        if _tag(element.tag) != "game":
            continue
        name = _text(element, "name")
        path = _source_path(_text(element, "path"), parent)
        if not name or not path:
            skipped += 1
            errors.append(f"Game row {row_number}: name and path are required")
            continue
        entry: dict[str, Any] = {
            "name": name,
            "path": path,
            "platform": _text(element, "system"),
            "genre": _text(element, "genre"),
            "developer": _text(element, "developer"),
            "publisher": _text(element, "publisher"),
            "description": _text(element, "desc") or _text(element, "description"),
            "year": _year(_text(element, "releasedate")),
            "region": _text(element, "region"),
            "max_players": _text(element, "players"),
            "esde_source_id": _text(element, "id"),
            "source": "ES-DE",
        }
        media = {
            "image": "cover", "thumbnail": "cover", "marquee": "clear_logo",
            "video": "video_snap", "manual": "manual", "manualpath": "manual",
            "music": "music",
        }
        for child in element:
            child_name = _tag(child.tag)
            field = media.get(child_name)
            value = _source_path((child.text or "").strip(), parent)
            if field and value:
                if field == "cover" and entry.get(field):
                    continue
                entry[field] = value
        try:
            rating = float(_text(element, "rating") or 0)
        except ValueError:
            rating = 0.0
        # ``float("nan")``/``float("inf")`` parse fine but are not JSON, and a
        # negative score is not a rating: the ES-DE scale is 0..1 (rescaled to
        # OpenBox's 0..5) or already 0..5. Anything else is dropped rather than
        # written into the library, where ``-0.5`` used to become ``-2.5``.
        if rating and math.isfinite(rating):
            scaled = rating * 5 if rating <= 1 else rating
            if 0 < scaled <= 5:
                entry["rating"] = round(scaled, 2)
        # An explicit <favorite>false</favorite> is information: the empty-value
        # filter below would drop it, and then `overwrite_fields=["favorite"]`
        # could never clear a flag the user turned on.
        explicit_flags = [name for name in ("favorite", "hidden") if any(_tag(child.tag) == name for child in element)]
        for name in explicit_flags:
            entry[name] = _bool(_text(element, name))
        source_id = str(entry.get("esde_source_id") or "").strip()
        identity = f"esde:{source_id}" if source_id else f"esde:path:{path}"
        entry["source_identity"] = identity
        entry["source_identities"] = [identity]
        trimmed = {key: value for key, value in entry.items() if value not in ("", [], False, 0.0)}
        for name in explicit_flags:
            trimmed[name] = entry[name]
        games.append(trimmed)
    return {
        "games": games,
        "skipped": skipped,
        "errors": errors,
        "source_digest": digest,
        "source_bytes": len(data),
        "source_label": label,
    }


def _jsonable(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _digest(value: Any) -> str:
    encoded = json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _games_and_settings(value: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if isinstance(value, dict):
        rows, settings = value.get("games", []), value.get("settings", {})
    else:
        rows, settings = value or [], {}
    if not isinstance(rows, list):
        raise ValueError("existing_games must contain a games list.")
    return [row for row in rows if isinstance(row, dict)], settings if isinstance(settings, dict) else {}


def _path_text(value: Any) -> str:
    """Normalize a path for comparison without changing its case."""
    raw = str(value or "").strip().replace("\\", "/")
    if not raw:
        return ""
    return os.path.normpath(raw).replace("\\", "/")


def _path_key(value: Any) -> str:
    normalized = _path_text(value)
    # Windows paths are case-insensitive, so they fold to a comparison key. Only ASCII
    # lowercasing keeps the length identical to ``_path_text``, which lets a caller slice
    # an original-case suffix with an offset taken from the key.
    if re.match(r"^(?:[A-Za-z]:(?:/|$)|//)", normalized):
        return normalized.lower()
    return normalized


def _map_path(value: Any, options: dict[str, Any]) -> str:
    candidate = str(value or "").strip()
    mappings = options.get("path_mappings", [])
    if isinstance(mappings, dict):
        mappings = [{"source": source, "destination": destination} for source, destination in mappings.items()]
    if not isinstance(mappings, list):
        mappings = []
    candidate_key = _path_key(candidate)
    for mapping in sorted((item for item in mappings if isinstance(item, dict)), key=lambda item: len(str(item.get("source") or "")), reverse=True):
        raw_source = str(mapping.get("source") or "").strip().replace("\\", "/")
        source = "/" if raw_source == "/" else raw_source.rstrip("/")
        destination = os.path.expanduser(str(mapping.get("destination") or "").strip()).replace("\\", "/").rstrip("/")
        if not source or not destination:
            continue
        source_key = _path_key(source)
        if candidate_key == source_key:
            return destination
        if candidate_key.startswith(source_key if source_key == "/" else source_key + "/"):
            # Slice the suffix from the original-case text, not the folded key:
            # ``D:/Roms/SNES/Chrono Trigger.sfc`` used to become
            # ``/games/snes/chrono trigger.sfc``, which no case-sensitive filesystem has.
            candidate_text = _path_text(candidate)
            suffix = candidate_text[len(source_key):].lstrip("/") if len(candidate_text) == len(candidate_key) else candidate_key[len(source_key):].lstrip("/")
            return f"{destination}/{suffix}"
    return candidate


def _normalized_game(row: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
    game = copy.deepcopy(row)
    for field in ("path", "cover", "clear_logo", "video_snap", "manual", "music"):
        if field in game:
            game[field] = _map_path(game[field], options)
    game["source"] = "ES-DE"
    identity = str(game.get("esde_source_id") or "").strip()
    game["source_identity"] = f"esde:{identity}" if identity else f"esde:path:{game.get('path', '')}"
    game["source_identities"] = [game["source_identity"]]
    return game


# Flags ES-DE states explicitly, so a `false` in the XML means "clear it" rather
# than "no opinion". ``_overwrite`` already lists both as overridable.
_FLAG_FIELDS = ("favorite", "hidden")

# Identity fields are merged, never overwritten field by field: a merge has to
# add this source's identity to the ones the game already carries.
_IDENTITY_FIELDS = frozenset({"source", "source_identity", "source_identities", "esde_source_id"})


def _merged_identities(target: dict[str, Any], imported: dict[str, Any]) -> list[str]:
    """Union of the stored identities on both sides, sorted and deduplicated.

    The merge loop skips the identity fields entirely, so a game that matched by
    path never learned it came from ES-DE. The next import after a path move
    then had nothing to match and added a duplicate row.
    """
    values: set[str] = set()
    for side in (target, imported):
        if not isinstance(side, dict):
            continue
        listed = side.get("source_identities")
        if isinstance(listed, (list, tuple, set)):
            values.update(str(item).strip() for item in listed)
        primary = str(side.get("source_identity") or "").strip()
        if primary:
            values.add(primary)
    return sorted(value for value in values if value)


def _overwrite(options: dict[str, Any]) -> set[str]:
    value = options.get("overwrite_fields", [])
    if value is True:
        return {"name", "path", "platform", "genre", "year", "developer", "publisher", "description", "cover", "clear_logo", "video_snap", "manual", "music", "rating", "favorite", "hidden"}
    if isinstance(value, str):
        return {value}
    return {str(item) for item in value} if isinstance(value, (list, tuple, set)) else set()


def _exclusions(options: dict[str, Any], settings: dict[str, Any]) -> list[Any]:
    for key in ("import_exclusions", "exclusions"):
        if isinstance(options.get(key), (list, tuple, set)):
            return list(options[key])
    value = settings.get("import_exclusions", [])
    return value if isinstance(value, list) else []


def _is_excluded(game: dict[str, Any], exclusions: list[Any]) -> bool:
    ident = str(game.get("source_identity") or "").strip()
    esde_id = str(game.get("esde_source_id") or "").strip()
    path_norm = _path_key(game.get("path"))
    for item in exclusions:
        if isinstance(item, str):
            text = item.strip()
            if text and (text == ident or (esde_id and text == esde_id)):
                return True
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            source = str(item[0]).strip().casefold()
            ext = str(item[1]).strip()
            if source in {"esde", "es-de", "esde_xml", "esde_gamelist", "esde_source"} and ext:
                if ext == ident or (esde_id and ext == esde_id) or (path_norm and _path_key(ext) == path_norm):
                    return True
        elif isinstance(item, dict):
            source = str(item.get("source", "")).strip().casefold()
            ext = str(item.get("external_id", item.get("esde_source_id", ""))).strip()
            if source in {"esde", "es-de", "esde_xml", "esde_gamelist", "esde_source"} and ext:
                if ext == ident or (esde_id and ext == esde_id) or (path_norm and _path_key(ext) == path_norm):
                    return True
    return False


def build_import_plan(
    source: dict[str, Any] | str | bytes | Path,
    existing_games: Any,
    *,
    options: dict[str, Any] | None = None,
    max_xml_bytes: int = MAX_XML_BYTES,
) -> dict[str, Any]:
    """Build a deterministic ES-DE preview plan without mutating state."""
    parsed = parse_gamelist(source, max_xml_bytes=max_xml_bytes) if not isinstance(source, dict) else dict(source)
    parsed.setdefault("games", [])
    parsed.setdefault("source_digest", _digest(parsed["games"]))
    parsed.setdefault("source_bytes", 0)
    parsed.setdefault("source_label", "<parsed>")
    parsed.setdefault("skipped", 0)
    parsed.setdefault("errors", [])
    games, settings = _games_and_settings(existing_games)
    opts = dict(options or {})
    exclusions = _exclusions(opts, settings)
    existing_by_identity = {
        str(game.get("source_identity")): game
        for game in games if str(game.get("source_identity") or "").startswith("esde:")
    }
    existing_by_path = {_path_key(game.get("path")): game for game in games if _path_key(game.get("path"))}
    overwrite = _overwrite(opts)
    normalized = []
    operations = []
    seen_identities: set[str] = set()
    for row in parsed["games"]:
        imported = _normalized_game(row, opts)
        normalized.append(imported)
        ident = imported["source_identity"]
        if _is_excluded(imported, exclusions):
            operations.append({"action": "exclude", "reason": "import_exclusion", "source_id": ident, "game": imported})
            continue
        if ident in seen_identities:
            operations.append({"action": "skip", "reason": "duplicate_source", "source_id": ident, "game": imported})
            continue
        seen_identities.add(ident)
        target = existing_by_identity.get(ident) or existing_by_path.get(_path_key(imported.get("path")))
        if target is None:
            operations.append({"action": "add", "source_id": ident, "game": imported, "changes": copy.deepcopy(imported)})
            continue
        changes = {}
        review = []
        for field, value in imported.items():
            explicit_flag = field in _FLAG_FIELDS and isinstance(value, bool)
            if field in _IDENTITY_FIELDS or (not explicit_flag and value in (None, "", [], False)):
                continue
            # A flag the XML states as `false` has nothing to clear when the game
            # does not carry it: writing `favorite: false` onto every merge would
            # be churn, not an overwrite.
            if explicit_flag and value is False and not target.get(field):
                continue
            if target.get(field) == value:
                continue
            if target.get(field) not in (None, "", [], False) and field not in overwrite:
                review.append(field)
                continue
            changes[field] = copy.deepcopy(value)
        merged_identities = _merged_identities(target, imported)
        if merged_identities and merged_identities != sorted(str(item) for item in (target.get("source_identities") or [])):
            changes["source_identities"] = merged_identities
        if imported.get("esde_source_id") and target.get("esde_source_id") != imported["esde_source_id"]:
            changes["esde_source_id"] = imported["esde_source_id"]
        if not str(target.get("source_identity") or "").strip() and imported.get("source_identity"):
            # Keep a game's primary identity (steam:, heroic:, ...): only fill it in
            # when the merge target has none.
            changes["source_identity"] = imported["source_identity"]
        target_index = next((idx for idx, candidate in enumerate(games) if candidate is target), -1)
        operations.append({
            "action": "merge", "source_id": ident,
            "target_game_id": str(target.get("game_id") or target.get("id") or ""),
            "target_index": target_index,
            "game": imported, "changes": changes, "review_fields": sorted(set(review)),
        })
    base_digest = _digest(games)
    options_digest = _digest(opts)
    exclusions_digest = _digest(exclusions)
    state_revision = _digest({"base_digest": base_digest, "exclusions_digest": exclusions_digest})
    source_games_digest = _digest(parsed["games"])
    token = _digest({
        "source_digest": parsed["source_digest"], "source_games_digest": source_games_digest,
        "base_digest": base_digest, "options_digest": options_digest,
        "exclusions_digest": exclusions_digest,
    })
    excluded_count = sum(item["action"] == "exclude" for item in operations)
    duplicate_count = sum(item.get("reason") == "duplicate_source" for item in operations)
    skipped_count = sum(item["action"] == "skip" for item in operations)
    counts = {
        "total_in_xml": len(parsed["games"]), "skipped_malformed": int(parsed.get("skipped", 0) or 0),
        "excluded": excluded_count, "duplicates": duplicate_count, "skipped": skipped_count,
        "added": sum(item["action"] == "add" for item in operations),
        "merged": sum(item["action"] == "merge" for item in operations),
    }
    counts["found"] = counts["total_in_xml"] - counts["excluded"]
    return {
        "schema_version": 1, "source": {"digest": parsed["source_digest"], "bytes": parsed["source_bytes"], "label": parsed["source_label"]},
        "source_digest": parsed["source_digest"], "source_games_digest": source_games_digest,
        "base_digest": base_digest, "options": _jsonable(opts),
        "options_digest": options_digest, "exclusions_digest": exclusions_digest,
        "state_revision": state_revision, "preview_token": token, "counts": counts, "operations": operations,
        "errors": list(parsed.get("errors") or []), "normalized_games": normalized,
        "settings": copy.deepcopy(settings),
    }


def _find_target(games: list[dict[str, Any]], operation: dict[str, Any]) -> dict[str, Any] | None:
    # ``target_game_id`` is the game the preview decided to merge into, so it has
    # to be looked up in its own pass: checking it and ``source_id`` in the same
    # loop let an earlier game that merely matched the source identity win over
    # the explicitly targeted one.
    target_id = str(operation.get("target_game_id") or "")
    source_id = str(operation.get("source_id") or "")
    if target_id:
        for game in games:
            if str(game.get("game_id") or game.get("id") or "") == target_id:
                return game
        # An explicit target that is gone is a stale plan, never a licence to
        # merge somewhere else.
        return None
    if source_id:
        for game in games:
            if str(game.get("source_identity") or "") == source_id:
                return game
    target_index = operation.get("target_index")
    if isinstance(target_index, int) and 0 <= target_index < len(games):
        return games[target_index]
    return None


def apply_compact_import_plan(
    parsed: dict[str, Any],
    current: Any,
    *,
    preview_token: str,
    source_digest: str,
    state_revision: str | None = None,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply a compact reviewed ES-DE submission after recomputing from source."""
    if not isinstance(preview_token, str) or not preview_token.strip():
        raise ValueError("preview_token is required for compact ES-DE apply.")
    if not isinstance(source_digest, str) or not source_digest.strip():
        raise ValueError("source_digest is required for compact ES-DE apply.")
    if str(source_digest) != str(parsed.get("source_digest") or ""):
        raise StaleESDEPlan("ES-DE gamelist changed since the preview; review it again.")
    canonical = build_import_plan(parsed, current, options=options)
    if state_revision is not None and str(state_revision) != str(canonical.get("state_revision") or ""):
        raise StaleESDEPlan("OpenBox library or exclusions changed since the ES-DE preview; review it again.")
    if str(preview_token) != str(canonical.get("preview_token") or ""):
        raise StaleESDEPlan("ES-DE preview decisions changed; review them again.")
    return apply_import_plan(
        canonical,
        current,
        preview_token=preview_token,
        source_digest=source_digest,
        options=options,
    )


def apply_import_plan(
    plan: dict[str, Any], current: Any, *, preview_token: str | None = None,
    source_digest: str | None = None, source: Any = None, options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply a preview only when its source and library digests still match."""
    if not isinstance(plan, dict) or not plan.get("preview_token"):
        raise ValueError("A valid ES-DE import plan is required.")
    games, _settings = _games_and_settings(current)
    canonical = build_import_plan(source, current, options=options) if source is not None else plan
    if source is None and isinstance(current, dict) and plan.get("exclusions_digest"):
        # Without a source the plan cannot be rebuilt, so the one input that can
        # still have moved -- the library's import exclusions -- is checked here.
        # Otherwise a game the user excluded after the preview was imported anyway.
        plan_options = plan.get("options") if isinstance(plan.get("options"), dict) else {}
        current_exclusions = _exclusions({**plan_options, **(options or {})}, _settings)
        if _digest(current_exclusions) != str(plan["exclusions_digest"]):
            raise StaleESDEPlan("OpenBox import exclusions changed since the ES-DE preview; review it again.")
    expected = str(plan["preview_token"])
    if str(canonical.get("preview_token")) != expected:
        raise StaleESDEPlan("ES-DE preview decisions changed; review them again.")
    if preview_token is not None and str(preview_token) != expected:
        raise StaleESDEPlan("ES-DE preview token is stale.")
    if source_digest is not None and str(source_digest) != str(canonical.get("source_digest")):
        raise StaleESDEPlan("ES-DE gamelist changed since the preview.")
    if _digest(games) != str(canonical.get("base_digest")):
        raise StaleESDEPlan("OpenBox library changed since the ES-DE preview.")
    result_games = copy.deepcopy(games)
    added = merged = skipped = excluded = 0
    for operation in canonical.get("operations", []):
        action = operation.get("action")
        if action == "add":
            result_games.append(copy.deepcopy(operation.get("game") or {}))
            added += 1
        elif action == "merge":
            target = _find_target(result_games, operation)
            if target is None:
                raise StaleESDEPlan("An ES-DE merge target changed since the preview.")
            target.update(copy.deepcopy(operation.get("changes") or {}))
            merged += 1
        elif action == "exclude":
            excluded += 1
        elif action == "skip":
            skipped += 1
    result = {
        "games": result_games,
        "counts": {
            "added": added, "merged": merged, "skipped": skipped, "excluded": excluded,
            "found": int(canonical.get("counts", {}).get("found", 0)),
        },
    }
    if isinstance(current, dict):
        result_state = copy.deepcopy(current)
        result_state["games"] = result_games
        result_state["import_counts"] = result["counts"]
        return result_state
    return result


parse_esde_gamelist = parse_gamelist
plan_import = build_import_plan
apply_plan = apply_import_plan


__all__ = [
    "ESDEImportError", "StaleESDEPlan", "MAX_XML_BYTES", "parse_gamelist",
    "parse_esde_gamelist", "build_import_plan", "plan_import",
    "apply_compact_import_plan", "apply_import_plan", "apply_plan",
]
