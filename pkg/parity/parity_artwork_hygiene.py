"""Artwork Doctor bulk hygiene report and safe fix/undo helpers (F5).

The provider side (search, assets, download) lives in ``parity_steamgrid``;
this module owns the local analysis and the file-level undo journal:

* ``build_report`` scans the library for missing covers, low-resolution art,
  wrong-aspect art, and duplicate artwork, all read-only.
* ``snapshot_for_replacement`` / ``undo_batch`` implement the "undo of
  replaced files" half of the fix-all job. The handler owns state mutation;
  this module owns bytes on disk and the manifest that can restore them.

The report never touches the network and never writes state, so it is safe to
run against large libraries. Provider artwork is attributed to SteamGridDB.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import struct
from datetime import datetime, timezone
from pathlib import Path

from pkg.platform_compat import contained_path
from pkg.state.media_probe import approved_media_path

PROVIDER_ATTRIBUTION = "SteamGridDB"
UNDO_DIRECTORY = "artwork-hygiene"

# kind -> (expected width/height ratio, tolerance, label)
ASPECT_TARGETS = {
    "cover": (3 / 4, 0.16),
    "hero": (16 / 9, 0.35),
    "background": (16 / 9, 0.35),
    "banner": (460 / 215, 0.35),
}
ARTWORK_FIELDS = ("cover", "hero", "background", "clear_logo", "icon", "banner")
ISSUE_LABELS = {
    "missing_cover": "Missing cover",
    "missing_file": "Artwork file is missing",
    "low_res": "Low resolution",
    "wrong_aspect": "Wrong aspect ratio",
    "duplicate": "Duplicate artwork",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _png_size(blob):
    if len(blob) < 24 or blob[:8] != b"\x89PNG\r\n\x1a\n" or blob[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", blob[16:24])


def _gif_size(blob):
    if len(blob) < 10 or blob[:6] not in (b"GIF87a", b"GIF89a"):
        return None
    return struct.unpack("<HH", blob[6:10])


def _bmp_size(blob):
    if len(blob) < 26 or blob[:2] != b"BM":
        return None
    width, height = struct.unpack("<ii", blob[18:26])
    return abs(width), abs(height)


def _jpeg_size(blob):
    if len(blob) < 4 or blob[:2] != b"\xff\xd8":
        return None
    index = 2
    while index + 1 < len(blob):
        if blob[index] != 0xFF:
            return None
        # ISO/IEC 10918-1 lets any marker be preceded by 0xFF fill bytes
        # (``FF FF <marker>``). Reading the second 0xFF as the marker treated the
        # real marker byte as a segment length and jumped past the SOF header, so
        # valid JPEGs reported None and were flagged as corrupted artwork.
        while index < len(blob) and blob[index] == 0xFF:
            index += 1
        if index >= len(blob):
            return None
        marker = blob[index]
        index += 1
        # EOI, SOS (entropy-coded scan data, where 0xFF bytes are stuffed data
        # rather than markers) and the 00 stuffed byte end the header walk.
        if marker in (0xD9, 0xDA, 0x00):
            return None
        # Standalone markers carry no length field.
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if index + 2 > len(blob):
            return None
        length = struct.unpack(">H", blob[index:index + 2])[0]
        if length < 2:
            return None
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            # SOF payload: length(2) precision(1) height(2) width(2).
            if index + 7 > len(blob):
                return None
            height, width = struct.unpack(">HH", blob[index + 3:index + 7])
            return width, height
        index += length
    return None


def _webp_size(blob):
    if len(blob) < 30 or blob[:4] != b"RIFF" or blob[8:12] != b"WEBP":
        return None
    chunk = blob[12:16]
    if chunk == b"VP8X":
        width = int.from_bytes(blob[24:27], "little") + 1
        height = int.from_bytes(blob[27:30], "little") + 1
        return width, height
    if chunk == b"VP8 ":
        start = blob.find(b"\x9d\x01\x2a", 20)
        if start != -1 and start + 7 <= len(blob):
            width = int.from_bytes(blob[start + 3:start + 5], "little") & 0x3FFF
            height = int.from_bytes(blob[start + 5:start + 7], "little") & 0x3FFF
            return width, height
    if chunk == b"VP8L" and len(blob) >= 25:
        bits = int.from_bytes(blob[21:25], "little")
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return width, height
    return None


def image_dimensions(path):
    """Return (width, height) for common raster formats, or None."""
    try:
        with Path(path).open("rb") as handle:
            header = handle.read(64)
            if header[:2] == b"\xff\xd8":
                return _jpeg_size(header + handle.read(256 * 1024))
            handle.seek(0)
            blob = handle.read(65536)
    except OSError:
        return None
    for parser in (_png_size, _gif_size, _bmp_size, _webp_size):
        size = parser(blob)
        if size:
            return size
    return None


def _file_digest(path):
    digest = hashlib.sha1()
    try:
        with Path(path).open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def resolve_artwork_path(value, media_root=None):
    """Resolve a stored artwork value (absolute or library-relative)."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.startswith("http://") or text.startswith("https://"):
        return None
    candidate = Path(text).expanduser()
    if not candidate.is_absolute() and media_root:
        candidate = Path(media_root) / candidate
    return candidate


def _aspect_issue(kind, width, height):
    target = ASPECT_TARGETS.get(kind)
    if not target or not width or not height:
        return None
    expected, tolerance = target
    actual = width / height
    if abs(actual - expected) > tolerance:
        return round(actual, 3), round(expected, 3)
    return None


def build_report(games, *, media_root=None, low_res_min=200, include_duplicates=True):
    """Build the read-only hygiene report for a game list."""
    issues = []
    covers = []
    scanned = 0
    for game in games or []:
        if not isinstance(game, dict):
            continue
        scanned += 1
        game_id = str(game.get("game_id") or "")
        name = str(game.get("name") or "")
        missing_cover = not str(game.get("cover") or "").strip()
        if missing_cover:
            issues.append({
                "issue": "missing_cover",
                "label": ISSUE_LABELS["missing_cover"],
                "game_id": game_id,
                "name": name,
                "field": "cover",
                "provider": str(game.get("artwork_provider") or ""),
            })
        for field in ARTWORK_FIELDS:
            value = game.get(field)
            if not str(value or "").strip():
                continue
            path = resolve_artwork_path(value, media_root)
            if path is None:
                continue
            if not path.is_file():
                issues.append({
                    "issue": "missing_file",
                    "label": ISSUE_LABELS["missing_file"],
                    "game_id": game_id,
                    "name": name,
                    "field": field,
                    "path": str(value),
                })
                continue
            dimensions = image_dimensions(path)
            if dimensions is None:
                continue
            width, height = dimensions
            if min(width, height) < int(low_res_min):
                issues.append({
                    "issue": "low_res",
                    "label": ISSUE_LABELS["low_res"],
                    "game_id": game_id,
                    "name": name,
                    "field": field,
                    "width": width,
                    "height": height,
                })
            aspect = _aspect_issue(field, width, height)
            if aspect:
                issues.append({
                    "issue": "wrong_aspect",
                    "label": ISSUE_LABELS["wrong_aspect"],
                    "game_id": game_id,
                    "name": name,
                    "field": field,
                    "aspect": aspect[0],
                    "expected_aspect": aspect[1],
                })
            if field == "cover" and include_duplicates:
                digest = _file_digest(path)
                if digest:
                    covers.append((digest, game_id, name, str(path)))

    duplicates = []
    if include_duplicates:
        grouped = {}
        for digest, game_id, name, path in covers:
            grouped.setdefault(digest, []).append({"game_id": game_id, "name": name, "path": path})
        for digest, members in grouped.items():
            if len(members) > 1:
                duplicates.append({"digest": digest, "games": members, "count": len(members)})
    for group in duplicates:
        for member in group["games"]:
            issues.append({
                "issue": "duplicate",
                "label": ISSUE_LABELS["duplicate"],
                "game_id": member["game_id"],
                "name": member["name"],
                "field": "cover",
                "path": member["path"],
                "digest": group["digest"],
            })

    counts = {key: 0 for key in ISSUE_LABELS}
    for issue in issues:
        counts[issue["issue"]] = counts.get(issue["issue"], 0) + 1
    provider_counts = {}
    for issue in issues:
        provider = issue.get("provider")
        if provider:
            provider_counts[provider] = provider_counts.get(provider, 0) + 1
    return {
        "generated_at": _utc_now(),
        "scanned": scanned,
        "issues": issues,
        "counts": counts,
        "duplicates": duplicates,
        "provider_attribution": PROVIDER_ATTRIBUTION,
        "providers": provider_counts,
        "thresholds": {"low_res_min": int(low_res_min)},
    }


def select_fixable(report, *, issues=None, fields=None, game_ids=None):
    """Return the deduplicated (game_id, field) pairs worth replacing."""
    wanted_issues = set(issues) if issues else {"missing_cover", "low_res", "wrong_aspect", "duplicate"}
    wanted_fields = set(fields) if fields else {"cover"}
    wanted_games = {str(item) for item in game_ids} if game_ids else None
    selected = {}
    for issue in (report or {}).get("issues", []):
        if issue.get("issue") not in wanted_issues:
            continue
        if issue.get("issue") == "missing_file":
            continue
        game_id = str(issue.get("game_id") or "")
        field = str(issue.get("field") or "cover")
        if field not in wanted_fields or not game_id:
            continue
        if wanted_games is not None and game_id not in wanted_games:
            continue
        selected[(game_id, field)] = {
            "game_id": game_id,
            "name": issue.get("name") or "",
            "field": field,
            "issues": sorted({*selected.get((game_id, field), {}).get("issues", []), issue["issue"]}),
        }
    return list(selected.values())


def undo_root(cache_dir):
    return Path(cache_dir) / UNDO_DIRECTORY


_BATCH_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


_SAFE_COMPONENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_ART_SUFFIX_RE = re.compile(r"\.[A-Za-z0-9]{1,8}")


def _safe_component(value, fallback, limit=40):
    """Return ``value`` as one harmless path component for the undo journal."""
    text = _SAFE_COMPONENT_RE.sub("_", str(value or "")).strip("._-")
    return (text[:limit] or fallback)


def _batch_id(batch_id):
    """Return ``batch_id`` as a single safe path component, else ValueError.

    The undo endpoint receives the id from the request body, and it names both
    the journal file and the backup directory, so ``../`` must never reach a
    path join.
    """
    text = str(batch_id)
    if not _BATCH_ID_RE.fullmatch(text):
        raise ValueError("The artwork undo batch id is invalid.")
    return text


def snapshot_for_replacement(
    cache_dir,
    batch_id,
    game_id,
    field,
    current_path,
    backup=True,
    media_root=None,
):
    """Copy the current file into the undo journal before it is replaced.

    Returns a journal record. ``created`` marks a file that did not exist, so
    undo removes it instead of restoring bytes. ``current_path`` may be a
    library-relative artwork value; ``media_root`` resolves it the same way as
    :func:`build_report`, so a relative path is backed up instead of being
    mistaken for a brand-new file.
    """
    root = undo_root(cache_dir) / _batch_id(batch_id)
    root.mkdir(parents=True, exist_ok=True)
    current = resolve_artwork_path(current_path, media_root)
    record = {
        "game_id": str(game_id),
        "field": str(field),
        "previous": str(current) if current is not None else "",
        "created": not (current and current.is_file()),
        "backup": "",
    }
    if not record["created"] and backup:
        suffix = current.suffix if _ART_SUFFIX_RE.fullmatch(current.suffix or "") else ".bin"
        name = f"{_safe_component(game_id, 'game')}-{_safe_component(field, 'art')}{suffix}"
        try:
            # game_id and field arrive from state and are sanitized above; the
            # containment check keeps a crafted value out of the cache root
            # even if that ever regresses (PP-21).
            target = contained_path(root, name)
            shutil.copy2(current, target)
            record["backup"] = str(target)
        except (OSError, ValueError):
            record["created"] = True
    return record


def write_undo_manifest(cache_dir, batch_id, records, *, provider=PROVIDER_ATTRIBUTION):
    batch_id = _batch_id(batch_id)
    root = undo_root(cache_dir)
    root.mkdir(parents=True, exist_ok=True)
    manifest = {
        "batch_id": str(batch_id),
        "created_at": _utc_now(),
        "provider": provider,
        "records": records,
    }
    path = root / f"{batch_id}.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return str(path)


def load_undo_manifest(cache_dir, batch_id):
    batch_id = _batch_id(batch_id)
    path = undo_root(cache_dir) / f"{batch_id}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError("No artwork undo journal was found for this batch.") from error
    if not isinstance(payload, dict) or not isinstance(payload.get("records"), list):
        raise ValueError("The artwork undo journal is invalid.")
    if str(payload.get("batch_id")) != str(batch_id):
        raise ValueError("The artwork undo journal does not match the requested batch.")
    if payload.get("consumed"):
        raise ValueError("This artwork undo batch was already restored.")
    return payload


def _mark_manifest_consumed(cache_dir, batch_id):
    """Mark the journal consumed so Undo cannot replay the same batch twice."""
    path = undo_root(cache_dir) / f"{_batch_id(batch_id)}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(payload, dict):
        return
    payload["consumed"] = True
    payload["consumed_at"] = _utc_now()
    try:
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def _restore_one(cache_dir, batch_id, record, media_root):
    batch_root = contained_path(undo_root(cache_dir), _batch_id(batch_id))
    entry = {"game_id": record.get("game_id"), "field": record.get("field"), "action": "skipped"}
    new_path = resolve_artwork_path(record.get("new"), media_root)
    if record.get("created"):
        # The field had no artwork before the batch, so undo clears it and
        # removes the downloaded file instead of leaving an orphan (PP-21).
        if new_path is None:
            entry["action"] = "removed"
            return entry
        try:
            target = approved_media_path(new_path, must_exist=False)
            if not target.is_file():
                entry["action"] = "removed"
                return entry
            target.unlink()
            entry["action"] = "removed"
        except (OSError, ValueError):
            entry["action"] = "failed"
        return entry
    previous = resolve_artwork_path(record.get("previous"), media_root)
    backup = Path(str(record.get("backup") or ""))
    if previous is None or not str(record.get("backup") or "").strip():
        return entry
    try:
        backup_path = contained_path(batch_root, backup.name)
        if backup.is_symlink() or not backup_path.is_file() or backup_path != backup.resolve(strict=False):
            return entry
        destination = approved_media_path(previous, must_exist=False)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backup_path, destination)
        entry["action"] = "restored"
    except OSError:
        entry["action"] = "failed"
    except ValueError:
        entry["action"] = "skipped"
    return entry


def undo_batch(cache_dir, batch_id, media_root=None):
    """Restore replaced artwork files. Returns the list of restored records.

    Backups must live inside this batch's journal directory and destinations
    must resolve under an approved media root without symlinks; a manifest is
    marked consumed once replayed so a second Undo cannot repeat it.
    """
    manifest = load_undo_manifest(cache_dir, batch_id)
    restored = []
    for record in manifest["records"]:
        if not isinstance(record, dict):
            continue
        restored.append(_restore_one(cache_dir, batch_id, record, media_root))
    _mark_manifest_consumed(cache_dir, batch_id)
    return restored


def list_undo_batches(cache_dir, limit=20):
    """Newest-first list of restorable undo journals.

    Copes with a hand-edited, truncated, or concurrently deleted journal and
    with dangling symlinks in the journal directory: a corrupt file must not
    take down ``GET /api/v2/steamgrid/hygiene/report`` (PP-197).  ``limit`` is
    applied up front so ``limit=0`` returns nothing.
    """
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 20
    if limit <= 0:
        return []
    root = undo_root(cache_dir)
    if not root.is_dir():
        return []
    dated = []
    try:
        candidates = list(root.glob("*.json"))
    except OSError:
        return []
    for path in candidates:
        try:
            dated.append((path.stat().st_mtime, path))
        except OSError:
            # Dangling symlink or deleted between glob and stat.
            continue
    dated.sort(key=lambda item: item[0], reverse=True)
    batches = []
    for _mtime, path in dated:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("consumed"):
            continue
        records = payload.get("records")
        batches.append({
            "batch_id": payload.get("batch_id", path.stem),
            "created_at": payload.get("created_at", ""),
            "provider": payload.get("provider", ""),
            "count": len(records) if isinstance(records, list) else 0,
        })
        if len(batches) >= limit:
            break
    return batches
