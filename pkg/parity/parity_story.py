"""Per-game story — a deterministic narrative timeline for one library game (1.12.0).

Pure read projection: events are derived from the game record (``added_at``,
progress, play stats), the session journal (``state["history"]``), and the
game's Moments. Nothing is written; the story is always consistent with the
journal and can never go stale.

Event kinds: ``added``, ``first_played``, ``session`` (longest only),
``milestone`` (playtime marks crossed), ``progress``, ``moment``. Each event
is ``{kind, at, title, detail}`` sorted by timestamp then declaration order.
"""

from __future__ import annotations

import math

from catalog import normalize_manual_sessions, total_playtime_seconds
from pkg.platform_compat import parse_utc_instant

MILESTONE_SECONDS = (3600, 5 * 3600, 10 * 3600, 25 * 3600, 50 * 3600, 100 * 3600)
_MILESTONE_LABELS = {s: f"{s // 3600}h played" for s in MILESTONE_SECONDS}
_PROGRESS_ORDER = ("Playing", "Paused", "Beaten", "Completed", "Mastered")
# The finished states are the tail of the canonical order, lowercased: compare
# case-insensitively because imports write "completed", " Completed " and
# "Completed (100%)".
_COMPLETION_PROGRESS = tuple(value.lower() for value in _PROGRESS_ORDER[2:])
# Annotations that may trail a completion word ("Completed (100%)",
# "Beaten - NG+"); the completion state is the text before them.
_PROGRESS_ANNOTATION_SEPARATORS = ("(", "[", " -", "/", ":", "|")


def _stamp(value):
    """Parse an ISO timestamp to ``(epoch, raw)``; unparseable sorts first."""
    text = str(value or "")
    parsed = parse_utc_instant(text)
    try:
        return (int(parsed.timestamp()), text) if parsed is not None else (0, text)
    except (OverflowError, OSError):
        return (0, text)


def _num(value):
    """Non-negative finite float seconds; booleans and junk read as ``0.0``.

    Journal rows are user-editable JSON and a negative ``seconds`` is not a
    duration: it used to decrement the milestone ``cumulative`` (hiding marks)
    and format as ``-1.0h``. Clamp at the source, like Rust's ``num``.
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return 0.0
    number = float(value)
    # `json.loads` accepts `Infinity`/`NaN`; neither is valid JSON, and a
    # non-finite playtime would raise `OverflowError` out of `int(playtime)`.
    if not math.isfinite(number):
        return 0.0
    return max(0.0, number)


def _progress_key(value):
    """Case- and padding-insensitive completion key for a stored ``progress``."""
    text = str(value or "").strip().lower()
    for separator in _PROGRESS_ANNOTATION_SEPARATORS:
        text = text.split(separator, 1)[0].strip()
    return text


def _hours(seconds):
    hours = seconds / 3600.0
    return f"{hours:.1f}h" if hours < 10 else f"{round(hours)}h"


def game_story(state, game):
    """Build the story payload for one game record within *state*.

    ``game`` is the canonical record (with ``game_id``); history rows match on
    ``game_id`` first and fall back to name for legacy rows without one.
    """
    game = game if isinstance(game, dict) else {}
    game_id = str(game.get("game_id") or "")
    name = str(game.get("name") or "Untitled")
    events = []

    added_at = str(game.get("added_at") or "")
    if added_at:
        events.append({"kind": "added", "at": added_at, "title": "Added to library",
                       "detail": str(game.get("source") or "")})

    sessions = []
    history = state.get("history", []) if isinstance(state, dict) else []
    for row in history if isinstance(history, list) else []:
        if not isinstance(row, dict):
            continue
        row_id = str(row.get("game_id") or "")
        # A row carrying a game_id belongs to that keyed record only — even
        # when this game has no id of its own, a name match must not claim
        # another game's sessions.
        if row_id and row_id != game_id:
            continue
        if not row_id and str(row.get("game") or "") != name:
            continue
        sessions.append(row)

    last_played = str(game.get("last_played") or "")
    # Manual playtime rows (F4c) live on the game record, not the journal. Fold
    # them into the session list so hand-entered playtime counts as sessions and
    # can cross milestones; an undated row falls back to last_played.
    manual_rows = []
    for entry in normalize_manual_sessions(game.get("manual_sessions")):
        manual_rows.append({
            "started": str(entry.get("date") or "").strip() or last_played,
            "seconds": entry["seconds"],
        })
    manual_seconds = sum(_num(row.get("seconds")) for row in manual_rows)
    sessions.extend(manual_rows)
    sessions.sort(key=lambda row: _stamp(row.get("started")))

    if sessions:
        first = sessions[0]
        events.append({"kind": "first_played", "at": str(first.get("started") or ""),
                       "title": "First played",
                       "detail": _hours(_num(first.get("seconds"))) if _num(first.get("seconds")) else ""})
        longest = max(sessions, key=lambda row: _num(row.get("seconds")))
        if _num(longest.get("seconds")) > 0:
            events.append({"kind": "session", "at": str(longest.get("started") or ""),
                           "title": "Longest session",
                           "detail": _hours(_num(longest.get("seconds")))})

    # ``total_playtime_seconds`` is the canonical observed + manual sum. A raw
    # state record carries only ``manual_sessions`` (no derived
    # ``manual_playtime_seconds``), so the folded session sum has to cover that
    # case too or hand-entered playtime reads as zero.
    playtime = max(_num(total_playtime_seconds(game)),
                   max(_num(game.get("playtime_seconds")), 0.0) + manual_seconds)
    # Milestones are point-in-time achievements; date them by the session that
    # crossed the mark when determinable, else by last_played. The journal pass
    # also runs for records whose ``playtime_seconds`` is zero, because manual
    # sessions can cross marks on their own.
    cumulative = 0.0
    crossed = set()
    for row in sessions:
        cumulative += _num(row.get("seconds"))
        for mark in MILESTONE_SECONDS:
            if mark not in crossed and cumulative >= mark:
                crossed.add(mark)
                events.append({"kind": "milestone", "at": str(row.get("started") or ""),
                               "title": _MILESTONE_LABELS[mark],
                               "detail": ""})
    # Playtime recorded outside the journal (imports, stat edits) still
    # earns its milestones, dated at last_played.
    for mark in MILESTONE_SECONDS:
        if mark not in crossed and playtime >= mark:
            events.append({"kind": "milestone", "at": last_played,
                           "title": _MILESTONE_LABELS[mark], "detail": ""})

    progress = str(game.get("progress") or "")
    progress_text = progress.strip()
    if _progress_key(progress_text) in _COMPLETION_PROGRESS:
        # The completion date is the moment the game was finished; last_played
        # only stands in when the record never recorded one.
        completed_at = str(game.get("completed_at") or "")
        events.append({"kind": "progress", "at": completed_at or last_played,
                       "title": progress_text, "detail": ""})

    for item in game.get("moments") or []:
        if not isinstance(item, dict):
            continue
        events.append({"kind": "moment", "at": str(item.get("created_at") or ""),
                       "title": str(item.get("title") or "Moment"),
                       "detail": str(item.get("note") or "")[:200]})

    order = {"added": 0, "first_played": 1, "session": 2, "milestone": 3, "progress": 4, "moment": 5}
    events.sort(key=lambda ev: (_stamp(ev.get("at")), order.get(ev.get("kind"), 9)))

    return {
        "game_id": game_id,
        "name": name,
        "platform": str(game.get("platform") or ""),
        "events": events,
        "totals": {
            "sessions": len(sessions),
            "playtime_seconds": int(playtime),
            "moments": sum(1 for ev in events if ev["kind"] == "moment"),
            "progress": progress,
        },
    }
