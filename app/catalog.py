"""Library-level operations shared by the OpenBox interfaces."""

import re
from datetime import datetime

from pkg.platform_compat import parse_timestamp

PROGRESS = {"", "Unplayed", "Playing", "Paused", "Beaten", "Completed", "Mastered", "Abandoned"}
# Coordinator decision (ADR-0051): do NOT create a parallel completion_status
# field. "" stays the stored "unset" value; UI and queries display it as
# "Unplayed". "Abandoned" covers the plan's "Dropped" wording.
MEDIA_FIELDS = ("cover", "background", "clear_logo", "fanart", "banner", "icon", "poster", "square", "box_back", "box_spine", "box_3d", "title_screen", "cart_front", "cart_back", "disc", "advertisement", "manual", "video", "music", "video_snap", "video_theme", "video_trailer", "video_recording")
MAX_TAGS = 50
MAX_TAG_LENGTH = 64
MAX_PRICE_CENTS = 1_000_000_000
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_WORD_RE = re.compile(r"\w+")


def canon_progress(value):
    """Canonical stored progress: "Unplayed" (any case) maps to "" (unset)."""
    text = str(value or "").strip()
    if text.casefold() == "unplayed":
        return ""
    return text


def display_progress(value):
    """UI label for progress: unset "" renders as "Unplayed"."""
    text = str(value or "").strip()
    return "Unplayed" if not text else text


def clean_user_rating(value):
    """Personal 0-5 star rating, distinct from metadata ``rating`` float.

    Stored as int; 0 means unrated. Raises ValueError outside 0-5.

    Whole numbers only, like :func:`clean_price_cents`: ``int()`` used to
    truncate ``5.9`` to ``5`` and turn ``True`` into one star (RH-190), which
    the Rust ``clean_user_rating`` now refuses too.
    """
    if isinstance(value, bool):
        raise ValueError("User rating must be an integer from 0 to 5.")
    if isinstance(value, int):
        rating = value
    elif isinstance(value, str):
        try:
            rating = int(value.strip())
        except (TypeError, ValueError):
            raise ValueError("User rating must be an integer from 0 to 5.") from None
    else:
        raise ValueError("User rating must be an integer from 0 to 5.")
    if not 0 <= rating <= 5:
        raise ValueError("User rating must be an integer from 0 to 5.")
    return rating


def clean_price_cents(value):
    """Price paid in integer cents; None clears it. Booleans and floats are refused."""
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("Price paid must be a whole number of cents.")
    if not 0 <= value <= MAX_PRICE_CENTS:
        raise ValueError("Price paid is out of range.")
    return value


def clean_currency(value):
    """ISO-4217-shaped three-letter currency code, uppercase."""
    text = str(value or "").strip().upper()
    if not _CURRENCY_RE.fullmatch(text):
        raise ValueError("Currency must be a three-letter code such as USD.")
    return text


def normalize_notes(value):
    """Normalize notes to a list of {ts, text} entries (F4d).

    Backward compatible: a legacy single string becomes one entry with an
    empty timestamp; None/missing becomes []. Entries with empty text after
    stripping are dropped.
    """
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [{"ts": "", "text": text}] if text else []
    if not isinstance(value, list):
        return []
    entries = []
    for item in value:
        if not isinstance(item, dict):
            text = str(item or "").strip()
            if text:
                entries.append({"ts": "", "text": text})
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        entries.append({"ts": str(item.get("ts") or "").strip(), "text": text})
    return entries


def normalize_manual_sessions(value):
    """Normalize manual playtime sessions to [{date, seconds, note}] (F4c).

    Entries are bounded: non-positive seconds are dropped.
    """
    if not isinstance(value, list):
        return []
    sessions = []
    for item in value:
        if not isinstance(item, dict):
            continue
        try:
            seconds = int(item.get("seconds") or 0)
        except (TypeError, ValueError):
            continue
        if seconds <= 0:
            continue
        sessions.append({
            "date": str(item.get("date") or "").strip(),
            "seconds": seconds,
            "note": str(item.get("note") or "").strip(),
        })
    return sessions


def total_playtime_seconds(game):
    """Observed playtime plus manual playtime, seconds (F4c)."""
    if not isinstance(game, dict):
        return 0
    try:
        observed = int(game.get("playtime_seconds") or 0)
    except (TypeError, ValueError):
        observed = 0
    try:
        manual = int(game.get("manual_playtime_seconds") or 0)
    except (TypeError, ValueError):
        manual = 0
    return max(0, observed) + max(0, manual)


def _safe_int(value, default=0):
    """Coerce an external value to int, falling back to *default*.

    Bulk payloads, imported settings and legacy game records can hold ``null``
    or a non-numeric string where an integer is expected; a comparison or an
    ``int()`` on those used to raise out of the caller.
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def progress_suggest_due(game, settings):
    """True when the one-time "Playing?" auto-suggest may fire (F4a).

    Fires only when the progress automation would not have set a status
    already (``progress_on_first_play`` is explicitly empty/None; the
    launch default "Playing" counts as active automation), the kill-switch
    setting ``backlog_progress_suggest`` is not False, and the per-game
    ``progress_suggested`` flag is not set.
    """
    if not isinstance(game, dict):
        return False
    settings = settings if isinstance(settings, dict) else {}
    if settings.get("backlog_progress_suggest") is False:
        return False
    # The launch automation defaults to "Playing" when the setting is
    # absent, matching _make_start_mutator; only an explicit empty/None
    # value leaves room for the suggest.
    if settings.get("progress_on_first_play", "Playing"):
        return False  # automation already handles the status; stay quiet
    if str(game.get("progress") or "").strip():
        return False
    if game.get("progress_suggested"):
        return False
    return True


def normalize_tags(value):
    """Canonicalize tags: trimmed strings deduped by casefold; over-long values and non-lists raise ValueError."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("Tags must be a list.")
    clean = []
    seen = set()
    for raw in value:
        label = " ".join(str(raw).split())
        if not label:
            continue
        if len(label) > MAX_TAG_LENGTH:
            raise ValueError(f"Tags are limited to {MAX_TAG_LENGTH} characters.")
        folded = label.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        clean.append(label)
        if len(clean) >= MAX_TAGS:
            break
    return clean


def apply_tag_changes(game, *, replace=None, add=None, remove=None):
    """Apply replace/add/remove tag operations to a game dict; returns True when the stored value changed."""
    current = game.get("tags")
    if not isinstance(current, list):
        current = []
    # Stored tags are not guaranteed to be strings: an import or a hand-edited
    # library can hold numbers or nulls, and ``label.casefold()`` then raised
    # AttributeError from the tag editor for the whole library.
    current = [label for label in current if isinstance(label, str) and label.strip()]
    result = list(current)
    if replace is not None:
        result = normalize_tags(replace)
    if add is not None:
        additions = normalize_tags(add)
        existing = {label.casefold() for label in result}
        for label in additions:
            if label.casefold() not in existing:
                result.append(label)
                existing.add(label.casefold())
    if remove is not None:
        removals = normalize_tags(remove)
        drop = {label.casefold() for label in removals}
        result = [label for label in result if label.casefold() not in drop]
    result = result[:MAX_TAGS]
    if result == current:
        return False
    game["tags"] = result
    return True


def tag_counts(games):
    """Return ``[{"tag": str, "count": int}, ...]`` for visible games, sorted by count then spelling."""
    counts = {}
    for game in games:
        if not isinstance(game, dict) or game.get("hidden"):
            continue
        for label in game.get("tags", []):
            if not isinstance(label, str) or not label.strip():
                continue
            key = label.strip().casefold()
            if key:
                counts.setdefault(key, {"tag": label.strip(), "count": 0})["count"] += 1
    return sorted(counts.values(), key=lambda item: (-item["count"], item["tag"].casefold()))


def related_game_ids(games, selected, limit=8):
    """Return related game IDs scored from local metadata only."""
    base = games[selected]
    base_genres = set(_WORD_RE.findall(str(base.get("genre", "")).lower()))
    ranked = []
    for index, game in enumerate(games):
        if index == selected or game.get("hidden"):
            continue
        genres = set(_WORD_RE.findall(str(game.get("genre", "")).lower()))
        score = 2 * len(base_genres & genres)
        score += 8 * bool(base.get("series") and base.get("series") == game.get("series"))
        score += 5 * bool(base.get("collection") and base.get("collection") == game.get("collection"))
        score += 3 * bool(base.get("developer") and base.get("developer") == game.get("developer"))
        score += 2 * bool(base.get("platform") and base.get("platform") == game.get("platform"))
        score += bool(base.get("publisher") and base.get("publisher") == game.get("publisher"))
        if score:
            ranked.append((-score, str(game.get("sort_title") or game.get("name", "")).casefold(), index))
    return [index for _, _, index in sorted(ranked)[:limit]]


_BULK_ALLOWED = {
    "platform", "genre", "progress", "rating", "user_rating", "favorite", "hidden", "esrb",
    "custom_fields", "tags", "tags_add", "tags_remove", "reset_stats",
    "play_count", "playtime_seconds", "last_played", "price_paid_cents", "price_currency",
}


def _validate_bulk_changes(ids, changes):
    """Validate bulk-update ids and changes; raises ValueError with the exact original messages."""
    if not isinstance(ids, list) or not ids:
        raise ValueError("Select at least one game.")
    if not isinstance(changes, dict) or not changes or not set(changes) <= _BULK_ALLOWED:
        raise ValueError("No valid bulk changes were supplied.")
    if "tags" in changes and ("tags_add" in changes or "tags_remove" in changes):
        raise ValueError("Tags cannot be replaced and adjusted in the same request.")
    if "tags_add" in changes and "tags_remove" in changes:
        additions = {label.casefold() for label in normalize_tags(changes["tags_add"])}
        removals = {label.casefold() for label in normalize_tags(changes["tags_remove"])}
        if additions & removals:
            raise ValueError("A tag cannot be added and removed in the same request.")


def _clean_bulk_fields(changes):
    """Normalize each bulk-change field, preserving the exact per-field order, checks, and messages."""
    clean = {}
    for field, value in changes.items():
        if field in {"favorite", "hidden"}:
            if not isinstance(value, bool):
                raise ValueError(f"{field.title()} must be true or false.")
            clean[field] = value
        elif field == "reset_stats":
            if not isinstance(value, bool):
                raise ValueError("Reset stats must be true or false.")
            clean[field] = value
        elif field in ("play_count", "playtime_seconds"):
            try:
                num = int(value)
            except (ValueError, TypeError):
                raise ValueError(f"{field} must be a valid integer.") from None
            # Outside the try: this message used to be swallowed by the handler
            # above and re-reported as "must be a valid integer".
            if num < 0:
                raise ValueError(f"{field} must be non-negative.")
            clean[field] = num
        elif field == "last_played":
            text = "" if value is None else str(value).strip()
            # Every date rule (played:, idle, picker recency) skips a value it
            # cannot parse, so a typo like "yesterday" would hide the game silently.
            if text and parse_timestamp(text) is None:
                raise ValueError("last_played must be a date or date and time.")
            clean[field] = text
        elif field == "progress":
            value = canon_progress(value)
            if value not in PROGRESS:
                raise ValueError("Unknown progress value.")
            clean[field] = value
        elif field == "rating":
            try:
                rating = float(value)
            except (TypeError, ValueError):
                # ``rating: null`` used to escape as a TypeError from float()
                # instead of a validation message.
                raise ValueError("Rating must be a number between 0 and 5.") from None
            if not 0 <= rating <= 5:
                raise ValueError("Rating must be between 0 and 5.")
            clean[field] = rating
        elif field == "price_paid_cents":
            clean[field] = clean_price_cents(value)
        elif field == "price_currency":
            clean[field] = clean_currency(value)
        elif field == "user_rating":
            clean[field] = clean_user_rating(value)
        elif field == "esrb":
            # A JSON null clears the field; str(None) stored the literal "None".
            clean[field] = "" if value is None else str(value).strip()
        elif field == "custom_fields":
            if not isinstance(value, dict):
                raise ValueError("Custom fields must be an object.")
            clean[field] = {
                str(key).strip(): str(val).strip()
                for key, val in value.items()
                if str(key).strip() and val is not None
            }
        elif field == "tags":
            clean[field] = normalize_tags(value)
        elif field in ("tags_add", "tags_remove"):
            clean[field] = normalize_tags(value)
        else:
            clean[field] = "" if value is None else str(value).strip()
    if "price_paid_cents" in clean:
        if clean["price_paid_cents"] is None:
            clean.pop("price_currency", None)
        elif "price_currency" not in clean:
            raise ValueError("Currency is required when a price is set.")
    elif "price_currency" in clean:
        raise ValueError("Currency cannot be set without a price.")
    return clean


def _bulk_index_for(value, stable_indexes):
    """Resolve one bulk id (stable id/alias or index) to a game index.

    ``int(True) == 1`` used to select the second game for ``ids: [true]``, and
    ``int(None)`` escaped as a TypeError from a request-shaped error path.
    """
    if isinstance(value, bool):
        raise ValueError("A selected game no longer exists.")
    key = str(value)
    if key in stable_indexes:
        return stable_indexes[key]
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError("A selected game no longer exists.") from None


def _resolve_bulk_indexes(games, ids):
    """Map ids (indexes or stable ids/aliases) to a sorted, deduped index list with the original bounds check."""
    stable_indexes = {}
    for index, game in enumerate(games):
        if game.get("game_id"):
            stable_indexes[str(game["game_id"])] = index
        aliases = game.get("legacy_game_ids", [])
        if isinstance(aliases, list):
            for alias in aliases:
                if str(alias).strip():
                    stable_indexes[str(alias)] = index
    selected = sorted({_bulk_index_for(value, stable_indexes) for value in ids})
    if not selected:
        raise ValueError("Select at least one game.")
    if selected[0] < 0 or selected[-1] >= len(games):
        from api_errors import MissingGameError
        raise MissingGameError("A selected game no longer exists.")
    return selected


def _apply_bulk_patch(game, patch):
    """Apply one cleaned patch dict to a game: custom_fields merge, tag changes, reset_stats, then the remaining fields."""
    if patch.get("price_paid_cents", "") is None:
        patch.pop("price_paid_cents", None)
        patch.pop("price_currency", None)
        game.pop("price_paid_cents", None)
        game.pop("price_currency", None)
    if patch.pop("reset_stats", False):
        game["play_count"] = 0
        game["playtime_seconds"] = 0
        game["last_played"] = ""
    if "custom_fields" in patch:
        merged = game.get("custom_fields", {})
        if not isinstance(merged, dict):
            merged = {}
        merged.update(patch.pop("custom_fields"))
        game["custom_fields"] = merged
    if "tags" in patch or "tags_add" in patch or "tags_remove" in patch:
        apply_tag_changes(
            game,
            replace=patch.pop("tags", None),
            add=patch.pop("tags_add", None),
            remove=patch.pop("tags_remove", None),
        )
    game.update(patch)


def bulk_update(games, ids, changes):
    _validate_bulk_changes(ids, changes)
    clean = _clean_bulk_fields(changes)
    selected = _resolve_bulk_indexes(games, ids)
    for index in selected:
        _apply_bulk_patch(games[index], dict(clean))
    return len(selected)


def apply_progress_automation(game, settings, now=None):
    """Apply LaunchBox-style progress automation after a session ends."""
    if not settings.get("progress_automation_enabled"):
        return
    allowed = settings.get("progress_values")
    allowed = set(allowed) if isinstance(allowed, list) else PROGRESS
    now = now or datetime.now()
    play_minutes = _safe_int(settings.get("progress_automation_play_minutes", 0))
    idle_days = _safe_int(settings.get("progress_automation_idle_days", 0))
    # ``playtime_seconds`` and the two thresholds above are external values: a
    # null or a "12:30"-style string used to raise TypeError/ValueError out of
    # session-end bookkeeping instead of skipping the rule.
    playtime = _safe_int(game.get("playtime_seconds", 0))
    if play_minutes and "Playing" in allowed and playtime >= play_minutes * 60:
        if not game.get("progress") or game["progress"] == "Paused":
            game["progress"] = "Playing"
    if idle_days and "Paused" in allowed and game.get("last_played"):
        try:
            last = datetime.fromisoformat(str(game["last_played"]))
            current = now
            if (last.tzinfo is None) != (current.tzinfo is None):
                # Compare an offset-carrying timestamp (bulk edit, import) in
                # local wall-clock time instead of raising TypeError.
                last = last.astimezone().replace(tzinfo=None)
                current = current.astimezone().replace(tzinfo=None)
            if (current - last).days >= idle_days and game.get("progress") == "Playing":
                game["progress"] = "Paused"
        except ValueError:
            pass


def game_media_paths(game):
    paths = []
    for field in MEDIA_FIELDS:
        path = str(game.get(field, "")).strip()
        if path:
            paths.append(path)
    paths.extend(str(path).strip() for path in game.get("screenshots", []) if str(path).strip())
    return paths
