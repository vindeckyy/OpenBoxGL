#!/usr/bin/env python3
"""Settings projection round-trip (FE-12 / FE-14).

``public_settings`` has to emit every key the Settings form writes back. A key
missing from the projection makes ``openSettings()`` fall back to a hard-coded
default, and the next Save writes that default over the stored value: that is
how ``progress_values``, custom Gamescope presets, ``user_rating``/``manual``
badges, and the Move library source folder were lost.
"""
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from handlers.settings import _clean_badge_visibility, clean_settings  # noqa: E402
from pkg.state.cache import _public_settings_uncached  # noqa: E402

FORM_ROUND_TRIP_KEYS = (
    "library_root",
    "path_mode",
    "gamescope_custom_presets",
    "backlog_progress_suggest",
    "health_rescan",
    "media_manifest_enabled",
    "last_cloud_sync_error",
    "cloud_sync_beta",
    "progress_values",
)


def project(settings):
    """Project a settings object the way ``GET /api/settings`` does."""
    return _public_settings_uncached({"settings": settings})


def default_badges():
    """Read defaultBadges from static/util.js (the UI fallback whitelist)."""
    source = (ROOT / "static" / "util.js").read_text(encoding="utf-8")
    match = re.search(r"const defaultBadges = \[(.*?)\];", source, re.S)
    assert match, "defaultBadges not found in static/util.js"
    return re.findall(r"'([a-z_]+)'", match.group(1))


def test_projection_emits_every_form_round_trip_key():
    exposed = project({})
    missing = [key for key in FORM_ROUND_TRIP_KEYS if key not in exposed]
    assert not missing, f"public_settings omits form keys: {missing}"


def test_projection_defaults_match_the_backend_defaults():
    exposed = project({})
    assert exposed["library_root"] == ""
    assert exposed["path_mode"] == "absolute"
    assert exposed["gamescope_custom_presets"] == []
    assert exposed["backlog_progress_suggest"] is True
    assert exposed["health_rescan"] == "weekly"
    assert exposed["media_manifest_enabled"] is True
    assert exposed["last_cloud_sync_error"] == ""
    assert exposed["cloud_sync_beta"] is False
    assert exposed["progress_values"] == [
        "Unplayed", "Playing", "Paused", "Beaten", "Completed", "Mastered", "Abandoned",
    ]


def test_save_then_reopen_keeps_every_form_value():
    """FE-14: what a Save stores must come back on the next openSettings()."""
    presets = [{"name": "Deck 90", "width": 1280, "height": 800}]
    with tempfile.TemporaryDirectory() as tmp:
        stored = clean_settings({
            "library_root": tmp,
            "path_mode": "portable",
            "gamescope_custom_presets": presets,
            "backlog_progress_suggest": False,
            "health_rescan": "daily",
            "media_manifest_enabled": False,
            "progress_values": ["Playing", "Beaten"],
            "badge_visibility": ["user_rating", "manual"],
        })
        reopened = project(stored)
        assert reopened["library_root"] == str(Path(tmp).resolve())
        assert reopened["path_mode"] == "portable"
        assert reopened["gamescope_custom_presets"] == presets
        assert reopened["backlog_progress_suggest"] is False
        assert reopened["health_rescan"] == "daily"
        assert reopened["media_manifest_enabled"] is False
        assert reopened["progress_values"] == ["Playing", "Beaten"]
        assert reopened["badge_visibility"] == ["user_rating", "manual"]


def test_progress_values_whitelist_round_trips_through_the_form():
    """A missing #progressValues value posted ``progress_values: []`` on every save.

    The projection is what the form renders, so it has to echo the stored
    whitelist instead of falling back to an empty list.
    """
    stored = clean_settings({"progress_values": ["Playing", "Beaten"]})
    reopened = project(stored)
    # The form joins the list into the input, and collectSettings() splits it back.
    assert ", ".join(reopened["progress_values"]).split(", ") == ["Playing", "Beaten"]
    assert reopened["progress_values"], "progress_values must never project empty"


def test_every_default_badge_survives_a_save():
    """FE-14: user_rating/manual were rejected by both backends, so saving stripped them."""
    badges = default_badges()
    assert "user_rating" in badges and "manual" in badges
    assert _clean_badge_visibility({"badge_visibility": badges}) == badges
    assert project({"badge_visibility": badges})["badge_visibility"] == badges


def test_unknown_badge_is_still_rejected():
    for bad in (["nope"], ["favorite", "nope"], "favorite"):
        try:
            _clean_badge_visibility({"badge_visibility": bad})
        except ValueError as error:
            assert "known badge names" in str(error)
        else:
            raise AssertionError(f"badge visibility accepted: {bad!r}")


def test_index_html_has_a_checkbox_for_every_default_badge():
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    missing = [
        badge for badge in default_badges()
        if f'data-badge-setting="{badge}"' not in html
    ]
    assert not missing, f"index.html has no checkbox for: {missing}"


def test_move_wizard_sends_the_projected_library_root():
    """FE-12: without a source folder the wizard always posted old_root: ''."""
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    storage = (ROOT / "static" / "library_storage.js").read_text(encoding="utf-8")
    settings_js = (ROOT / "static" / "settings.js").read_text(encoding="utf-8")
    assert 'id="libraryMoveSource"' in html, "Move library needs a source folder input"
    assert "$('libraryMoveSource').value.trim()" in storage, "old_root must come from the input"
    assert re.search(
        r"\$\('libraryMoveSource'\)\.value\s*=\s*AppState\.appSettings\.library_root",
        settings_js,
    ), "openSettings() must prefill the source folder with library_root"
    assert "await refresh();" in storage, "applyLibraryMove() must reload the library"


def test_open_settings_populates_the_progress_values_whitelist():
    settings_js = (ROOT / "static" / "settings.js").read_text(encoding="utf-8")
    assert re.search(
        r"\$\('progressValues'\)\.value\s*=\s*\(AppState\.appSettings\.progress_values",
        settings_js,
    ), "openSettings() never fills #progressValues, so a save posts an empty list"


if __name__ == "__main__":
    tests = sorted(
        (name, obj)
        for name, obj in list(globals().items())
        if name.startswith("test_") and callable(obj)
    )
    failures = 0
    for name, test in tests:
        try:
            test()
            print(f"PASS {name}")
        except AssertionError as e:
            print(f"FAIL {name}: {e}")
            failures += 1
    if failures:
        print(f"SOME FAIL ({failures} of {len(tests)})")
        raise SystemExit(1)
    print(f"ALL PASS ({len(tests)} tests)")
