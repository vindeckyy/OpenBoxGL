"""Canonical identity normalization for imported games."""

from __future__ import annotations

import os
import re
from pathlib import Path

from pkg.platform_compat import path_identity_fold

PC_STORE_SOURCES = {
    "steam", "epic", "gog", "amazon", "ea", "ubisoft", "xbox", "lutris",
    "gameyfin", "faugus",
}
PC_PLATFORMS = {"", "pc", "windows", "linux", "mac", "macos"}


def _strip_trailing_separators(norm: str) -> str:
    """Drop redundant trailing separators without erasing a root.

    ``"/".rstrip("/")`` is ``""``, and a Windows drive root ``"c:\\"`` trimmed
    the same way is a drive-relative ``"c:"``; both collapsed two different
    roots into the empty/invalid identity (PP-254).
    """
    trimmed = norm.rstrip(os.sep)
    if not trimmed:
        return norm[:1]
    if trimmed.endswith(":") and len(norm) > len(trimmed):
        return trimmed + norm[len(trimmed)]
    return trimmed


def normalize_path_identity(path: str) -> str:
    """Canonicalize a filesystem path for identity comparison.
    
    - Expand user (~)
    - Resolve to absolute
    - Normalize case via os.path.normcase
    - Normalize path separators
    - Remove trailing separators
    - Resolve symlinks consistently
    """
    if not path:
        return ""
    try:
        p = Path(path).expanduser().resolve()
        norm = path_identity_fold(str(p))
    except Exception:
        # Fallback if resolve fails
        norm = path_identity_fold(os.path.normpath(os.path.expanduser(path)))

    return _strip_trailing_separators(norm)


def normalize_rom_name(filename: str) -> str:
    """Normalize a ROM filename for identity.
    
    - Strip common suffixes (.zip, .7z, .iso, .bin, .cue, .chd, etc.)
    - Remove region/revision tags like (USA), (Rev 1), [!], etc.
    - Lowercase
    - Strip whitespace
    """
    if not filename:
        return ""
    
    name = str(filename)
    
    # Strip common extensions at the end
    extensions = r"\.(zip|7z|rar|tar|gz|iso|bin|cue|chd|nes|sfc|smc|gba|nds|n64|z64|gcm|wbfs|pbp|pkg|xiso|xbe|mdf|mds|img|ccd|sub)$"
    name = re.sub(extensions, "", name, flags=re.IGNORECASE)
    
    # Strip region/revision tags like (USA), [!], (En,Fr,De). Keep disc
    # markers so "Final Fantasy VII (Disc 1)" stays distinct from disc 2.
    def _strip_tag(match: re.Match[str]) -> str:
        tag = match.group(0)
        if re.search(r"\b(?:disc|disk|cd|dvd|side)\s*[0-9a-d]+", tag, re.I):
            return tag
        return ""

    name = re.sub(r"\(.*?\)|\[.*?\]", _strip_tag, name)
    
    # Lowercase, strip whitespace, and normalize multiple spaces to single
    name = name.lower().strip()
    name = re.sub(r"\s+", " ", name)
    return re.sub(r"\s+\.", ".", name)


def normalize_title_identity(name: str) -> str:
    if not name:
        return ""
    value = str(name).casefold()
    value = value.replace("&", " and ")
    value = re.sub(r"[™®©]", "", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _store_identity(game: dict, field: str, prefix: str) -> str:
    """``"<prefix>:<id>"`` for a store id, with the id stripped.

    `source_identities` used the raw value while `normalize_identity` and the Rust
    layer stripped it, so the same game could produce two different identities.
    """
    raw = game.get(field)
    if raw in (None, ""):
        return ""
    value = str(raw).strip()
    return f"{prefix}:{value}" if value else ""


def source_identities(game: dict) -> list[str]:
    if not game:
        return []
    identities = []
    # `"source_identities": null` (a stored JSON null) raised TypeError, and a bare
    # string was iterated character by character.
    raw_ids = game.get("source_identities")
    if isinstance(raw_ids, str):
        raw_ids = [raw_ids]
    if isinstance(raw_ids, (list, tuple)):
        for identity in raw_ids:
            # `None`/objects became the literal strings "None"/"<...>" and then
            # matched each other as duplicates.
            if isinstance(identity, bool) or not isinstance(identity, (str, int, float)):
                continue
            value = str(identity).strip()
            if value and value not in identities:
                identities.append(value)
    source_identity = str(game.get("source_identity") or "").strip()
    if source_identity and source_identity not in identities:
        identities.append(source_identity)
    for field, prefix in (
        ("steam_app_id", "steam"),
        ("lutris_id", "lutris"),
        ("gameyfin_id", "gameyfin"),
        ("faugus_id", "faugus"),
        ("gog_id", "gog"),
        ("ea_id", "ea"),
        ("ubisoft_id", "ubisoft"),
    ):
        value = _store_identity(game, field, prefix)
        if value and value not in identities:
            identities.append(value)
    heroic_id = _store_identity(game, "heroic_app_id", "")
    if heroic_id:
        source = str(game.get("heroic_source") or game.get("source") or "").strip()
        if source:
            identities.append(f"heroic:{source}:{heroic_id.split(':', 1)[1]}")
    if game.get("rom_name"):
        source = str(game.get("source") or "arcade").strip()
        norm_rom = normalize_rom_name(game["rom_name"])
        # An empty normalized name (e.g. "(USA).zip") produced `"snes:"`, which
        # made every unrelated ROM of that system collide as a duplicate.
        if norm_rom:
            identities.append(f"{source}:{norm_rom}")
    if not identities and game.get("path"):
        norm_path = normalize_path_identity(game["path"])
        if norm_path:
            identities.append(f"path:{norm_path}")
    return list(dict.fromkeys(identities))


def source_family(game: dict) -> str:
    if not game:
        return ""
    if game.get("steam_app_id"):
        return "steam"
    if game.get("heroic_app_id"):
        source = str(game.get("heroic_source") or game.get("source") or "").strip().casefold()
        return f"heroic:{source}" if source else "heroic"
    if game.get("lutris_id"):
        return "lutris"
    if game.get("gameyfin_id"):
        return "gameyfin"
    if game.get("faugus_id"):
        return "faugus"
    if game.get("gog_id"):
        return "gog"
    if game.get("ea_id"):
        return "ea"
    if game.get("ubisoft_id"):
        return "ubisoft"
    return str(game.get("source") or game.get("collection") or "").strip().casefold()


def normalize_identity(game: dict) -> str | None:
    """Return a canonical source_identity string for a game record.
    
    Rules:
    - Steam: 'steam:<app_id>'
    - Heroic: 'heroic:<source>:<app_id>'
    - Lutris: 'lutris:<id>'
    - Gameyfin: 'gameyfin:<id>'
    - Arcade/ROM: '<source>:<normalized_rom_name>'
    - Generic file: 'path:<canonical_absolute_path>'
    - Returns None if no identity can be determined
    """
    if not game:
        return None

    source_identity = str(game.get("source_identity") or "").strip()
    if source_identity:
        return source_identity
    # One implementation, not two: hand-rolling the store checks here diverged
    # from `source_identities` (a `heroic_app_id` without `source` became
    # `heroic::abc` here but `path:...` there, and Rust agreed with neither).
    identities = source_identities(game)
    return identities[0] if identities else None


def cross_source_identity(game: dict) -> str | None:
    if not game:
        return None
    source = str(game.get("source") or game.get("collection") or "").strip().casefold()
    platform = str(game.get("platform") or "").strip().casefold()
    has_store_id = any(game.get(field) for field in (
        "steam_app_id", "heroic_app_id", "lutris_id", "gameyfin_id", "faugus_id",
        "gog_id", "ea_id", "ubisoft_id",
    ))
    if (source not in PC_STORE_SOURCES and not has_store_id) or platform not in PC_PLATFORMS:
        return None
    title = normalize_title_identity(game.get("name", ""))
    return f"pc-title:{title}" if title else None


def detect_duplicate_identities(games: list[dict], *, include_cross_source: bool = False) -> list[dict]:
    """Find games with duplicate canonical identities.
    
    Returns list of {identity: str, games: [game_id, ...]} for duplicates.
    Does NOT delete or merge — only reports.
    """
    identities = {}
    cross_identities = {}
    for game in games:
        # `or` treated integer id 0 as absent and dropped index 0 from duplicate
        # detection whenever `game_id` was missing.
        game_id = game.get("game_id")
        if game_id is None or game_id == "":
            game_id = game.get("id")
        if game_id is None or game_id == "":
            continue
        candidates = source_identities(game)
        for ident in dict.fromkeys(candidates):
            identities.setdefault(ident, []).append(game_id)
        if include_cross_source:
            cross_identity = cross_source_identity(game)
            family = source_family(game)
            if cross_identity and family:
                bucket = cross_identities.setdefault(cross_identity, {"games": [], "families": set()})
                bucket["games"].append(game_id)
                bucket["families"].add(family)
            
    duplicates = []
    for ident, gids in identities.items():
        if len(gids) > 1:
            duplicates.append({"identity": ident, "games": gids})
    for ident, bucket in cross_identities.items():
        if len(bucket["games"]) > 1 and len(bucket["families"]) > 1:
            duplicates.append({"identity": ident, "games": bucket["games"]})
            
    return duplicates


def backfill_source_identity(games: list[dict]) -> int:
    """Add source_identity field to games that lack it.
    
    Returns count of games updated.
    Generic files that are moved remain a reported identity conflict
    until the user explicitly merges or rebinds.
    """
    count = 0
    for game in games:
        if isinstance(game, dict) and not _source_identity_value(game):
            ident = normalize_identity(game)
            if ident:
                game["source_identity"] = ident
                count += 1
    return count


def _source_identity_value(game: dict) -> str:
    """The stored ``source_identity`` text; ``""`` when unset or blank.

    Presence was not enough: a record shipping ``"source_identity": ""`` (or
    ``None``, or whitespace) has no identity and was never backfilled
    (PP-254).
    """
    return str(game.get("source_identity") or "").strip()
