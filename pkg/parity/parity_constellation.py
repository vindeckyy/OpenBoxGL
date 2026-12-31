"""parity_constellation.py — relationship graph for a game library."""
from __future__ import annotations

from datetime import datetime
from itertools import combinations

# ponytail: static platform family map. If OpenBox gets a user-editable platform
# taxonomy, replace this with the settings-derived mapping.
PLATFORM_FAMILIES = {
    "PC": "Computer",
    "MS-DOS": "Computer",
    # Canonical `emulator_defs/dosbox-staging-dos.yaml` platform string.
    "Microsoft MS-DOS": "Computer",
    "Windows": "Computer",
    "Linux": "Computer",
    "macOS": "Computer",
    "Steam": "Computer",
    "SNES": "Nintendo",
    "NES": "Nintendo",
    "Nintendo 64": "Nintendo",
    "GameCube": "Nintendo",
    "Wii": "Nintendo",
    "Wii U": "Nintendo",
    # Canonical `emulator_defs/` platform strings (Wii digital, Virtual Boy).
    "WiiWare": "Nintendo",
    "Virtual Boy": "Nintendo",
    "Switch": "Nintendo",
    # Canonical `emulator_defs/eden-switch.yaml` platform string.
    "Nintendo Switch": "Nintendo",
    "Game Boy": "Nintendo",
    "Game Boy Color": "Nintendo",
    "Game Boy Advance": "Nintendo",
    "Nintendo DS": "Nintendo",
    "Nintendo 3DS": "Nintendo",
    "Sega Genesis": "Sega",
    "Sega Mega Drive": "Sega",
    "Sega Master System": "Sega",
    "Sega Game Gear": "Sega",
    "Sega Saturn": "Sega",
    "Sega Dreamcast": "Sega",
    "Sega CD": "Sega",
    "PlayStation": "Sony",
    "PlayStation 2": "Sony",
    "PlayStation 3": "Sony",
    "PlayStation 4": "Sony",
    "PlayStation 5": "Sony",
    "PSP": "Sony",
    "PlayStation Vita": "Sony",
    "Xbox": "Microsoft",
    "Xbox 360": "Microsoft",
    "Xbox One": "Microsoft",
    "Xbox Series X": "Microsoft",
    "Arcade": "Arcade",
    "MAME": "Arcade",
    "Neo Geo": "Arcade",
    "Neo Geo AES": "Arcade",
    # Canonical `emulator_defs/retroarch-ngp.yaml` platform string.
    "Neo Geo Pocket": "Arcade",
    "Atari 2600": "Atari",
    "Atari 5200": "Atari",
    "Atari 7800": "Atari",
    "Atari Jaguar": "Atari",
    "Atari Lynx": "Atari",
    "Atari ST": "Atari",
    # Canonical `emulator_defs/amiga-whdload.yaml` and `retroarch-amiga.yaml`
    # platform string, and what the WHDLoad importer stores.
    "Amiga": "Commodore",
    # Pre-3.2.1 `retroarch-amiga.yaml` spelling: libraries imported then still
    # carry it, so it keeps its family.
    "Commodore Amiga": "Commodore",
    "Commodore 64": "Commodore",
    "Amstrad CPC": "Z80",
    "ZX Spectrum": "Z80",
    "Turbografx-16": "NEC",
    "PC Engine": "NEC",
}

KINDS = ("series", "developer", "publisher", "genre", "platform_family", "co_played")
KIND_WEIGHT = {
    "series": 1.0,
    "developer": 0.8,
    "publisher": 0.5,
    "genre": 0.4,
    "platform_family": 0.3,
    "co_played": 0.6,
}
CO_PLAY_WINDOW_DAYS = 7


def _normalize(value):
    if value is None:
        return ""
    return str(value).strip().lower()


# Keyed by the normalized platform string so stored spellings that differ only
# in case ("snes", "SNES ") still land in the same family.
_PLATFORM_FAMILY_BY_KEY = {_normalize(name): family for name, family in PLATFORM_FAMILIES.items()}


def _family(platform):
    return _PLATFORM_FAMILY_BY_KEY.get(_normalize(platform), "Other")


def _genres(value):
    """Normalized genre tokens from a comma-separated ``genre`` field."""
    return {token for token in (_normalize(part) for part in _normalize(value).split(",")) if token}


def _to_date(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except (TypeError, ValueError):
        return None


def _int(value):
    """Non-negative int from potentially hand-edited state; never raises."""
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _playtime(game):
    """Observed + manual playtime (F4c): manual sessions are playtime."""
    return _int(game.get("playtime_seconds")) + _int(game.get("manual_playtime_seconds"))


def _rank_key(game):
    return (
        -_playtime(game),
        -_int(game.get("play_count")),
        -bool(game.get("favorite")),
        str(game.get("name") or ""),
    )


def _near(day, other_days):
    """True when *day* is within the co-play window of any day in *other_days*.

    A plain ``date`` subtraction replaces ``date.fromordinal(toordinal+delta)``,
    which raised ``ValueError: ordinal must be >= 1`` (and wrapped past
    ``date.max``) on history dates in the first/last week of the calendar.
    """
    return any(abs((day - other).days) <= CO_PLAY_WINDOW_DAYS for other in other_days)


def _co_play_days(history, game_ids):
    """Return {(a, b): shared-day count} for games played within a window."""
    days_for = {}
    for entry in history:
        if not isinstance(entry, dict):
            continue
        game_id = entry.get("game_id")
        if game_id is None:
            continue
        started = _to_date(entry.get("started"))
        if started is None:
            continue
        if game_id not in days_for:
            days_for[game_id] = set()
        days_for[game_id].add(started)

    pairs = {}
    for a, b in combinations(game_ids, 2):
        a_days = days_for.get(a, set())
        b_days = days_for.get(b, set())
        if not a_days or not b_days:
            continue
        # Count from both sides and keep the larger: counting only `a_days`
        # made the weight asymmetric, so (A, B) scored 1 shared day while
        # (B, A) scored 5 for the same pair of games.
        shared = max(
            sum(1 for day in a_days if _near(day, b_days)),
            sum(1 for day in b_days if _near(day, a_days)),
        )
        if shared:
            pairs[frozenset((a, b))] = min(shared, 5)
    return pairs


def _shared_value(a, b, field):
    va = _normalize(a.get(field))
    vb = _normalize(b.get(field))
    if va and va == vb:
        return va
    return None


def build_graph(games, history, kinds=None, limit=400):
    """Build a deterministic relationship graph from a game list.

    Returns a dict with nodes, edges, kinds, and truncated flag.
    """
    kinds = set(kinds) if kinds else set(KINDS)
    kinds = {k for k in kinds if k in KINDS}
    if not kinds:
        kinds = set(KINDS)

    candidates = sorted(games, key=_rank_key)
    truncated = len(candidates) > limit
    candidates = candidates[:limit]

    # Build node list with indices.
    id_to_index = {}
    nodes = []
    for i, game in enumerate(candidates):
        game_id = game.get("game_id") or str(game.get("id"))
        id_to_index[game_id] = i
        nodes.append({
            "i": i,
            "game_id": game_id,
            "id": game.get("id") if game.get("id") is not None else i,
            "name": str(game.get("name") or ""),
            "platform": game.get("platform", ""),
            "year": game.get("year", ""),
            "playtime_seconds": _playtime(game),
            "degree": 0,
            "cover": game.get("cover", ""),
            "has_cover": bool(game.get("has_cover") or str(game.get("cover") or "").strip()),
        })

    # Pre-compute co-played pairs if requested.
    co_play = _co_play_days(history or [], [n["game_id"] for n in nodes]) if "co_played" in kinds else {}
    # `genre` holds a comma-separated list, so a shared genre is a non-empty
    # token intersection — not an identical full string in the same order.
    genre_sets = [_genres(candidates[i].get("genre")) for i in range(len(nodes))] if "genre" in kinds else []

    edges = []
    for a_idx, b_idx in combinations(range(len(nodes)), 2):
        a = candidates[a_idx]
        b = candidates[b_idx]
        best_kind = None
        best_weight = 0.0

        for kind in kinds:
            if kind == "co_played":
                continue
            if kind == "platform_family":
                va = _family(a.get("platform"))
                vb = _family(b.get("platform"))
                if va == vb and va != "Other":
                    weight = KIND_WEIGHT["platform_family"]
                    if weight > best_weight:
                        best_kind = "platform_family"
                        best_weight = weight
            elif kind == "genre":
                if genre_sets[a_idx] & genre_sets[b_idx]:
                    weight = KIND_WEIGHT["genre"]
                    if weight > best_weight:
                        best_kind = "genre"
                        best_weight = weight
            else:
                shared = _shared_value(a, b, kind)
                if shared:
                    weight = KIND_WEIGHT[kind]
                    if weight > best_weight:
                        best_kind = kind
                        best_weight = weight

        # Co-play can tiebreak or win if enabled and stronger.
        # Look the pair up by *node* ids: nodes fall back to `str(id)` when a
        # game has no `game_id`, so the raw `game.get("game_id")` lookup was
        # None for those games and their co-played edges silently vanished.
        cp = co_play.get(frozenset((nodes[a_idx]["game_id"], nodes[b_idx]["game_id"])))
        if "co_played" in kinds and cp:
            weight = min(cp / 5.0, 1.0) * KIND_WEIGHT["co_played"]
            if weight > best_weight:
                best_kind = "co_played"
                best_weight = weight

        if best_kind:
            edges.append({"s": a_idx, "t": b_idx, "kind": best_kind, "w": round(best_weight, 2)})
            nodes[a_idx]["degree"] += 1
            nodes[b_idx]["degree"] += 1

    # Deterministic sort.
    edges.sort(key=lambda e: (e["s"], e["t"], e["kind"]))

    return {
        "nodes": nodes,
        "edges": edges,
        "kinds": sorted(kinds),
        "truncated": truncated,
    }
