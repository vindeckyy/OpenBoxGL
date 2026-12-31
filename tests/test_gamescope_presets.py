#!/usr/bin/env python3
"""Tests for gamescope presets and MangoHud support (1.7.2)."""

import os
import sys
from pathlib import Path

def _repo_root() -> Path:
    candidate = Path(__file__).resolve().parent
    if (candidate / "runtime_modules.txt").is_file():
        return candidate
    if (candidate.parent / "runtime_modules.txt").is_file():
        return candidate.parent
    return candidate

ROOT = _repo_root()
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from pkg.parity.parity_gamescope import (  # noqa: E402
    GAMESCOPE_PRESETS,
    get_gamescope_preset,
    list_gamescope_presets,
    merge_gamescope_preset,
    apply_mangohud_env,
    is_mangohud_available,
    scrubbed_env,
)


def test_presets_exist():
    """GAMESCOPE_PRESETS must have at least 5 presets."""
    assert len(GAMESCOPE_PRESETS) >= 5, f"Too few presets: {len(GAMESCOPE_PRESETS)}"
    for name, preset in GAMESCOPE_PRESETS.items():
        assert "label" in preset, f"Preset {name} missing label"
        assert "args" in preset, f"Preset {name} missing args"
        assert isinstance(preset["args"], list), f"Preset {name} args not a list"


def test_get_preset_valid():
    """get_gamescope_preset() should return the preset for a valid name."""
    preset = get_gamescope_preset("deck")
    assert preset is not None, "deck preset not found"
    assert "label" in preset
    assert "args" in preset
    assert "-W" in preset["args"], "deck preset should have -W flag"


def test_get_preset_invalid():
    """get_gamescope_preset() should return None for invalid names."""
    assert get_gamescope_preset("nonexistent") is None
    assert get_gamescope_preset("") is None
    assert get_gamescope_preset(None) is None


def test_get_preset_case_insensitive():
    """get_gamescope_preset() should be case-insensitive."""
    preset = get_gamescope_preset("DECK")
    assert preset is not None, "Case-insensitive lookup failed"
    preset = get_gamescope_preset("Deck")
    assert preset is not None


def test_list_presets():
    """list_gamescope_presets() should return [name, label] pairs."""
    presets = list_gamescope_presets()
    assert len(presets) == len(GAMESCOPE_PRESETS)
    for pair in presets:
        assert isinstance(pair, list) or isinstance(pair, tuple)
        assert len(pair) == 2
        name, label = pair
        assert isinstance(name, str)
        assert isinstance(label, str)
        assert name in GAMESCOPE_PRESETS


def test_merge_preset():
    """merge_gamescope_preset() should return preset args plus extras."""
    args = merge_gamescope_preset("deck", ["--immediate-flips"])
    assert "-W" in args, "Preset args missing"
    assert "--immediate-flips" in args, "Extra args missing"


def test_merge_preset_invalid():
    """merge_gamescope_preset() should return empty list for invalid preset."""
    assert merge_gamescope_preset("nonexistent") == []
    assert merge_gamescope_preset("") == []


def test_merge_preset_no_extras():
    """merge_gamescope_preset() should work without extra args."""
    args = merge_gamescope_preset("1080p")
    assert len(args) > 0
    assert "-W" in args


def test_apply_mangohud_enabled():
    """apply_mangohud_env() should set MANGOHUD=1 when enabled."""
    env = apply_mangohud_env({"PATH": "/usr/bin"}, enabled=True)
    assert env["MANGOHUD"] == "1"
    assert "MANGOHUD_CONFIG" in env
    assert env["PATH"] == "/usr/bin"  # original preserved


def test_apply_mangohud_disabled():
    """apply_mangohud_env() should remove MANGOHUD keys when disabled."""
    env = apply_mangohud_env({"PATH": "/usr/bin", "MANGOHUD": "1", "MANGOHUD_CONFIG": "x"}, enabled=False)
    assert "MANGOHUD" not in env
    assert "MANGOHUD_CONFIG" not in env
    assert env["PATH"] == "/usr/bin"


def test_custom_preset_resolution():
    """get_gamescope_preset() should resolve custom presets and build args."""
    custom = [{"name": "My Deck", "width": 1920, "height": 1080, "fsr": True, "fsr_sharpness": 3}]
    preset = get_gamescope_preset("my deck", custom_presets=custom)
    assert preset is not None and preset.get("custom") is True, "custom preset not resolved"
    assert preset["args"][:6] == ["-W", "1920", "-H", "1080", "-F", "fsr"], preset["args"]
    assert "--fsr-sharpness" in preset["args"] and "3" in preset["args"]
    assert get_gamescope_preset("deck", custom_presets=custom)["custom"] is False


def test_custom_preset_shadows_stock_name():
    """A custom preset named like a stock one must win."""
    custom = [{"name": "deck", "width": 640, "height": 480, "borderless": True}]
    preset = get_gamescope_preset("deck", custom_presets=custom)
    assert preset is not None and preset.get("custom") is True
    assert preset["args"] == ["-W", "640", "-H", "480", "-b"], preset["args"]


def test_custom_preset_full_args():
    """All custom preset knobs map to gamescope flags."""
    custom = [{
        "name": "full", "width": 2560, "height": 1440, "inner_width": 1920, "inner_height": 1080,
        "refresh": 120, "integer": True, "borderless": True, "extra_args": ["--adaptive-sync"],
    }]
    args = get_gamescope_preset("full", custom_presets=custom)["args"]
    assert args[:8] == ["-W", "2560", "-H", "1440", "-w", "1920", "-h", "1080"], args
    assert args[8:10] == ["-r", "120"]
    assert ["-F", "integer", "-b", "--adaptive-sync"] == args[10:], args


def test_custom_preset_garbage_values_degrade_safely():
    """Non-numeric knobs are ignored instead of raising."""
    custom = [{"name": "broken", "width": "abc", "height": None, "fsr": True}]
    preset = get_gamescope_preset("broken", custom_presets=custom)
    assert preset is not None and preset["args"] == ["-F", "fsr", "--fsr-sharpness", "2"], preset["args"]


def test_list_presets_includes_custom():
    """list_gamescope_presets() should append custom presets with a custom label."""
    custom = [{"name": "Deck 90Hz", "refresh": 90}]
    items = list_gamescope_presets(custom)
    assert ["deck", "Steam Deck"] in items
    assert ["Deck 90Hz", "Deck 90Hz (custom)"] in items


def test_merge_preset_custom():
    """merge_gamescope_preset() merges custom preset args with extras."""
    custom = [{"name": "c", "width": 1280, "height": 720}]
    args = merge_gamescope_preset("c", extra_args=["-e"], custom_presets=custom)
    assert args == ["-W", "1280", "-H", "720", "-e"], args
    assert merge_gamescope_preset("missing-custom", custom_presets=custom) == []


def test_string_extra_args_are_split_not_iterated_per_character():
    """A saved preset may hold `extra_args` as one string; `"-f"` is one flag."""
    custom = [{"name": "strargs", "extra_args": "-f --adaptive-sync"}]
    assert get_gamescope_preset("strargs", custom_presets=custom)["args"] == ["-f", "--adaptive-sync"]
    # `--` ends gamescope's own parsing, so it is never forwarded.
    as_list = [{"name": "dashdash", "extra_args": ["-f", "--", "-g"]}]
    assert get_gamescope_preset("dashdash", custom_presets=as_list)["args"] == ["-f", "-g"]
    as_string = [{"name": "dashdash", "extra_args": "-f -- -g"}]
    assert get_gamescope_preset("dashdash", custom_presets=as_string)["args"] == ["-f", "-g"]
    # merge_gamescope_preset takes the same shape and must not split per character.
    assert merge_gamescope_preset("deck", extra_args="-e")[-1] == "-e"


def test_apply_mangohud_default_env():
    """apply_mangohud_env() should use os.environ when env is None."""
    env = apply_mangohud_env(None, enabled=True)
    assert env["MANGOHUD"] == "1"
    # Should not modify os.environ
    assert "MANGOHUD" not in os.environ or os.environ.get("MANGOHUD") != "1"


def test_apply_mangohud_no_modify_original():
    """apply_mangohud_env() should not modify the input dict."""
    original = {"PATH": "/usr/bin"}
    env = apply_mangohud_env(original, enabled=True)
    assert "MANGOHUD" not in original, "Original dict was modified"
    assert env["MANGOHUD"] == "1"


def test_is_mangohud_available():
    """is_mangohud_available() should return a bool."""
    result = is_mangohud_available()
    assert isinstance(result, bool)


def test_is_mangohud_available_with_fake_which():
    """is_mangohud_available() should use the provided which function."""
    assert is_mangohud_available(which=lambda name: "/usr/bin/mangohud") is True
    assert is_mangohud_available(which=lambda name: None) is False


def test_scrubbed_env_drops_credentials_keeps_launch_vars():
    """scrubbed_env() must drop secrets and keep PATH/HOME/DISPLAY (RH-07)."""
    source = {
        "PATH": "/usr/local/bin:/usr/bin",
        "HOME": "/home/gamer",
        "DISPLAY": ":0",
        "WAYLAND_DISPLAY": "wayland-0",
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "LANG": "en_US.UTF-8",
        "OPENBOX_TOKEN": "server-token",
        "OPENBOX_DATA_DIR": "/home/gamer/.local/share/openbox",
        "RETROACHIEVEMENTS_API_KEY": "ra-key",
        "IGDB_CLIENT_SECRET": "igdb-secret",
        "EMUMOVIES_PASSWORD": "emu-password",
        "SCREENSCRAPER_DEV_PASSWORD": "ss-dev-password",
        "STEAMGRIDDB_API_KEY": "sgdb-key",
        "GITHUB_TOKEN": "gh-token",
        "GAMEYFIN_PASSWORD": "gameyfin-password",
        "DISCORD_WEBHOOK_URL": "https://discord.example/hook",
        "MY_VENDOR_API_KEY": "vendor-key",
    }
    env = scrubbed_env(source)
    for kept in ("PATH", "HOME", "DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "LANG"):
        assert env.get(kept) == source[kept], f"{kept} must survive the scrub"
    for dropped in (
        "OPENBOX_TOKEN", "OPENBOX_DATA_DIR", "RETROACHIEVEMENTS_API_KEY",
        "IGDB_CLIENT_SECRET", "EMUMOVIES_PASSWORD", "SCREENSCRAPER_DEV_PASSWORD",
        "STEAMGRIDDB_API_KEY", "GITHUB_TOKEN", "GAMEYFIN_PASSWORD",
        "DISCORD_WEBHOOK_URL", "MY_VENDOR_API_KEY",
    ):
        assert dropped not in env, f"{dropped} must not reach a launched child"
    assert "OPENBOX_TOKEN" in source, "scrubbed_env() must not modify its input"


def test_scrubbed_env_defaults_to_process_environment():
    """scrubbed_env() with no argument copies os.environ without the token."""
    original = os.environ.get("OPENBOX_TOKEN")
    os.environ["OPENBOX_TOKEN"] = "server-token"
    try:
        env = scrubbed_env()
    finally:
        if original is None:
            os.environ.pop("OPENBOX_TOKEN", None)
        else:
            os.environ["OPENBOX_TOKEN"] = original
    assert "OPENBOX_TOKEN" not in env
    assert env.get("PATH") == os.environ.get("PATH")



def test_deck_preset_has_fsr():
    """Steam Deck preset should use FSR upscaling."""
    preset = get_gamescope_preset("deck")
    assert "-F" in preset["args"]
    fsr_idx = preset["args"].index("-F")
    assert preset["args"][fsr_idx + 1] == "fsr"


def test_all_presets_have_unique_labels():
    """All preset labels should be unique."""
    labels = [preset["label"] for preset in GAMESCOPE_PRESETS.values()]
    assert len(labels) == len(set(labels)), "Duplicate preset labels"


def run_all_tests():
    tests = [
        test_presets_exist,
        test_get_preset_valid,
        test_get_preset_invalid,
        test_get_preset_case_insensitive,
        test_list_presets,
        test_merge_preset,
        test_merge_preset_invalid,
        test_merge_preset_no_extras,
        test_apply_mangohud_enabled,
        test_apply_mangohud_disabled,
        test_apply_mangohud_default_env,
        test_apply_mangohud_no_modify_original,
        test_is_mangohud_available,
        test_is_mangohud_available_with_fake_which,
        test_scrubbed_env_drops_credentials_keeps_launch_vars,
        test_scrubbed_env_defaults_to_process_environment,
        test_deck_preset_has_fsr,
        test_all_presets_have_unique_labels,
        test_custom_preset_resolution,
        test_custom_preset_shadows_stock_name,
        test_custom_preset_full_args,
        test_custom_preset_garbage_values_degrade_safely,
        test_list_presets_includes_custom,
        test_merge_preset_custom,
        test_string_extra_args_are_split_not_iterated_per_character,
    ]
    failures = 0
    for test in tests:
        try:
            test()
            print(f"PASS {test.__name__}")
        except AssertionError as e:
            print(f"FAIL {test.__name__}: {e}")
            failures += 1
        except Exception as e:
            print(f"ERROR {test.__name__}: {e}")
            failures += 1
    if failures:
        print(f"\n{failures} test(s) failed")
        return 1
    print(f"\nALL PASS ({len(tests)} tests)")
    return 0


if __name__ == "__main__":
    sys.exit(run_all_tests())
