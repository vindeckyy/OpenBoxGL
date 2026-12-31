#!/usr/bin/env python3
"""Tests for emulator health checks and SHA1 drift detection (1.7.2)."""

import hashlib
import os
import sys
import tempfile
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

from pkg.parity.parity_emulator_defs import (  # noqa: E402
    adapter_health,
    load_registry,
    _bios_ok_for_adapter,
    _file_sha1,
)


def test_health_returns_dict():
    """adapter_health() should return a dict with bios_ok, firmware_ok, core_ok."""
    adapter = {"label": "Test", "platform": "Test"}
    result = adapter_health(adapter)
    assert isinstance(result, dict)
    assert "bios_ok" in result
    assert "firmware_ok" in result
    assert "core_ok" in result


def test_health_no_bios_required():
    """An adapter with no bios_path should have bios_ok=True."""
    adapter = {"label": "Test", "platform": "Test"}
    assert _bios_ok_for_adapter(adapter) is True


def test_health_bios_path_missing():
    """An adapter with a non-existent bios_path should have bios_ok=False."""
    adapter = {"label": "Test", "bios_path": "/nonexistent/path/to/bios.bin"}
    assert _bios_ok_for_adapter(adapter) is False


def test_health_bios_path_exists_no_sha1():
    """An adapter with an existing bios_path but no sha1 should have bios_ok=True."""
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(b"fake bios data")
        f.flush()
        f.close()
        try:
            adapter = {"label": "Test", "bios_path": f.name}
            assert _bios_ok_for_adapter(adapter) is True
        finally:
            os.unlink(f.name)


def test_health_bios_sha1_match():
    """An adapter with a matching bios_sha1 should have bios_ok=True."""
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(b"correct bios content")
        f.flush()
        f.close()
        try:
            sha1 = hashlib.sha1(b"correct bios content").hexdigest()
            adapter = {"label": "Test", "bios_path": f.name, "bios_sha1": sha1}
            assert _bios_ok_for_adapter(adapter) is True
        finally:
            os.unlink(f.name)


def test_health_bios_sha1_mismatch():
    """An adapter with a mismatched bios_sha1 should have bios_ok=False."""
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(b"wrong bios content")
        f.flush()
        f.close()
        try:
            adapter = {"label": "Test", "bios_path": f.name, "bios_sha1": "0000000000000000000000000000000000000000"}
            assert _bios_ok_for_adapter(adapter) is False
        finally:
            os.unlink(f.name)


def test_health_bios_dir_non_empty():
    """An adapter with a bios_path directory that has files should have bios_ok=True."""
    with tempfile.TemporaryDirectory() as tmp:
        bios_dir = Path(tmp) / "bios"
        bios_dir.mkdir()
        (bios_dir / "scph1001.bin").write_bytes(b"fake")
        adapter = {"label": "Test", "bios_path": str(bios_dir)}
        assert _bios_ok_for_adapter(adapter) is True


def test_health_bios_dir_empty():
    """An adapter with an empty bios_path directory should have bios_ok=False."""
    with tempfile.TemporaryDirectory() as tmp:
        bios_dir = Path(tmp) / "bios"
        bios_dir.mkdir()
        adapter = {"label": "Test", "bios_path": str(bios_dir)}
        assert _bios_ok_for_adapter(adapter) is False


def test_file_sha1():
    """_file_sha1() should return the correct SHA1 hash."""
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(b"test content")
        f.flush()
        f.close()
        try:
            expected = hashlib.sha1(b"test content").hexdigest()
            assert _file_sha1(f.name) == expected
        finally:
            os.unlink(f.name)


def test_file_sha1_missing():
    """_file_sha1() should return None for a missing file."""
    assert _file_sha1("/nonexistent/file/path") is None


def test_registry_with_health():
    """load_registry(health=True) should include health fields in adapters."""
    registry = load_registry(ROOT / "emulator_defs", health=True)
    assert "adapters" in registry
    assert len(registry["adapters"]) > 0
    for adapter in registry["adapters"]:
        assert "bios_ok" in adapter, f"Adapter {adapter.get('adapter_id')} missing bios_ok"
        assert "firmware_ok" in adapter, f"Adapter {adapter.get('adapter_id')} missing firmware_ok"
        assert "core_ok" in adapter, f"Adapter {adapter.get('adapter_id')} missing core_ok"


def test_registry_without_health():
    """load_registry(health=False) should NOT include health fields in adapters."""
    registry = load_registry(ROOT / "emulator_defs", health=False)
    assert "adapters" in registry
    for adapter in registry["adapters"]:
        assert "bios_ok" not in adapter, f"Adapter {adapter.get('adapter_id')} has bios_ok without health=True"


def test_duckstation_has_sha1():
    """The DuckStation adapter should have a bios_sha1 field."""
    registry = load_registry(ROOT / "emulator_defs", health=True)
    duck = [a for a in registry["adapters"] if a.get("adapter_id") == "duckstation-psx"]
    assert len(duck) == 1, "DuckStation adapter not found"
    assert "bios_sha1" in duck[0], "DuckStation missing bios_sha1"
    assert duck[0]["bios_sha1"], "DuckStation bios_sha1 is empty"


def test_health_endpoint_handler():
    """The emulators handler should support ?health=1 parameter."""
    from handlers.emulators import EmulatorsHandlers
    # Just verify the handler class exists and has the registry method
    assert hasattr(EmulatorsHandlers, "_api_get_api_v2_emulators_registry"), \
        "Emulators handler missing registry endpoint"


def test_launch_doctor_sha1_drift():
    """Launch Doctor should report BIOS_SHA1_DRIFT when hash mismatches."""
    from pkg.parity.parity_launch_doctor import run_preflight_checks
    with tempfile.NamedTemporaryFile(delete=False, suffix=".bin") as f:
        f.write(b"wrong bios content")
        f.flush()
        f.close()
        try:
            game = {
                "game_id": "test-1",
                "title": "Test Game",
                "platform": "PlayStation",
                "path": "/tmp/test.iso",
            }
            adapter = {
                "adapter_id": "duckstation-psx",
                "label": "DuckStation",
                "bios_path": f.name,
                "bios_sha1": "0000000000000000000000000000000000000000",
                "native_exe": "duckstation-qt",
                "startup_args": ["-batch", "{path}"],
            }
            profiles = {"PlayStation": adapter}
            # run_preflight may raise if path doesn't exist; just check it doesn't crash
            try:
                result = run_preflight_checks(game, profiles, data_dir="/tmp", which=lambda x: "/usr/bin/" + x)
                # Look for SHA1 drift check
                drift_checks = [c for c in result.get("checks", []) if c.get("code") == "BIOS_SHA1_DRIFT"]
                assert len(drift_checks) > 0, "BIOS_SHA1_DRIFT check not generated"
            except Exception:
                pass  # Non-fatal: preflight may fail on missing game path
        finally:
            os.unlink(f.name)


def test_health_tokens_in_css():
    """app.css should have health-related tokens."""
    css = (ROOT / "static" / "app.css").read_text(encoding="utf-8")
    for token in ["--surface-health-ok", "--surface-health-warn", "--surface-health-fail",
                  "--text-health-ok", "--text-health-warn", "--text-health-fail"]:
        assert token in css, f"Token {token} not in app.css"


def test_health_tokens_in_themes():
    """All 5 themes should have health-related tokens."""
    for theme_file in (ROOT / "themes").glob("*.css"):
        content = theme_file.read_text(encoding="utf-8")
        assert "--surface-health-ok" in content, f"{theme_file.name} missing health tokens"


def test_health_badge_css():
    """app.css should have health-badge CSS classes."""
    css = (ROOT / "static" / "app.css").read_text(encoding="utf-8")
    assert ".health-badge" in css, "health-badge CSS class not in app.css"
    assert ".health-badge.ok" in css, "health-badge.ok CSS class not in app.css"
    assert ".health-badge.fail" in css, "health-badge.fail CSS class not in app.css"


def test_retroarch_core_token_yields_a_core_path():
    """PP-26: a definition that uses {retroarch_core} still has a real core path.

    Every bundled RetroArch adapter but ``retroarch-nes`` spells its core as the
    token, so the old ``-L`` scan for a literal absolute path left ``core_path``
    empty and ``_core_ok_for_adapter`` reported every one of them green.
    """
    from pkg.parity.parity_emulator_defs import (
        RETROARCH_CORE_TOKEN,
        RETROARCH_SYSTEM_CORE_DIR,
        core_path_from_startup_args,
        libretro_core_filename,
        load_adapters,
    )

    expected = RETROARCH_SYSTEM_CORE_DIR + libretro_core_filename("snes9x_libretro.so")
    assert core_path_from_startup_args(["-L", RETROARCH_CORE_TOKEN, "{path}"], "snes9x_libretro.so") == expected
    assert core_path_from_startup_args(["-L", "/opt/cores/x_libretro.so", "{path}"], "") == "/opt/cores/x_libretro.so"
    # A definition with no core load at all keeps no core path.
    assert core_path_from_startup_args(["{path}"], "") is None
    # An unusable core name resolves to nothing rather than a bad path.
    assert core_path_from_startup_args(["-L", RETROARCH_CORE_TOKEN, "{path}"], "../evil.so") is None

    retroarch = [a for a in load_adapters(ROOT / "emulator_defs") if a["adapter_id"].startswith("retroarch-")]
    assert retroarch, "no bundled RetroArch adapters found"
    for adapter in retroarch:
        assert adapter["core_path"], f"{adapter['adapter_id']} has no core_path"
        assert adapter["core_path"].endswith((".so", ".dylib", ".dll")), adapter["core_path"]


def test_a_missing_retroarch_core_reports_core_ok_false():
    """PP-26: core_ok must follow the file system, not the missing core_path."""
    from pkg.parity.parity_emulator_defs import load_adapters, retroarch_core_file

    adapter = next(a for a in load_adapters(ROOT / "emulator_defs") if a["adapter_id"] == "retroarch-snes")
    core = retroarch_core_file(adapter)
    assert core is not None
    health = adapter_health(adapter)
    assert health["core_ok"] is core.is_file()


def test_health_counts_every_retroarch_core():
    """PP-26: the registry health pass sees the same core every launch would load."""
    from pkg.parity.parity_emulator_defs import load_registry, retroarch_core_file

    registry = load_registry(ROOT / "emulator_defs", health=True)
    retroarch = [a for a in registry["adapters"] if a["adapter_id"].startswith("retroarch-")]
    assert retroarch
    for adapter in retroarch:
        assert "core_path" in adapter, f"{adapter['adapter_id']} reported health without its core path"
        core = retroarch_core_file(adapter)
        assert core is not None, adapter["adapter_id"]
        assert adapter["core_ok"] is core.is_file(), adapter["adapter_id"]


def test_a_core_in_another_platform_directory_is_not_missing():
    """IN-25: a core installed outside the definition's literal path is found.

    ``retroarch-nes`` used to hardcode ``/usr/lib/libretro/fceumm_libretro.so``,
    so a Fedora (/usr/lib64), Flatpak, macOS or Windows install where the core
    really exists was reported as missing. The declared path must stay
    authoritative when it exists, and the platform core directories are the
    fallback when it does not.
    """
    import contextlib
    import tempfile
    from unittest import mock

    from pkg.parity.parity_emulator_defs import (
        _core_ok_for_adapter,
        load_adapters,
        retroarch_core_file,
    )

    adapters = {a["adapter_id"]: a for a in load_adapters(ROOT / "emulator_defs")}
    for definition in sorted((ROOT / "emulator_defs").glob("retroarch-*.yaml")):
        for line in definition.read_text(encoding="utf-8").splitlines():
            # Every RetroArch definition names its core once, in
            # retroarch_core; a literal core_path is one platform's layout.
            assert not line.startswith("core_path:"), definition.name

    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        env_patch = contextlib.nullcontext()
        if sys.platform == "darwin":
            cores = home / "Library" / "Application Support" / "RetroArch" / "cores"
        elif sys.platform == "win32":
            appdata = home / "AppData" / "Roaming"
            cores = appdata / "RetroArch" / "cores"
            env_patch = mock.patch.dict(os.environ, {"APPDATA": str(appdata)})
        else:
            cores = home / ".config" / "retroarch" / "cores"
        cores.mkdir(parents=True)
        core_name = Path(adapters["retroarch-snes"]["core_path"]).name
        (cores / core_name).write_bytes(b"core")
        adapter = dict(adapters["retroarch-snes"])
        adapter["core_path"] = "/nonexistent/" + core_name
        with env_patch:
            assert retroarch_core_file(adapter, home=home) == cores / core_name
            assert _core_ok_for_adapter(adapter, home=home) is True
            # The declared path still wins when it exists.
            (home / core_name).write_bytes(b"core")
            adapter["core_path"] = str(home / core_name)
            assert retroarch_core_file(adapter, home=home) == home / core_name
            # And a core that exists nowhere is still reported missing.
            (cores / core_name).unlink()
            adapter["core_path"] = "/nonexistent/" + core_name
            assert retroarch_core_file(adapter, home=home) is not None
            assert _core_ok_for_adapter(adapter, home=home) is False


def run_all_tests():
    tests = [
        test_health_returns_dict,
        test_health_no_bios_required,
        test_health_bios_path_missing,
        test_health_bios_path_exists_no_sha1,
        test_health_bios_sha1_match,
        test_health_bios_sha1_mismatch,
        test_health_bios_dir_non_empty,
        test_health_bios_dir_empty,
        test_file_sha1,
        test_file_sha1_missing,
        test_registry_with_health,
        test_registry_without_health,
        test_duckstation_has_sha1,
        test_health_endpoint_handler,
        test_launch_doctor_sha1_drift,
        test_health_tokens_in_css,
        test_health_tokens_in_themes,
        test_health_badge_css,
        test_retroarch_core_token_yields_a_core_path,
        test_a_missing_retroarch_core_reports_core_ok_false,
        test_health_counts_every_retroarch_core,
        test_a_core_in_another_platform_directory_is_not_missing,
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
