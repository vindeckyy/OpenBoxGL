"""Bulk literal find/replace over selected metadata fields.

Only fields the ordinary game editor exposes are editable. Replacement is
literal (no regex) so a stray ``$`` or ``\\`` can never rewrite more than the
user typed.

Selections arrive in two shapes. The library UI sends numeric array positions
(``0, 1, 2, ...`` from the projection's ``id``), while API clients send stable
``game_id``s. Both resolve before matching, so a UI selection and a scripted
selection edit exactly the same games.
"""
from __future__ import annotations

from catalog import PROGRESS

FIELDS = {
    "name",
    "platform",
    "genre",
    "developer",
    "publisher",
    "region",
    "source",
    "notes",
    "progress",
    "esrb",
}
MAX_SELECTION = 50_000
# A literal replace can multiply a short field many times over (replacing "a"
# with 500 characters); bound the result so one request cannot bloat the state.
MAX_FIELD_LENGTH = 500


def _field_value(game, field):
    value = game.get(field, "")
    return value if isinstance(value, str) else ""


def _id_text(value):
    """Text form of a selected id; ``0`` stays ``"0"`` instead of collapsing to ``""``."""
    return "" if value is None else str(value).strip()


def _stable_keys(game):
    """Every id a client may use to name this game besides its array position."""
    keys = [_id_text(game.get("game_id"))]
    aliases = game.get("legacy_game_ids")
    if isinstance(aliases, list):
        keys.extend(_id_text(alias) for alias in aliases)
    keys.append(_id_text(game.get("id")))
    return [key for key in keys if key]


def _selected_index(text, total):
    """Array position named by ``text``, or ``None`` when it names no game."""
    if not (text.isascii() and text.isdigit()) or len(text) > len(str(total)):
        return None
    index = int(text)
    return index if index < total else None


def _resolve_selection(games, ids):
    """Resolve selected ids to game indexes, preferring stable ids over positions.

    Ids that name nothing are ignored, matching the pre-existing behavior for a
    selection that outlived the games it referred to. A stable id always wins
    over an array position so a game whose id happens to look numeric can never
    be edited by an unrelated index.
    """
    if isinstance(ids, (str, bytes)) or not isinstance(ids, (list, tuple, set, frozenset)):
        raise ValueError("Selected games must be a list of ids.")
    requested = {text for text in (_id_text(item) for item in ids) if text}
    if not requested or len(requested) > MAX_SELECTION:
        raise ValueError("Select between 1 and 50,000 games.")
    stable = {}
    for index, game in enumerate(games):
        if not isinstance(game, dict):
            continue
        for key in _stable_keys(game):
            stable.setdefault(key, index)
    selected = set()
    for text in requested:
        if text in stable:
            selected.add(stable[text])
            continue
        position = _selected_index(text, len(games))
        if position is not None:
            selected.add(position)
    return selected


def _check_result(field, before, after):
    """Reject a replacement the ordinary game editor would refuse to save."""
    if len(after) > max(MAX_FIELD_LENGTH, len(before)):
        raise ValueError("The replaced value is too long for that field.")
    if field == "name" and not after.strip():
        raise ValueError("Name is required.")
    if field == "progress" and after not in PROGRESS:
        raise ValueError("Unknown progress value.")


def find_replace(games, ids, field, find, replacement, dry_run=True):
    field = str(field or "").strip()
    if field not in FIELDS:
        raise ValueError("That field cannot be edited in bulk.")
    find = "" if find is None else str(find)
    replacement = "" if replacement is None else str(replacement)
    if not find:
        raise ValueError("Find text is required.")
    if len(find) > 500 or len(replacement) > 500:
        raise ValueError("Find and replace text must be 500 characters or fewer.")
    selected = _resolve_selection(games, ids)
    matches = []
    changed = 0
    for index, game in enumerate(games):
        if index not in selected or not isinstance(game, dict):
            continue
        before = _field_value(game, field)
        if find not in before:
            continue
        after = before.replace(find, replacement)
        _check_result(field, before, after)
        keys = _stable_keys(game)
        matches.append({
            "game_id": keys[0] if keys else str(index),
            "name": game.get("name", ""),
            "before": before,
            "after": after,
        })
        changed += 1
        if not dry_run:
            game[field] = after
    return {
        "field": field,
        "matched": changed,
        "games": matches[:100],
        "truncated": max(0, changed - 100),
        "applied": not dry_run,
    }
