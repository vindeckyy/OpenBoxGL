import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from catalog import bulk_update, related_game_ids
from catalog import (canon_progress, clean_currency, clean_price_cents, clean_user_rating, display_progress,
                     normalize_manual_sessions, normalize_notes,
                     progress_suggest_due, total_playtime_seconds)


def main():
    games = [
        {"game_id": "game-a", "name": "Alpha", "platform": "NES", "genre": "Action Adventure", "series": "Saga"},
        {"game_id": "game-b", "name": "Beta", "platform": "NES", "genre": "Action", "series": "Saga"},
        {"game_id": "game-c", "name": "Gamma", "platform": "PC", "genre": "Strategy"},
        {"game_id": "game-d", "name": "Hidden", "platform": "NES", "genre": "Action", "series": "Saga", "hidden": True},
    ]
    assert related_game_ids(games, 0) == [1]
    # Mixed stable ids and integer indexes must not raise TypeError.
    assert bulk_update(games, ["game-b", 1], {"progress": "Completed", "rating": 4.5, "favorite": True}) == 1
    assert games[1]["rating"] == 4.5 and games[1]["progress"] == "Completed"
    try:
        bulk_update(games, [0], {"rating": 6})
    except ValueError:
        pass
    else:
        raise AssertionError("invalid rating accepted")
    print("catalog self-test: ok")


def _f4_backlog_checks():
    # F4a: "Unplayed" is a write/display alias; storage stays "".
    assert canon_progress("Unplayed") == "" and canon_progress("unplayed") == ""
    assert canon_progress("Playing") == "Playing"
    assert display_progress("") == "Unplayed" and display_progress("Playing") == "Playing"
    # F4b: personal star rating is int 0-5, distinct from metadata rating.
    assert clean_user_rating(0) == 0 and clean_user_rating(5) == 5
    assert clean_user_rating("3") == 3
    # RH-190: int() truncated 5.9 to 5 and turned True into one star; a rating is
    # a whole number, exactly like clean_price_cents.
    for bad in (-1, 6, "many", None, 5.9, True, False, 4.0):
        try:
            clean_user_rating(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"bad user_rating accepted: {bad!r}")
    # F4d: legacy string notes migrate to one dated entry on read.
    assert normalize_notes(None) == []
    assert normalize_notes("old note") == [{"ts": "", "text": "old note"}]
    assert normalize_notes([{"text": "a"}, {"ts": "2026-01-01T00:00:00", "text": "b"}]) == [
        {"ts": "", "text": "a"}, {"ts": "2026-01-01T00:00:00", "text": "b"}]
    assert normalize_notes([{"text": "   "}]) == []
    # F4c: manual sessions normalize; totals add observed + manual.
    sessions = normalize_manual_sessions([
        {"date": "2026-01-01", "seconds": 3600, "note": "x"},
        {"date": "nope", "seconds": "not a number"},
        {"date": "2026-01-02", "seconds": -5},
        {"seconds": 60},
    ])
    assert sessions == [
        {"date": "2026-01-01", "seconds": 3600, "note": "x"},
        {"date": "", "seconds": 60, "note": ""},
    ]
    assert total_playtime_seconds({"playtime_seconds": 100, "manual_playtime_seconds": 3660}) == 3760
    assert total_playtime_seconds({}) == 0
    # F4a: one-time auto-suggest eligibility. The launch automation defaults
    # to "Playing" when the setting is absent (see _make_start_mutator), so
    # the suggest only fires when the user explicitly disabled it.
    game = {"progress": ""}
    assert progress_suggest_due(game, {"backlog_progress_suggest": True, "progress_on_first_play": ""}) is True
    assert progress_suggest_due({"progress": "", "progress_suggested": True}, {"backlog_progress_suggest": True, "progress_on_first_play": ""}) is False
    assert progress_suggest_due({"progress": "Playing"}, {"backlog_progress_suggest": True, "progress_on_first_play": ""}) is False
    assert progress_suggest_due(game, {"backlog_progress_suggest": False}) is False
    assert progress_suggest_due(game, {"backlog_progress_suggest": True}) is False  # default "Playing" automation active
    assert progress_suggest_due(game, {"backlog_progress_suggest": True, "progress_on_first_play": "Playing"}) is False
    # Bulk accepts the Unplayed alias and user_rating.
    games = [{"game_id": "g1", "name": "A"}]
    assert bulk_update(games, [0], {"progress": "Unplayed", "user_rating": 4}) == 1
    assert games[0]["progress"] == "" and games[0]["user_rating"] == 4
    try:
        bulk_update(games, [0], {"user_rating": 9})
    except ValueError:
        pass
    else:
        raise AssertionError("bad bulk user_rating accepted")
    print("catalog f4 backlog checks: ok")


def _progress_automation_offset_timestamp_check():
    # A last_played value carrying a UTC offset (bulk edit or import) must not
    # crash session-end bookkeeping with naive/aware TypeError.
    from datetime import datetime
    from catalog import apply_progress_automation
    settings = {"progress_automation_enabled": True, "progress_automation_idle_days": 3}
    game = {"last_played": "2024-01-01T00:00:00+00:00", "progress": "Playing"}
    apply_progress_automation(game, settings, now=datetime(2024, 2, 1))
    assert game["progress"] == "Paused"
    game = {"last_played": "2024-01-01T00:00:00+00:00", "progress": "Playing"}
    apply_progress_automation(game, settings, now=datetime(2024, 1, 2).astimezone())
    assert game["progress"] == "Playing"
    print("catalog offset timestamp check: ok")


def _progress_automation_respects_whitelist():
    from datetime import datetime
    from catalog import apply_progress_automation

    settings = {
        "progress_automation_enabled": True,
        "progress_automation_play_minutes": 10,
        "progress_automation_idle_days": 3,
        "progress_values": ["Playing"],
    }
    game = {"playtime_seconds": 11 * 60, "progress": "", "last_played": "2024-01-01T00:00:00+00:00"}
    apply_progress_automation(game, settings, now=datetime(2024, 2, 1))
    assert game["progress"] == "Playing"
    settings["progress_values"] = ["Paused"]
    game = {"playtime_seconds": 11 * 60, "progress": "", "last_played": "2024-01-01T00:00:00+00:00"}
    apply_progress_automation(game, settings, now=datetime(2024, 2, 1))
    assert game["progress"] == "", "Playing is not allowed, so playtime must not set it"
    game = {"progress": "Playing", "last_played": "2024-01-01T00:00:00+00:00"}
    apply_progress_automation(game, settings, now=datetime(2024, 2, 1))
    assert game["progress"] == "Paused", "Paused is allowed, so idle automation may set it"
    print("catalog progress whitelist check: ok")


def _bulk_last_played_must_be_a_date():
    # A typo used to be stored as-is, and every date rule then skipped the game.
    games = [{"game_id": "g1", "name": "A", "last_played": ""}]
    bulk_update(games, ["g1"], {"last_played": "2026-08-18"})
    assert games[0]["last_played"] == "2026-08-18"
    bulk_update(games, ["g1"], {"last_played": "2026-08-18T21:30:00Z"})
    assert games[0]["last_played"] == "2026-08-18T21:30:00Z"
    bulk_update(games, ["g1"], {"last_played": ""})
    assert games[0]["last_played"] == ""
    try:
        bulk_update(games, ["g1"], {"last_played": "yesterday"})
    except ValueError as error:
        assert "last_played" in str(error)
    else:
        raise AssertionError("an unparseable last_played must be rejected")
    assert games[0]["last_played"] == "", "a rejected value must not be stored"
    print("catalog last_played validation: ok")


def _price_paid_checks():
    assert clean_price_cents(0) == 0 and clean_price_cents(1999) == 1999
    assert clean_price_cents(None) is None and clean_price_cents("") is None
    for bad in (-1, 1.5, True, "many", 1_000_000_001):
        try:
            clean_price_cents(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid price accepted: {bad!r}")
    assert clean_currency("usd") == "USD"
    for bad in ("", "US", "USDD", "12A"):
        try:
            clean_currency(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid currency accepted: {bad!r}")

    games = [{"game_id": "g1", "name": "A"}]
    bulk_update(games, ["g1"], {"price_paid_cents": 1999, "price_currency": "usd"})
    assert games[0]["price_paid_cents"] == 1999 and games[0]["price_currency"] == "USD"
    bulk_update(games, ["g1"], {"price_paid_cents": None})
    assert "price_paid_cents" not in games[0] and "price_currency" not in games[0]
    try:
        bulk_update(games, ["g1"], {"price_paid_cents": 500})
    except ValueError:
        pass
    else:
        raise AssertionError("a price without a currency must be rejected")
    assert "price_paid_cents" not in games[0]
    try:
        bulk_update(games, ["g1"], {"price_currency": "USD"})
    except ValueError:
        pass
    else:
        raise AssertionError("a currency without a price must be rejected")
    print("catalog price checks: ok")


def _bulk_null_and_type_checks():
    """PC-71: request-shaped values must validate, never corrupt or crash."""
    def game(**extra):
        return {"game_id": "g1", "name": "A", **extra}

    # A JSON null clears a text field instead of storing the literal "None".
    games = [game(esrb="M", platform="NES", custom_fields={"region": "NTSC"})]
    bulk_update(games, ["g1"], {"esrb": None, "platform": None})
    assert games[0]["esrb"] == "" and games[0]["platform"] == "", games[0]
    bulk_update(games, ["g1"], {"last_played": None})
    assert games[0]["last_played"] == "", games[0]
    bulk_update(games, ["g1"], {"custom_fields": {"region": None, "players": 2}})
    assert games[0]["custom_fields"] == {"region": "NTSC", "players": "2"}, games[0]

    # rating: null must be a validation error, not a TypeError from float().
    for bad in (None, "abc", {}):
        try:
            bulk_update([game()], ["g1"], {"rating": bad})
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid bulk rating accepted: {bad!r}")

    # ids: [true] used to select index 1 through int(True); ids: [null] raised
    # TypeError instead of the "no longer exists" message.
    for bad_ids in ([[True]], [None], [{"x": 1}], [1.5j]):
        try:
            bulk_update([game(), {"game_id": "g2", "name": "B"}], bad_ids, {"favorite": True})
        except ValueError as error:
            assert "selected game" in str(error), error
        else:
            raise AssertionError(f"unusable bulk ids accepted: {bad_ids!r}")

    # The negative-value message must not be swallowed and re-reported.
    try:
        bulk_update([game()], ["g1"], {"play_count": -1})
    except ValueError as error:
        assert "non-negative" in str(error), error
    else:
        raise AssertionError("negative play_count accepted")
    try:
        bulk_update([game()], ["g1"], {"play_count": "many"})
    except ValueError as error:
        assert "valid integer" in str(error), error
    else:
        raise AssertionError("non-numeric play_count accepted")

    # Stored tags from an import may not be strings; the tag editor crashed on
    # them with AttributeError before it changed anything.
    from catalog import apply_tag_changes
    dirty = {"tags": [1, None, "Keep", "  "]}
    assert apply_tag_changes(dirty, add=["New"]) is True
    assert dirty["tags"] == ["Keep", "New"], dirty
    assert bulk_update([{"game_id": "g1", "tags": [7, "Old"]}], ["g1"], {"tags_remove": ["Old"]}) == 1

    # Progress automation reads playtime and thresholds from stored/external
    # values; null or a non-numeric string must skip the rule, not raise.
    from datetime import datetime
    from catalog import apply_progress_automation
    settings = {"progress_automation_enabled": True, "progress_automation_play_minutes": "10",
                "progress_automation_idle_days": None}
    for playtime in (None, "12:30", 11 * 60, []):
        candidate = {"playtime_seconds": playtime, "progress": ""}
        apply_progress_automation(candidate, settings, now=datetime(2024, 2, 1))
    assert candidate["progress"] == "" or candidate["progress"] == "Playing"
    print("catalog bulk type checks: ok")


def _single_game_platform_patch_check():
    # FE-67: the Launch Doctor's ambiguous-platform chip used to POST the whole
    # record to /api/game, which re-validates `path` and rewrites structured
    # `notes`, `progress`, ratings, and the boolean flags. It now sends only the
    # field it changes through the bulk patch, so nothing else can move -- not even
    # for a game whose path no longer exists.
    games = [{
        "game_id": "g-1",
        "name": "Quake",
        "platform": "",
        "path": "/roms/definitely-missing.bin",
        "progress": "Playing",
        "rating": 4.5,
        "notes": [{"ts": "2026-01-02T10:00:00", "text": "keep me"}],
        "manual_sessions": [{"date": "2026-01-02", "seconds": 600, "note": ""}],
        "hidden": True,
    }]
    assert bulk_update(games, ["g-1"], {"platform": "PC"}) == 1
    game = games[0]
    assert game["platform"] == "PC", game
    assert game["notes"] == [{"ts": "2026-01-02T10:00:00", "text": "keep me"}], game["notes"]
    assert game["progress"] == "Playing", game["progress"]
    assert game["rating"] == 4.5, game["rating"]
    assert game["manual_sessions"] == [{"date": "2026-01-02", "seconds": 600, "note": ""}]
    assert game["hidden"] is True, game["hidden"]
    assert game["path"] == "/roms/definitely-missing.bin", game["path"]
    print("catalog single-game platform patch: ok")


if __name__ == "__main__":
    main()
    _f4_backlog_checks()
    _progress_automation_offset_timestamp_check()
    _progress_automation_respects_whitelist()
    _bulk_last_played_must_be_a_date()
    _price_paid_checks()
    _bulk_null_and_type_checks()
    _single_game_platform_patch_check()
