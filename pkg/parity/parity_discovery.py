"""Discovery Center lists and richer related-game scoring."""

from __future__ import annotations

import math
import random
import re

import threading
import time
from datetime import datetime

_WORD_RE = re.compile(r"\w+")


_DISCOVERY_CACHE = {"at": 0.0, "signature": None, "result": None}
_DISCOVERY_LOCK = threading.Lock()
_DISCOVERY_TTL = 30.0


def clear_discovery_cache():
    """Invalidate the discovery cache, called by transact_state."""
    with _DISCOVERY_LOCK:
        _DISCOVERY_CACHE.update({"at": 0.0, "signature": None, "result": None})


# Fields every discovery list reads. A change to any of them changes the lists.
_DISCOVERY_FIELDS = (
    "game_id", "name", "sort_title", "rating", "favorite", "hidden", "play_count",
    "playtime_seconds", "last_played", "progress", "has_achievements",
    "achievement_sources", "ra_progress_pct", "added_at", "genre", "series",
    "collection", "developer", "platform", "publisher",
)


def _discovery_signature(games, limit):
    """Everything the lists read, for every game, plus the limit.

    Sampling three games (first, middle, last) on three fields was cheap but
    wrong: a change to `hidden`, `play_count`, `playtime_seconds`, `last_played`,
    `progress`, `has_achievements`, `added_at`, ... -- or to any game that was not
    one of the three probes -- left a stale result cached for the whole TTL. Only
    an explicit `clear_discovery_cache()` could recover, and nothing in a direct
    call or a test does that.
    """
    rows = []
    for game in games:
        if not isinstance(game, dict):
            rows.append(("",))
            continue
        row = []
        for field in _DISCOVERY_FIELDS:
            value = game.get(field)
            # `achievement_sources` is a nested dict; its repr is stable enough for
            # a change token and avoids unhashable values in the signature tuple.
            row.append(repr(value) if isinstance(value, (dict, list, set)) else value)
        rows.append(tuple(row))
    return (len(games), tuple(rows), limit)


def discovery_lists(games, limit=12):
    signature = _discovery_signature(games, limit)
    now = time.monotonic()
    with _DISCOVERY_LOCK:
        if _DISCOVERY_CACHE["signature"] == signature and now - _DISCOVERY_CACHE["at"] < _DISCOVERY_TTL:
            return _DISCOVERY_CACHE["result"]
    result = _discovery_lists_uncached(games, limit)
    with _DISCOVERY_LOCK:
        _DISCOVERY_CACHE.update({"at": now, "signature": signature, "result": result})
    return result


def _discovery_lists_uncached(games, limit=12):
    indexed = list(enumerate(games))
    visible = [(i, g) for i, g in indexed if not g.get("hidden")]

    def take(rows):
        return [index for index, _ in rows[:limit]]

    recently_added = sorted(
        visible,
        key=lambda item: str(item[1].get("added_at") or ""),
        reverse=True,
    )
    never_played = [(i, g) for i, g in visible if not g.get("play_count")]
    short_sessions = sorted(
        # `"0"` is a truthy string, so an unplayed game led `short_sessions`;
        # `int("12.5")` also raised. `_number` handles both (PP-244).
        [(i, g) for i, g in visible if _number(g.get("playtime_seconds")) > 0],
        key=lambda item: _number(item[1].get("playtime_seconds")),
    )
    highly_rated = sorted(
        [(i, g) for i, g in visible if item_rating(g) >= 4],
        key=lambda item: item_rating(item[1]),
        reverse=True,
    )
    continue_playing = sorted(
        [(i, g) for i, g in visible if g.get("progress") == "Playing" or g.get("last_played")],
        key=lambda item: str(item[1].get("last_played") or ""),
        reverse=True,
    )
    def has_any_achievements(game):
        if game.get("has_achievements"):
            return True
        sources = game.get("achievement_sources")
        return isinstance(sources, dict) and any(
            isinstance(entry, dict) and (int(entry.get("total") or 0) > 0 or int(entry.get("earned") or 0) > 0)
            for entry in sources.values()
        )

    achievements = sorted(
        [(i, g) for i, g in visible if has_any_achievements(g)],
        key=lambda item: (-_number(item[1].get("ra_progress_pct")), str(item[1].get("name", "")).casefold()),
    )
    random_pool = list(visible)
    random.shuffle(random_pool)
    return {
        "recently_added": take(recently_added),
        "never_played": take(never_played),
        "short_sessions": take(short_sessions),
        "highly_rated": take(highly_rated),
        "continue_playing": take(continue_playing),
        "achievements": take(achievements),
        "random_picks": take(random_pool),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }


def _number(value):
    # "nan"/"inf" convert successfully but poison every float comparison
    # downstream (``sorted`` stops being a total order and ``NaN`` is emitted as
    # invalid JSON). Treat them like a missing value.
    try:
        parsed = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return parsed if math.isfinite(parsed) else 0.0


def item_rating(game):
    return _number(game.get("rating"))


def _match_field(base, game, field) -> bool:
    """Whether both games name the same non-empty value for ``field``.

    `genre` was matched case-insensitively while `series`, `collection`,
    `developer`, `platform` and `publisher` compared raw text, so "SEGA" and
    "Sega " never shared a reason (PP-244).
    """
    left = str(base.get(field) or "").strip().casefold()
    return bool(left) and left == str(game.get(field) or "").strip().casefold()


def related_with_reasons(games, selected, limit=8):
    if selected < 0:
        # A negative index is valid in Python but never equals the `enumerate`
        # index below, so the selected game used to be its own #1 related match.
        selected += len(games)
        if selected < 0:
            raise IndexError("selected is out of range")
    base = games[selected]
    base_genres = set(_WORD_RE.findall(str(base.get("genre", "")).lower()))
    ranked = []
    for index, game in enumerate(games):
        if index == selected or game.get("hidden"):
            continue
        reasons = []
        score = 0
        genres = set(_WORD_RE.findall(str(game.get("genre", "")).lower()))
        shared = base_genres & genres
        if shared:
            score += 2 * len(shared)
            reasons.append("shared genre")
        if _match_field(base, game, "series"):
            score += 8
            reasons.append("same series")
        if _match_field(base, game, "collection"):
            score += 5
            reasons.append("same collection")
        if _match_field(base, game, "developer"):
            score += 3
            reasons.append("same developer")
        if _match_field(base, game, "platform"):
            score += 2
            reasons.append("same platform")
        if _match_field(base, game, "publisher"):
            score += 1
            reasons.append("same publisher")
        if score:
            ranked.append((-score, str(game.get("sort_title") or game.get("name", "")).casefold(), index, reasons, score))
    return [
        {"id": index, "score": score, "reasons": reasons}
        for _, _, index, reasons, score in sorted(ranked)[:limit]
    ]
