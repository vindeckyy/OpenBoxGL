#!/usr/bin/env python3
"""Tests for the per-game story projection (1.12.0)."""

import contextlib
import os
import sys
import time
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from pkg.parity.parity_story import game_story  # noqa: E402


def _require_tzset():
    if not hasattr(time, "tzset"):
        raise unittest.SkipTest("requires POSIX time.tzset")


@contextlib.contextmanager
def _fixed_tz(name):
    """Pin the process local timezone for the test; restored on exit."""
    _require_tzset()
    old = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


def _local_day_key(iso_value):
    """Local day key with full ISO semantics: aware -> local, naive -> local.

    Mirrors the story-view frontend contract (static/library.js localDayKey):
    a late-night aware moment must group with the naive session of the same
    local day, not with the UTC date its raw string prefix suggests.
    """
    text = str(iso_value or "")
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return text[:10]
    if dt.tzinfo is not None:
        dt = dt.astimezone()
    return dt.date().isoformat()


def _state():
    return {
        "games": [
            {
                "game_id": "g-1", "name": "Quake", "platform": "PC",
                "added_at": "2026-01-10T10:00:00", "progress": "Beaten",
                "playtime_seconds": 7200, "last_played": "2026-02-01T20:00:00",
                "play_count": 2,
                "moments": [
                    {"moment_id": "m-1", "title": "First frag", "note": "nice",
                     "created_at": "2026-01-15T21:00:00"},
                ],
            },
        ],
        "history": [
            {"game_id": "g-1", "game": "Quake", "started": "2026-01-12T18:00:00", "seconds": 3600},
            {"game_id": "g-1", "game": "Quake", "started": "2026-02-01T19:00:00", "seconds": 3600},
            {"game_id": "other", "game": "Doom", "started": "2026-01-20T10:00:00", "seconds": 600},
        ],
    }


def test_events_ordered_and_complete():
    story = game_story(_state(), _state()["games"][0])
    kinds = [event["kind"] for event in story["events"]]
    assert kinds[0] == "added"
    assert "first_played" in kinds
    assert "moment" in kinds
    assert "progress" in kinds
    # timestamps are non-decreasing
    stamps = [event["at"] for event in story["events"]]
    assert stamps == sorted(stamps)
    assert story["totals"]["sessions"] == 2
    assert story["totals"]["playtime_seconds"] == 7200


def test_milestones_from_journal():
    story = game_story(_state(), _state()["games"][0])
    milestones = [e for e in story["events"] if e["kind"] == "milestone"]
    # 7200s total crosses the 1h mark via journal; 5h not reached.
    assert any(e["title"] == "1h played" for e in milestones)
    assert not any(e["title"] == "5h played" for e in milestones)


def test_legacy_history_fallback_by_name():
    state = _state()
    for row in state["history"]:
        row.pop("game_id", None)
    story = game_story(state, state["games"][0])
    assert story["totals"]["sessions"] == 2  # Doom row excluded by name


def test_keyed_rows_do_not_leak_into_unkeyed_game():
    """A game record without game_id must not claim rows that carry one.

    Regression: the old match skipped the id check when the game had no id,
    so any keyed row (even a same-named other game) leaked into the story.
    """
    state = _state()
    game = {"name": "Quake", "platform": "PC"}  # no game_id
    story = game_story(state, game)
    assert story["totals"]["sessions"] == 0


def test_empty_game():
    story = game_story({"games": [], "history": []}, {"game_id": "x", "name": "Ghost"})
    assert story["events"] == []
    assert story["totals"]["sessions"] == 0


def test_imported_playtime_milestone():
    state = _state()
    state["history"] = []  # playtime came from an import, not the journal
    story = game_story(state, state["games"][0])
    assert any(e["kind"] == "milestone" and e["title"] == "1h played" for e in story["events"])


def _milestones(story):
    return [(e["at"], e["title"]) for e in story["events"] if e["kind"] == "milestone"]


def _progress_events(story):
    return [(e["at"], e["title"]) for e in story["events"] if e["kind"] == "progress"]


def test_manual_playtime_counts_as_playtime_sessions_and_milestones():
    """PP-232: hand-entered playtime used to read as 0s / 0 sessions / no marks."""
    game = {
        "game_id": "m-1", "name": "Manual", "playtime_seconds": 0,
        "manual_playtime_seconds": 180000,
        "manual_sessions": [{"date": "2026-03-01", "seconds": 180000, "note": ""}],
        "last_played": "2026-04-01T10:00:00",
    }
    story = game_story({"history": []}, game)
    assert story["totals"]["playtime_seconds"] == 180000
    assert story["totals"]["sessions"] == 1
    marks = _milestones(story)
    # The manual row alone crosses every mark, dated at the row's own date.
    for label in ("1h played", "5h played", "10h played", "25h played", "50h played"):
        assert ("2026-03-01", label) in marks, (label, marks)
    assert not any(title == "100h played" for _, title in marks)


def test_manual_sessions_alone_supply_the_playtime_total():
    """A raw state record carries only ``manual_sessions``, not the derived total."""
    game = {
        "game_id": "m-1", "name": "Manual", "playtime_seconds": 0,
        "manual_sessions": [{"date": "2026-03-01", "seconds": 3600, "note": "imported"}],
    }
    story = game_story({"history": []}, game)
    assert story["totals"]["playtime_seconds"] == 3600
    assert story["totals"]["sessions"] == 1
    assert _milestones(story) == [("2026-03-01", "1h played")]


def test_journal_milestones_do_not_need_playtime_seconds():
    """``playtime_seconds`` == 0 must not suppress journal milestone crossings."""
    state = {"history": [
        {"game_id": "j-1", "started": "2026-01-01T10:00:00", "seconds": 4000},
    ]}
    story = game_story(state, {"game_id": "j-1", "name": "Journal", "playtime_seconds": 0})
    assert _milestones(story) == [("2026-01-01T10:00:00", "1h played")]


def test_negative_session_seconds_are_clamped():
    """PP-276: a negative duration is not playtime.

    The row used to decrement the milestone running total (so the 1h mark of the
    positive row never fired) and, because a negative float is truthy, formatted
    the first-played detail as ``-1.0h``. Rust clamps too.
    """
    state = {"history": [
        {"game_id": "n-1", "started": "2026-01-01T20:00:00", "seconds": -3600},
        {"game_id": "n-1", "started": "2026-01-02T20:00:00", "seconds": 3600},
    ]}
    game = {"game_id": "n-1", "name": "Clamp", "platform": "SNES"}
    story = game_story(state, game)

    first_played = next(e for e in story["events"] if e["kind"] == "first_played")
    assert first_played["at"] == "2026-01-01T20:00:00"
    assert first_played["detail"] == ""
    assert _milestones(story) == [("2026-01-02T20:00:00", "1h played")]
    assert story["totals"]["playtime_seconds"] == 0
    assert story["totals"]["sessions"] == 2

    # A negative manual row is dropped by `normalize_manual_sessions` (both
    # layers), so it can neither add playtime nor claim a first session.
    manual = {
        "game_id": "n-2", "name": "Manual", "playtime_seconds": 0,
        "manual_sessions": [{"date": "2026-02-01", "seconds": -1800}],
    }
    manual_story = game_story({"history": []}, manual)
    assert manual_story["totals"]["playtime_seconds"] == 0
    assert _milestones(manual_story) == []
    assert manual_story["totals"]["sessions"] == 0
    assert all(e["kind"] != "first_played" for e in manual_story["events"])
    for junk in (True, False, "3600", None, [], {}, float("nan"), float("inf")):
        junk_state = {"history": [
            {"game_id": "n-3", "started": "2026-03-01T20:00:00", "seconds": junk},
            {"game_id": "n-3", "started": "2026-03-02T20:00:00", "seconds": 3600},
        ]}
        junk_story = game_story(junk_state, {"game_id": "n-3", "name": "Junk"})
        assert _milestones(junk_story) == [("2026-03-02T20:00:00", "1h played")], junk
        assert junk_story["totals"]["playtime_seconds"] == 0, junk


def test_progress_matching_is_case_insensitive_and_uses_completed_at():
    for progress in ("Beaten", "beaten", " Completed ", "Completed (100%)", "Mastered - NG+"):
        game = {
            "game_id": "p-1", "name": "Progress", "progress": progress,
            "completed_at": "2026-02-02T10:00:00",
            "last_played": "2026-03-03T10:00:00",
        }
        story = game_story({"history": []}, game)
        assert _progress_events(story) == [("2026-02-02T10:00:00", progress.strip())], progress

    # Unfinished states stay silent, and last_played stands in when the record
    # never stored a completion date.
    for progress in ("Playing", "Abandoned", "", "Unplayed"):
        game = {"game_id": "p-2", "name": "P", "progress": progress,
                "last_played": "2026-03-03T10:00:00"}
        assert _progress_events(game_story({"history": []}, game)) == [], progress
    undated = {"game_id": "p-3", "name": "Undated", "progress": "Beaten",
               "last_played": "2026-03-03T10:00:00"}
    assert _progress_events(game_story({"history": []}, undated)) == [
        ("2026-03-03T10:00:00", "Beaten")]


def _tz_state():
    """Mixed aware + naive timestamps sharing one local day.

    The moment is 23:30 local (EDT), stored the way handlers/moments.py
    stores it — UTC-aware, i.e. 03:30 UTC the next day. The 23:00 session
    is a naive local stamp. Raw UTC slicing would file the moment under
    2026-09-22 while the session sits on 2026-09-21.
    """
    return {
        "games": [
            {
                "game_id": "g-tz", "name": "TZ Quest", "platform": "PC",
                "added_at": "2026-09-01T10:00:00",
                "moments": [
                    {"moment_id": "m-tz", "title": "Late night frag",
                     "created_at": "2026-09-22T03:30:00+00:00"},
                ],
            },
        ],
        "history": [
            {"game_id": "g-tz", "game": "TZ Quest", "started": "2026-09-20T10:00:00", "seconds": 600},
            {"game_id": "g-tz", "game": "TZ Quest", "started": "2026-09-21T23:00:00", "seconds": 1200},
        ],
    }


def test_mixed_aware_naive_ordering():
    """An aware moment sorts by its true instant against naive sessions."""
    with _fixed_tz("America/New_York"):  # EDT (-04:00) in September
        story = game_story(_tz_state(), _tz_state()["games"][0])
    kinds = [event["kind"] for event in story["events"]]
    # added < first_played (09-20) < longest session (09-21 23:00 naive,
    # 03:00Z) < moment (09-21 23:30 EDT stored as 09-22 03:30Z).
    assert kinds == ["added", "first_played", "session", "moment"], kinds
    stamps = [event["at"] for event in story["events"]]
    assert stamps == sorted(stamps)
    assert story["totals"]["sessions"] == 2


def test_mixed_aware_naive_share_local_day():
    """A late-night aware moment groups with the naive session of the same local day."""
    with _fixed_tz("America/New_York"):  # EDT (-04:00) in September
        story = game_story(_tz_state(), _tz_state()["games"][0])
        # Contract vectors shared with the frontend localDayKey: the moment's
        # stored UTC instant and the naive session both key to 2026-09-21.
        assert _local_day_key("2026-09-22T03:30:00+00:00") == "2026-09-21"
        assert _local_day_key("2026-09-21T23:30:00-04:00") == "2026-09-21"
        assert _local_day_key("2026-09-21T23:00:00") == "2026-09-21"
        moment_days = [_local_day_key(e["at"]) for e in story["events"] if e["kind"] == "moment"]
        session_days = [_local_day_key(e["at"]) for e in story["events"] if e["kind"] == "session"]
        assert moment_days == session_days == ["2026-09-21"]


if __name__ == "__main__":
    skipped = 0
    for name, fn in sorted({k: v for k, v in globals().items() if k.startswith("test_")}.items()):
        try:
            fn()
        except unittest.SkipTest as exc:
            skipped += 1
            print(f"skip {name}: {exc}")
            continue
        print(f"ok {name}")
    print(f"all tests passed ({skipped} skipped)")
