"""Publish recent games for the native tray menu.

The native host owns the UI; this module only writes a small owner-only file.
Each line is ``display name<TAB>game id``. Names have tabs and line breaks
removed because the native side splits on a single tab.
"""
from __future__ import annotations

from pathlib import Path

from pkg.platform_compat import parse_utc_instant
from state_store import secure_text_write

RECENT_LIMIT = 8


def _clean_name(value):
    return " ".join(str(value or "").replace("\t", " ").split())[:120] or "Untitled"


def _played_at(value):
    """Epoch seconds for an ISO ``last_played``, or ``None`` when unparsable."""
    text = str(value or "").strip()
    if not text:
        return None
    stamp = parse_utc_instant(text)
    if stamp is None:
        return None
    return stamp.timestamp()


def recent_games(state, limit=RECENT_LIMIT):
    """Return ``(name, game_id)`` pairs, most recent first, without duplicates."""
    entries = []
    # `limit <= 0` appended its first entry before checking the bound, so
    # `limit=0` returned one game instead of none (PP-250).
    if limit <= 0:
        return entries
    seen = set()
    games = {
        str(game.get("game_id") or game.get("id") or ""): game
        for game in (state.get("games") or [])
        if isinstance(game, dict)
    }
    history = state.get("history") if isinstance(state.get("history"), list) else []
    for session in reversed(history):
        if not isinstance(session, dict):
            continue
        game_id = str(session.get("game_id") or "")
        if not game_id or game_id in seen:
            continue
        game = games.get(game_id)
        if (games and game is None) or (game is not None and game.get("hidden")):
            continue
        name = (game or {}).get("name") or session.get("game") or ""
        seen.add(game_id)
        entries.append((_clean_name(name), game_id))
        if len(entries) >= limit:
            return entries
    played = []
    for game in games.values():
        if game.get("hidden"):
            continue
        game_id = str(game.get("game_id") or game.get("id") or "")
        if not game_id or game_id in seen or not game.get("last_played"):
            continue
        played.append((_played_at(game.get("last_played")), game_id, str(game.get("name") or "")))
    # Sort by the parsed instant, not the text: `+02:00` and `Z` spellings of the
    # same moment ordered wrongly, and a `None` name raised `TypeError` on a
    # tie-break (PP-250).
    played.sort(key=lambda item: (item[0] is not None, item[0] or 0.0, item[1], item[2]), reverse=True)
    for _stamp, game_id, name in played:
        if not game_id or game_id in seen:
            continue
        seen.add(game_id)
        entries.append((_clean_name(name), game_id))
        if len(entries) >= limit:
            break
    return entries


def _clean_id(value):
    """Strip the delimiters the native side splits on (RH-187).

    ``_clean_name`` already scrubs the display name, but the id was written
    verbatim: a ``game_id`` containing a tab or newline injected extra entries
    into ``native-host-recent``, which the native host reads line by line.
    """
    return "".join(ch for ch in str(value or "") if ch not in "\t\r\n").strip()


def write_recent_games(data_parent, state, limit=RECENT_LIMIT):
    path = Path(data_parent) / "native-host-recent"
    lines = [
        f"{name}\t{_clean_id(game_id)}\n" for name, game_id in recent_games(state, limit)
    ]
    secure_text_write(path, "".join(lines))
    return path
