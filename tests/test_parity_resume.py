"""Quick Resume state schema, capture, safety, and argv-injection tests (T1 + 3.2 Package B)."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

import webapp_state  # noqa: E402
from pkg.parity import launch_tokens  # noqa: E402
from pkg.parity import parity_emulator_defs as defs  # noqa: E402
from pkg.parity import parity_resume  # noqa: E402
from pkg.state import _deps  # noqa: E402

# Adapter resolution requires the emulator binary to exist on this host, so the
# fixtures point at a real executable instead of a POSIX-only stand-in.
FAKE_EMULATOR = sys.executable


def _game(**extra):
    game = {
        "game_id": "stable-1",
        "name": "Fixture Game",
        "platform": "SNES",
        "path": FAKE_EMULATOR,
        "emulator_adapter_id": "retroarch-snes",
    }
    game.update(extra)
    return game


def _write(path, data=b"state-bytes"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class StateSchemaTests(unittest.TestCase):
    """emulator_defs `state:` blocks normalize per the M0a matrix and Package B2 rules."""

    def test_state_keys_are_safe_and_collision_resistant(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        self.assertNotEqual(
            parity_resume.state_key({"game_id": "a/b"}),
            parity_resume.state_key({"game_id": "a_b"}),
        )
        safe = parity_resume.state_dir_for({"game_id": "safe-id"}, root)
        self.assertEqual(safe.resolve().parent, parity_resume.resume_root(root).resolve())

        outside = root / "outside"
        outside.mkdir()
        link = parity_resume.resume_root(root)
        link.mkdir(parents=True)
        try:
            (link / "safe-link").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable in this environment")
        with self.assertRaises(ValueError):
            parity_resume.state_dir_for({"game_id": "safe-link"}, root)

    def test_every_def_carries_a_state_block(self):
        adapters = defs.load_adapters()
        self.assertEqual(len(adapters), 44)
        for adapter in adapters:
            self.assertIn(adapter["state"]["kind"], parity_resume.STATE_KINDS, adapter["adapter_id"])

    def test_m0a_matrix_kinds_and_safe_retroarch_and_mame_templates(self):
        by_id = {a["adapter_id"]: a for a in defs.load_adapters()}
        retroarch_ids = [aid for aid in by_id if aid.startswith("retroarch-")]
        self.assertEqual(len(retroarch_ids), 23)
        for aid in retroarch_ids:
            self.assertEqual(by_id[aid]["state"]["kind"], "retroarch")
            self.assertIsNone(parity_resume.detect_unsafe_state_template(by_id[aid]), aid)
            self.assertNotIn("-s", by_id[aid]["state"]["template"], aid)
            self.assertIn("--appendconfig", by_id[aid]["state"]["template"], aid)
        mame_state = by_id["mame-arcade"]["state"]
        self.assertEqual(mame_state["kind"], "adapter-cli")
        self.assertNotIn("-state", mame_state["capture"])
        self.assertIn("-state", mame_state["template"])
        for aid in ("duckstation-psx", "pcsx2-ps2", "ppsspp-psp", "rpcs3-ps3", "scummvm-scummvm"):
            self.assertEqual(by_id[aid]["state"]["kind"], "adapter-cli", aid)
        for aid in ("dolphin-gamecube", "dolphin-wii", "dolphin-wiiware", "dolphin-iso"):
            self.assertEqual(by_id[aid]["state"]["kind"], "adapter-cli", aid)
        for aid in ("melonds-nds", "cemu-wiiu", "eden-switch", "vita3k-vita", "xemu-xbox", "xenia-xbox360"):
            self.assertEqual(by_id[aid]["state"]["kind"], "none", aid)

    def test_a_per_game_core_is_part_of_the_launch_fingerprint(self):
        from pkg.parity.parity_emulator_defs import resolved_startup_args

        which = lambda name: "/usr/bin/retroarch" if name == "retroarch" else None  # noqa: E731
        game = {"name": "X", "platform": "SNES", "path": "/roms/x.sfc", "emulator_adapter_id": "retroarch-snes"}
        default, precedence = parity_resume.adapter_for_launch(game, {}, which=which)
        chosen, _ = parity_resume.adapter_for_launch({**game, "retroarch_core": "bsnes_libretro.so"}, {}, which=which)
        self.assertEqual(precedence, "game_adapter")
        from pkg.platform_compat import libretro_core_filename
        core_file = "bsnes_libretro.dll" if sys.platform == "win32" else libretro_core_filename("bsnes_libretro.so")
        self.assertIn(core_file, " ".join(resolved_startup_args(chosen)))
        self.assertNotEqual(
            parity_resume.emulator_fingerprint(default, which=which),
            parity_resume.emulator_fingerprint(chosen, which=which),
        )

    def test_full_capture_defs_have_templates_and_capture(self):
        by_id = {a["adapter_id"]: a for a in defs.load_adapters()}
        for aid, adapter in by_id.items():
            state = adapter["state"]
            if state["kind"] == "none":
                self.assertFalse(state["template"], aid)
                self.assertFalse(state["capture"], aid)
            else:
                self.assertTrue(state["template"], f"{aid} needs a resume template")
            if aid.startswith("retroarch-") or aid == "mame-arcade":
                self.assertTrue(state["capture"], f"{aid} must arm capture")

    def test_fallback_parser_reads_nested_state(self):
        text = """adapter_id: demo
emulator_id: demo.emu
platform: Demo
state:
  kind: adapter-cli
  template: "--state={state_path}"
  capture: "--savepath={state_dir}"
  glob: "*.s00"
"""
        with patch.object(defs, "yaml", None):
            raw = defs._parse_yaml(text)
        self.assertIsInstance(raw["state"], dict)
        self.assertEqual(raw["state"]["kind"], "adapter-cli")
        self.assertEqual(raw["state"]["template"], "--state={state_path}")

    def test_normalize_adapter_state_defaults_and_validation(self):
        bare = {"adapter_id": "x", "emulator_id": "e", "platform": "P"}
        self.assertEqual(defs._normalize_adapter(bare)["state"]["kind"], "none")
        bad = dict(bare, state={"kind": "bogus"})
        with self.assertRaises(ValueError):
            defs._normalize_adapter(bad)
        bad_token = dict(bare, state={"kind": "adapter-cli", "template": "--s {bogus_token}"})
        with self.assertRaises(ValueError):
            defs._normalize_adapter(bad_token)
        listed = dict(bare, state={
            "kind": "adapter-cli",
            "template": ["--state", "{state_path}"],
            "capture": ["--savepath={state_dir}"],
            "glob": ["*.s00", "*.s01"],
        })
        norm = defs._normalize_adapter(listed)["state"]
        self.assertEqual(norm["template"], ["--state", "{state_path}"])
        self.assertEqual(norm["capture"], ["--savepath={state_dir}"])
        self.assertEqual(norm["glob"], ["*.s00", "*.s01"])

    def test_registry_and_definitions_expose_state(self):
        registry = defs.load_registry()
        ra = next(a for a in registry["adapters"] if a["adapter_id"] == "retroarch-snes")
        self.assertEqual(ra["state"]["kind"], "retroarch")
        definitions = defs.load_definitions()
        self.assertIn("state", definitions[0])


class LaunchTokenTests(unittest.TestCase):
    def test_state_tokens_resolve(self):
        out = launch_tokens.apply_tokens(
            "--flag {state_path} {state_dir} {state_name} {state_config}",
            {},
            state_path="/s/resume.state",
            state_dir="/s",
            state_name="slot0",
            state_config="/s/session.cfg",
        )
        self.assertEqual(out, "--flag /s/resume.state /s slot0 /s/session.cfg")

    def test_state_tokens_validate_as_known(self):
        self.assertEqual(launch_tokens.find_invalid_tokens("--appendconfig {state_config}"), [])
        self.assertEqual(
            launch_tokens.validate_startup_args(["--state", "{state_path}", "{state_dir}", "{state_name}", "{state_config}"]),
            [],
        )
        self.assertEqual(launch_tokens.find_invalid_tokens("--x {state_typo}"), ["{state_typo}"])

    def test_existing_tokens_unaffected(self):
        out = launch_tokens.apply_tokens("{path} {name} {DataDir}", {"name": "G"}, path="/rom/a.nes", data_dir="/d")
        self.assertEqual(out, "/rom/a.nes G /d")


class BoundedGlobTests(unittest.TestCase):
    def test_bounded_glob_wildcards_question_mark_compound_and_nested(self):
        self.assertTrue(parity_resume.match_rel_path_glob("*.state*", "Super Mario.state.auto"))
        self.assertTrue(parity_resume.match_rel_path_glob("*.state*", "星のカービィ.state.auto"))
        self.assertFalse(parity_resume.match_rel_path_glob("*.state*", "sub/game.state"))
        self.assertTrue(parity_resume.match_rel_path_glob("*.s??", "sky.s00"))
        self.assertFalse(parity_resume.match_rel_path_glob("*.s??", "sky.s0"))
        self.assertTrue(parity_resume.match_rel_path_glob("**/*.sta", "auto.sta"))
        self.assertTrue(parity_resume.match_rel_path_glob("**/*.sta", "pacman/auto.sta"))
        self.assertTrue(parity_resume.match_rel_path_glob("**/*.sta", "a/b/c/slot.sta"))
        self.assertFalse(parity_resume.match_rel_path_glob("**/*.sta", "pacman/auto.png"))
        self.assertTrue(parity_resume.match_rel_path_glob("*.p2s*", "SLUS.p2s.backup"))


class AdapterResolutionTests(unittest.TestCase):
    """adapter_for_launch mirrors resolve_launch precedence."""

    def setUp(self):
        self.adapter = {
            "adapter_id": "t1-fake",
            "emulator_id": "fake.emu",
            "label": "Fake",
            "platform": "Test",
            "extensions": ["fake"],
            "native_exe": "fakeemu",
            "flatpak_app_id": "",
            "startup_args": ["{path}"],
            "executable_patterns": [],
            "state": {"kind": "adapter-cli", "template": ["--state={state_path}"], "capture": [], "glob": ["*"]},
        }
        registry = defs._registry()
        registry["by_adapter_id"]["t1-fake"] = self.adapter
        self.addCleanup(registry["by_adapter_id"].pop, "t1-fake", None)

    def test_game_launch_command_bypasses_adapter(self):
        game = _game(launch="/bin/true {path}", emulator_adapter_id="t1-fake")
        adapter, precedence = parity_resume.adapter_for_launch(game, {})
        self.assertIsNone(adapter)
        self.assertEqual(precedence, "game_launch")

    def test_bound_adapter_wins_when_detected(self):
        game = _game(emulator_adapter_id="t1-fake")
        adapter, precedence = parity_resume.adapter_for_launch(
            game, {}, which=lambda name: "/usr/bin/fakeemu" if name == "fakeemu" else None
        )
        self.assertEqual(adapter["adapter_id"], "t1-fake")
        self.assertEqual(precedence, "game_adapter")

    def test_profile_command_disables_injection(self):
        game = _game(emulator_adapter_id="t1-fake")
        adapter, precedence = parity_resume.adapter_for_launch(
            game, {"SNES": "custom {path}"}, which=lambda name: None,
        )
        self.assertIsNone(adapter)
        self.assertEqual(precedence, "platform_profile")

    def test_registry_fallback_when_unbound(self):
        game = _game(emulator_adapter_id="", emulator_id="", platform="Test")
        registry = defs._registry()
        registry["by_platform"].setdefault("Test", []).append(self.adapter)
        self.addCleanup(registry["by_platform"]["Test"].remove, self.adapter)
        adapter, precedence = parity_resume.adapter_for_launch(
            game, {}, which=lambda name: "/usr/bin/fakeemu" if name == "fakeemu" else None,
        )
        self.assertIsNotNone(adapter)
        self.assertEqual(precedence, "registry_adapter")

    def test_direct_exe_when_nothing_resolves(self):
        game = _game(emulator_adapter_id="", emulator_id="", platform="Nope")
        adapter, precedence = parity_resume.adapter_for_launch(game, {}, which=lambda name: None)
        self.assertIsNone(adapter)
        self.assertEqual(precedence, "direct_exe")


class InjectArgsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_parent = Path(self.tmp.name)
        self.rom = _write(self.data_parent / "roms" / "Chrono Trigger.sfc", b"ROM")
        self.adapter = {
            "adapter_id": "t1-ra",
            "emulator_id": "org.libretro.RetroArch",
            "label": "FakeRA",
            "platform": "SNES",
            "extensions": ["sfc"],
            "native_exe": FAKE_EMULATOR,
            "flatpak_app_id": "",
            "startup_args": ["-L", "{retroarch_core}", "{path}"],
            "retroarch_core": "snes9x_libretro.so",
            "executable_patterns": [],
            "state": {
                "kind": "retroarch",
                "template": ["--appendconfig", "{state_config}"],
                "capture": ["--appendconfig", "{state_config}"],
                "glob": ["*.state*"],
            },
        }
        registry = defs._registry()
        registry["by_adapter_id"]["t1-ra"] = self.adapter
        self.addCleanup(registry["by_adapter_id"].pop, "t1-ra", None)
        self.game = _game(emulator_adapter_id="t1-ra", path=str(self.rom))

    def _sdir(self):
        return parity_resume.state_dir_for(self.game, self.data_parent)

    def _meta(self, content=b"state-bytes", capture_id="capture-abc123", slot=""):
        sdir = self._sdir()
        rel = f"{parity_resume.GENERATIONS_DIRNAME}/{capture_id}.state"
        state_file = _write(sdir / rel, content)
        meta = {
            "schema_version": 2,
            "game_id": self.game["game_id"],
            "adapter_id": "t1-ra",
            "emulator_version": parity_resume.emulator_fingerprint(self.adapter),
            "kind": "retroarch",
            "slot": slot,
            "capture_id": capture_id,
            "file": rel,
            "sha256": hashlib.sha256(content).hexdigest(),
            "size": len(content),
            "captured_at": datetime.now().isoformat(timespec="seconds"),
        }
        (sdir / "state.json").write_text(json.dumps(meta), encoding="utf-8")
        return state_file

    def test_normal_launch_arms_capture_and_writes_safe_cfg_without_network_cmd(self):
        args = parity_resume.inject_resume_args(
            self.game, ["/bin/retroarch", str(self.rom)],
            profiles={}, settings={"quick_resume_enabled": True},
            resume=False, data_parent=self.data_parent, config_paths=[],
        )
        self.assertEqual(args.count("--appendconfig"), 1)
        self.assertNotIn("-s", args)
        cfg = self._sdir() / parity_resume.RA_CONFIG_NAME
        self.assertTrue(cfg.is_file())
        text = cfg.read_text(encoding="utf-8")
        self.assertIn('savestate_auto_save = "true"', text)
        self.assertIn('savestate_auto_load = "false"', text)
        self.assertIn(f'savestate_directory = "{self._sdir()}"', text)
        self.assertIn('sort_savestates_by_content_enable = "false"', text)
        self.assertNotIn("network_cmd_enable", text)
        self.assertIn(str(cfg), args)

    def test_resume_launch_stages_auto_state_and_enables_auto_load_only_on_resume(self):
        self._meta(b"RESUME-BYTES")
        args = parity_resume.inject_resume_args(
            self.game, ["/bin/retroarch", str(self.rom)],
            profiles={}, settings={}, resume=True, data_parent=self.data_parent, config_paths=[],
        )
        self.assertNotIn("-s", args)
        self.assertEqual(args.count("--appendconfig"), 1)
        cfg = self._sdir() / parity_resume.RA_CONFIG_NAME
        text = cfg.read_text(encoding="utf-8")
        self.assertIn('savestate_auto_load = "true"', text)
        self.assertIn('savestate_auto_save = "true"', text)
        self.assertNotIn("network_cmd_enable", text)
        staged = self._sdir() / "Chrono Trigger.state.auto"
        self.assertTrue(staged.is_file())
        self.assertEqual(staged.read_bytes(), b"RESUME-BYTES")

    def test_merges_existing_managed_appendconfig_into_single_flag(self):
        managed_cfg = self.data_parent / "managed.cfg"
        managed_cfg.write_text('video_fullscreen = "false"\nrun_ahead_enabled = "true"\n', encoding="utf-8")
        args = parity_resume.inject_resume_args(
            self.game, ["/bin/retroarch", "--appendconfig", str(managed_cfg), str(self.rom)],
            profiles={}, settings={}, resume=False, data_parent=self.data_parent, config_paths=[],
        )
        self.assertEqual(args.count("--appendconfig"), 1)
        cfg = Path(args[args.index("--appendconfig") + 1])
        text = cfg.read_text(encoding="utf-8")
        self.assertIn('video_fullscreen = "false"', text)
        self.assertIn('run_ahead_enabled = "true"', text)
        self.assertIn('savestate_auto_save = "true"', text)
        self.assertIn('savestate_auto_load = "false"', text)

    def test_unsafe_legacy_dash_s_template_refused_without_overwriting(self):
        unsafe = dict(self.adapter)
        unsafe["adapter_id"] = "t1-unsafe-ra"
        unsafe["state"] = {
            "kind": "retroarch",
            "template": ["-s", "{state_path}", "--appendconfig", "{state_config}"],
            "capture": ["--appendconfig", "{state_config}"],
            "glob": ["*.state*"],
        }
        registry = defs._registry()
        registry["by_adapter_id"]["t1-unsafe-ra"] = unsafe
        self.addCleanup(registry["by_adapter_id"].pop, "t1-unsafe-ra", None)
        game = _game(emulator_adapter_id="t1-unsafe-ra", path=str(self.rom))

        status = parity_resume.resume_status(game, {}, profiles={}, data_parent=self.data_parent, config_paths=[])
        self.assertTrue(status["unsafe_template"])
        self.assertFalse(status["capable"])
        self.assertFalse(status["capture"])
        self.assertEqual(status["reason"], "unsafe-legacy-template")

        # Clean Play refuses capture without crashing or emitting -s.
        clean_args = parity_resume.inject_resume_args(
            game, ["/bin/retroarch", str(self.rom)],
            profiles={}, settings={}, resume=False, data_parent=self.data_parent, config_paths=[],
        )
        self.assertEqual(clean_args, ["/bin/retroarch", str(self.rom)])
        with self.assertRaises(parity_resume.ResumeError) as ctx:
            parity_resume.inject_resume_args(
                game, ["/bin/retroarch", str(self.rom)],
                profiles={}, settings={}, resume=True, data_parent=self.data_parent, config_paths=[],
            )
        self.assertEqual(ctx.exception.code, "RESUME_UNSAFE_TEMPLATE")

    def test_manual_slot_isolation_and_readonly_user_cfg_leave_capture_off(self):
        user_cfg_dir = self.data_parent / "ra_user"
        user_states = user_cfg_dir / "states"
        _write(user_states / "Chrono Trigger.state1", b"manual-1")
        user_cfg = user_cfg_dir / "retroarch.cfg"
        user_cfg.write_text(f'savestate_directory = "{user_states}"\n', encoding="utf-8")
        if os.name != "nt":
            os.chmod(user_cfg, 0o444)
            self.addCleanup(lambda: os.chmod(user_cfg, 0o600))

        status = parity_resume.resume_status(
            self.game, {}, profiles={}, data_parent=self.data_parent, config_paths=[user_cfg]
        )
        self.assertTrue(status["manual_slots_detected"])
        self.assertFalse(status["capture"])
        self.assertEqual(status["reason"], "manual-slots-isolated")

        clean = parity_resume.arm_resume_launch(
            self.game, ["/bin/retroarch", str(self.rom)],
            profiles={}, settings={}, resume=False, data_parent=self.data_parent, config_paths=[user_cfg],
        )
        self.assertIsNone(clean["armed"])
        self.assertEqual(clean["args"], ["/bin/retroarch", str(self.rom)])
        self.assertTrue(clean["warnings"])
        self.assertEqual((user_states / "Chrono Trigger.state1").read_bytes(), b"manual-1")

    def test_session_config_symlink_does_not_overwrite_external_file(self):
        outside = self.data_parent / "outside.cfg"
        outside.write_text("keep me", encoding="utf-8")
        sdir = self._sdir()
        sdir.mkdir(parents=True, exist_ok=True)
        config = sdir / parity_resume.RA_CONFIG_NAME
        try:
            config.symlink_to(outside)
        except OSError:
            self.skipTest("symlinks unavailable in this environment")
        args = parity_resume.inject_resume_args(
            self.game, ["/bin/true"], profiles={}, settings={}, resume=False,
            data_parent=self.data_parent, config_paths=[],
        )
        self.assertEqual(args, ["/bin/true"])
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep me")

    def test_resume_missing_state_raises(self):
        with self.assertRaises(FileNotFoundError):
            parity_resume.inject_resume_args(
                self.game, ["/bin/true"], profiles={}, settings={}, resume=True,
                data_parent=self.data_parent, config_paths=[],
            )

    def test_resume_on_unsupported_adapter_raises(self):
        game = _game(emulator_adapter_id="", emulator_id="", platform="Nope")
        with self.assertRaises(ValueError):
            parity_resume.inject_resume_args(
                game, ["/bin/true"], profiles={}, settings={}, resume=True,
                data_parent=self.data_parent, which=lambda name: None,
            )

    def test_disabled_setting_no_capture_and_resume_refused(self):
        args = parity_resume.inject_resume_args(
            self.game, ["/bin/true"], profiles={},
            settings={"quick_resume_enabled": False}, resume=False,
            data_parent=self.data_parent, config_paths=[],
        )
        self.assertEqual(args, ["/bin/true"])
        with self.assertRaises(ValueError):
            parity_resume.inject_resume_args(
                self.game, ["/bin/true"], profiles={},
                settings={"quick_resume_enabled": False}, resume=True,
                data_parent=self.data_parent, config_paths=[],
            )

    def test_hardcore_mode_blocks_resume_and_capture(self):
        self._meta()
        with self.assertRaises(parity_resume.ResumeError) as ctx:
            parity_resume.inject_resume_args(
                self.game, ["/bin/retroarch", str(self.rom)], profiles={},
                settings={"ra_hardcore": True}, resume=True,
                data_parent=self.data_parent, config_paths=[],
            )
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "RESUME_HARDCORE_RESTRICTED")

        clean = parity_resume.arm_resume_launch(
            self.game, ["/bin/retroarch", str(self.rom)], profiles={},
            settings={"ra_hardcore": True}, resume=False,
            data_parent=self.data_parent, config_paths=[],
        )
        self.assertIsNone(clean["armed"])

    def test_no_adapter_normal_launch_unchanged(self):
        game = _game(emulator_adapter_id="", emulator_id="", platform="Nope")
        args = parity_resume.inject_resume_args(
            game, ["/bin/true"], profiles={}, settings={}, resume=False,
            data_parent=self.data_parent, which=lambda name: None,
        )
        self.assertEqual(args, ["/bin/true"])

    def test_none_kind_adapter_is_noop(self):
        none_adapter = dict(self.adapter)
        none_adapter["adapter_id"] = "t1-none"
        none_adapter["state"] = {"kind": "none", "template": [], "capture": [], "glob": []}
        registry = defs._registry()
        registry["by_adapter_id"]["t1-none"] = none_adapter
        self.addCleanup(registry["by_adapter_id"].pop, "t1-none", None)
        game = _game(emulator_adapter_id="t1-none")
        args = parity_resume.inject_resume_args(
            game, ["/bin/true"], profiles={}, settings={}, resume=False,
            data_parent=self.data_parent,
        )
        self.assertEqual(args, ["/bin/true"])

    def test_stale_state_requires_allow_stale_and_expected_capture_id_checked(self):
        self._meta(capture_id="capture-1")
        with self.assertRaises(parity_resume.ResumeError) as ctx:
            parity_resume.inject_resume_args(
                self.game, ["/bin/retroarch", str(self.rom)], profiles={}, settings={}, resume=True,
                expected_capture_id="capture-different",
                data_parent=self.data_parent, config_paths=[],
            )
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "RESUME_CAPTURE_CHANGED")

        meta_path = self._sdir() / "state.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["emulator_version"] = "old-version"
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        with self.assertRaises(parity_resume.ResumeError) as ctx:
            parity_resume.inject_resume_args(
                self.game, ["/bin/retroarch", str(self.rom)], profiles={}, settings={}, resume=True,
                data_parent=self.data_parent, config_paths=[],
            )
        self.assertEqual(ctx.exception.code, "RESUME_STATE_STALE")
        args = parity_resume.inject_resume_args(
            self.game, ["/bin/retroarch", str(self.rom)], profiles={}, settings={}, resume=True,
            data_parent=self.data_parent, allow_stale=True, config_paths=[],
        )
        self.assertIn("--appendconfig", args)

    def test_moment_resume_works_independently_when_rolling_state_is_deleted(self):
        sdir = self._sdir()
        moment_path = _write(sdir / "moments" / "moment-keep.state", b"MOMENT-SNAPSHOT")
        self.assertFalse((sdir / "state.json").exists())
        args = parity_resume.inject_resume_args(
            self.game, ["/bin/retroarch", str(self.rom)],
            profiles={}, settings={}, resume="moments/moment-keep.state",
            data_parent=self.data_parent, config_paths=[],
        )
        self.assertIn("--appendconfig", args)
        self.assertEqual((sdir / "Chrono Trigger.state.auto").read_bytes(), b"MOMENT-SNAPSHOT")
        self.assertTrue(moment_path.is_file())


class CollectStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_parent = Path(self.tmp.name)
        self.rom = _write(self.data_parent / "roms" / "game.sfc", b"ROM")
        self.adapter = {
            "adapter_id": "t1-collect",
            "emulator_id": "org.libretro.RetroArch",
            "label": "FakeRA",
            "platform": "SNES",
            "extensions": ["sfc"],
            "native_exe": FAKE_EMULATOR,
            "flatpak_app_id": "",
            "startup_args": ["-L", "{retroarch_core}", "{path}"],
            "retroarch_core": "snes9x_libretro.so",
            "executable_patterns": [],
            "state": {
                "kind": "retroarch",
                "template": ["--appendconfig", "{state_config}"],
                "capture": ["--appendconfig", "{state_config}"],
                "glob": ["*.state*"],
            },
        }
        registry = defs._registry()
        registry["by_adapter_id"]["t1-collect"] = self.adapter
        self.addCleanup(registry["by_adapter_id"].pop, "t1-collect", None)
        self.game = _game(emulator_adapter_id="t1-collect", path=str(self.rom))
        self.sdir = parity_resume.state_dir_for(self.game, self.data_parent)

    def test_collect_writes_generation_first_and_records_sha256_and_meta(self):
        _write(self.sdir / "game.state.auto", b"auto-state")
        meta = parity_resume.collect_resume_state(
            self.game, {"quick_resume_enabled": True},
            profiles={}, data_parent=self.data_parent, launch_id="L1",
        )
        self.assertIsNotNone(meta)
        self.assertTrue(meta["file"].startswith("generations/capture-"))
        self.assertTrue(meta["file"].endswith(".state"))
        gen_path = self.sdir / meta["file"]
        self.assertTrue(gen_path.is_file())
        self.assertEqual(gen_path.read_bytes(), b"auto-state")
        self.assertEqual(meta["sha256"], hashlib.sha256(b"auto-state").hexdigest())
        self.assertEqual(meta["size"], len(b"auto-state"))
        self.assertEqual(meta["adapter_id"], "t1-collect")
        self.assertEqual(meta["emulator_version"], parity_resume.emulator_fingerprint(self.adapter))
        self.assertEqual(meta["launch_id"], "L1")
        self.assertTrue(meta["capture_id"].startswith("capture-"))
        # Scratch auto-state cleaned only after state.json commit succeeded.
        self.assertFalse((self.sdir / "game.state.auto").exists())
        on_disk = json.loads((self.sdir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["file"], meta["file"])

    def test_thumbnail_newer_than_state_is_never_adopted_as_state(self):
        _write(self.sdir / "game.state.auto", b"REAL-STATE")
        time.sleep(0.02)
        _write(self.sdir / "game.state.auto.png", b"\x89PNG-NEWER")
        meta = parity_resume.collect_resume_state(
            self.game, {}, profiles={}, data_parent=self.data_parent,
        )
        self.assertIsNotNone(meta)
        self.assertEqual((self.sdir / meta["file"]).read_bytes(), b"REAL-STATE")
        self.assertEqual(meta["thumbnail"], "game.state.auto.png")

    def test_collect_falls_back_to_game_media_thumbnail(self):
        shot = _write(self.data_parent / "media" / "shot.png", b"\x89png")
        _write(self.sdir / "game.state", b"state")
        meta = parity_resume.collect_resume_state(
            _game(emulator_adapter_id="t1-collect", path=str(self.rom), screenshot=str(shot)),
            {}, profiles={}, data_parent=self.data_parent,
        )
        self.assertEqual(meta["thumbnail"], "thumb.png")
        self.assertTrue((self.sdir / "thumb.png").is_file())

    def test_collect_retention_bounds_generations_without_pruning_moments(self):
        moment = _write(self.sdir / "moments" / "moment-keep.state", b"IMMUTABLE")
        _write(self.sdir / "game.state.auto", b"one")
        m1 = parity_resume.collect_resume_state(
            self.game, {"state_retention": 2}, profiles={}, data_parent=self.data_parent
        )
        time.sleep(0.01)
        _write(self.sdir / "game.state.auto", b"two")
        m2 = parity_resume.collect_resume_state(
            self.game, {"state_retention": 2}, profiles={}, data_parent=self.data_parent
        )
        gens = sorted((self.sdir / "generations").glob("*.state"))
        self.assertEqual(len(gens), 2)
        self.assertEqual((self.sdir / m2["file"]).read_bytes(), b"two")
        self.assertTrue((self.sdir / m1["file"]).is_file())

        # retention=1 keeps only the latest generation and NEVER deletes moments/.
        time.sleep(0.01)
        _write(self.sdir / "game.state.auto", b"three")
        m3 = parity_resume.collect_resume_state(
            self.game, {"state_retention": 1}, profiles={}, data_parent=self.data_parent
        )
        gens = sorted((self.sdir / "generations").glob("*.state"))
        self.assertEqual(len(gens), 1)
        self.assertEqual((self.sdir / m3["file"]).read_bytes(), b"three")
        self.assertTrue(moment.is_file())
        self.assertEqual(moment.read_bytes(), b"IMMUTABLE")

    def test_collect_bounds_size_candidates_depth_and_preserves_previous(self):
        _write(self.sdir / "game.state.auto", b"GOOD-1")
        m1 = parity_resume.collect_resume_state(
            self.game, {}, profiles={}, data_parent=self.data_parent,
        )
        self.assertIsNotNone(m1)

        # Size limit exceeded preserves m1.
        _write(self.sdir / "game.state.auto", b"X" * 64)
        armed = parity_resume.arm_resume_launch(
            self.game, ["/bin/retroarch", str(self.rom)],
            profiles={}, settings={}, resume=False, data_parent=self.data_parent, config_paths=[],
        )["armed"]
        _write(self.sdir / "game.state.auto", b"X" * 64)
        out = parity_resume.collect_resume_capture(
            armed, {}, self.game, data_parent=self.data_parent,
            limits=parity_resume.CaptureLimits(max_state_bytes=32, max_candidates=256, max_depth=4),
        )
        self.assertFalse(out["captured"])
        self.assertEqual(out["reason"], "size-limit-exceeded")
        self.assertEqual(parity_resume.load_meta(self.game, self.data_parent)["capture_id"], m1["capture_id"])
        (self.sdir / "game.state.auto").unlink(missing_ok=True)

        # Candidate limit exceeded preserves m1.
        for i in range(5):
            _write(self.sdir / f"c{i}.state", b"cand")
        out = parity_resume.collect_resume_capture(
            armed, {}, self.game, data_parent=self.data_parent,
            limits=parity_resume.CaptureLimits(max_state_bytes=1024, max_candidates=3, max_depth=4),
        )
        self.assertFalse(out["captured"])
        self.assertEqual(out["reason"], "candidate-limit-exceeded")
        for i in range(5):
            (self.sdir / f"c{i}.state").unlink(missing_ok=True)

        # Depth limit exceeded preserves m1.
        _write(self.sdir / "a" / "b" / "c" / "deep.state", b"deep")
        out = parity_resume.collect_resume_capture(
            armed, {}, self.game, data_parent=self.data_parent,
            limits=parity_resume.CaptureLimits(max_state_bytes=1024, max_candidates=256, max_depth=2),
        )
        self.assertFalse(out["captured"])
        self.assertEqual(out["reason"], "depth-limit-exceeded")

        # Unconfirmed session skips capture and preserves m1.
        out = parity_resume.collect_resume_capture(
            armed, {}, self.game, data_parent=self.data_parent, session_confirmed=False,
        )
        self.assertFalse(out["captured"])
        self.assertEqual(out["reason"], "unconfirmed-session")
        self.assertEqual(parity_resume.load_meta(self.game, self.data_parent)["capture_id"], m1["capture_id"])

    def test_collect_does_not_overwrite_external_meta_symlink_or_erase_previous_on_commit_fail(self):
        outside = self.data_parent / "outside-meta.json"
        outside.write_text("keep me", encoding="utf-8")
        self.sdir.mkdir(parents=True, exist_ok=True)
        meta_path = self.sdir / parity_resume.STATE_META
        try:
            meta_path.symlink_to(outside)
        except OSError:
            self.skipTest("symlinks unavailable in this environment")
        _write(self.sdir / "new.state", b"new")
        self.assertIsNone(parity_resume.collect_resume_state(
            self.game, {}, profiles={}, data_parent=self.data_parent,
        ))
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep me")
        # Uncommitted generation must have been cleaned up.
        gen_dir = self.sdir / parity_resume.GENERATIONS_DIRNAME
        if gen_dir.is_dir():
            self.assertEqual(list(gen_dir.glob("*.state")), [])

    def test_collect_preserves_previous_when_generations_dir_blocked_or_commit_fails(self):
        _write(self.sdir / "game.state.auto", b"OLD-GOOD")
        m1 = parity_resume.collect_resume_state(self.game, {}, profiles={}, data_parent=self.data_parent)
        self.assertIsNotNone(m1)

        # Simulate atomic commit failure (e.g. disk full writing state.json): previous generation MUST survive!
        _write(self.sdir / "game.state.auto", b"NEW-FAIL")
        with patch.object(parity_resume, "_atomic_write_state_text", side_effect=OSError("disk full")):
            res = parity_resume.collect_resume_state(self.game, {}, profiles={}, data_parent=self.data_parent)
        self.assertIsNone(res)
        after = parity_resume.load_meta(self.game, self.data_parent)
        self.assertEqual(after["capture_id"], m1["capture_id"])
        self.assertEqual((self.sdir / after["file"]).read_bytes(), b"OLD-GOOD")

    def test_collect_disabled_empty_capture_or_no_files(self):
        self.assertIsNone(parity_resume.collect_resume_state(
            self.game, {"quick_resume_enabled": False}, profiles={}, data_parent=self.data_parent))
        self.assertIsNone(parity_resume.collect_resume_state(
            self.game, {}, profiles={}, data_parent=self.data_parent))
        none_game = _game(emulator_adapter_id="", emulator_id="", platform="Nope")
        self.assertIsNone(parity_resume.collect_resume_state(
            none_game, {}, profiles={}, data_parent=self.data_parent, which=lambda name: None))

        # Empty capture template is NOT auto-capture support.
        empty_cap = dict(self.adapter)
        empty_cap["adapter_id"] = "t1-no-cap"
        empty_cap["state"] = {"kind": "adapter-cli", "template": ["--state={state_path}"], "capture": [], "glob": ["*.s??"]}
        registry = defs._registry()
        registry["by_adapter_id"]["t1-no-cap"] = empty_cap
        self.addCleanup(registry["by_adapter_id"].pop, "t1-no-cap", None)
        no_cap_game = _game(emulator_adapter_id="t1-no-cap", path=str(self.rom))
        no_cap_sdir = parity_resume.state_dir_for(no_cap_game, self.data_parent)
        _write(no_cap_sdir / "drop.s00", b"bytes")
        self.assertIsNone(parity_resume.collect_resume_state(no_cap_game, {}, profiles={}, data_parent=self.data_parent))
        status = parity_resume.resume_status(no_cap_game, {}, profiles={}, data_parent=self.data_parent)
        self.assertTrue(status["capable"])
        self.assertFalse(status["capture"])

    def test_collect_mame_nested_and_clean_vs_resume_staging(self):
        mame_rom = _write(self.data_parent / "roms" / "pacman.zip", b"ZIP")
        mame_adapter = dict(self.adapter)
        mame_adapter["adapter_id"] = "t1-mame"
        mame_adapter["emulator_id"] = "org.mamedev.MAME"
        mame_adapter["state"] = {
            "kind": "adapter-cli",
            "template": ["-autosave", "-state_directory", "{state_dir}", "-state", "{state_name}"],
            "capture": ["-autosave", "-state_directory", "{state_dir}"],
            "glob": ["**/*.sta"],
        }
        registry = defs._registry()
        registry["by_adapter_id"]["t1-mame"] = mame_adapter
        self.addCleanup(registry["by_adapter_id"].pop, "t1-mame", None)
        game = _game(emulator_adapter_id="t1-mame", path=str(mame_rom))
        sdir = parity_resume.state_dir_for(game, self.data_parent)

        clean = parity_resume.arm_resume_launch(
            game, ["/bin/mame", "pacman"], profiles={}, settings={}, resume=False, data_parent=self.data_parent
        )
        self.assertNotIn("-state", clean["args"])
        _write(sdir / "pacman" / "auto.sta", b"mame-state")
        out = parity_resume.collect_resume_capture(clean["armed"], {}, game, data_parent=self.data_parent)
        self.assertTrue(out["captured"])
        meta = out["meta"]
        self.assertEqual(meta["machine"], "pacman")
        self.assertTrue(meta["file"].startswith("generations/capture-"))
        self.assertTrue(meta["file"].endswith(".sta"))
        self.assertFalse((sdir / "pacman" / "auto.sta").exists())

        resumed = parity_resume.arm_resume_launch(
            game, ["/bin/mame", "pacman"], profiles={}, settings={}, resume=True, data_parent=self.data_parent
        )
        self.assertIn("-state", resumed["args"])
        self.assertEqual(resumed["args"][resumed["args"].index("-state") + 1], parity_resume.RESUME_SLOT)
        self.assertEqual((sdir / "pacman" / f"{parity_resume.RESUME_SLOT}.sta").read_bytes(), b"mame-state")
        # If MAME exits without saving (e.g. driver without savestate support), staged file is NOT re-promoted!
        no_save = parity_resume.collect_resume_capture(resumed["armed"], {}, game, data_parent=self.data_parent)
        self.assertFalse(no_save["captured"])
        self.assertEqual(no_save["reason"], "no-new-state")

        # Legacy pre-3.2 state.json pointing directly to pacman/auto.sta: Clean Play omits -autosave
        # so clean boot never silently auto-loads or clobbers the legacy file.
        _write(sdir / "pacman" / "auto.sta", b"LEGACY-MAME-AUTO")
        (sdir / "state.json").write_text(json.dumps({
            "schema_version": 1,
            "game_id": game["game_id"],
            "adapter_id": "t1-mame",
            "emulator_version": parity_resume.emulator_fingerprint(mame_adapter),
            "kind": "adapter-cli",
            "file": "pacman/auto.sta",
            "capture_id": "legacy-mame",
        }), encoding="utf-8")
        leg = parity_resume.arm_resume_launch(
            game, ["/bin/mame", "pacman"], profiles={}, settings={}, resume=False, data_parent=self.data_parent
        )
        self.assertIsNone(leg["armed"])
        self.assertNotIn("-autosave", leg["args"])
        self.assertTrue(leg["warnings"])
        self.assertEqual((sdir / "pacman" / "auto.sta").read_bytes(), b"LEGACY-MAME-AUTO")

    def test_scummvm_style_files_stay_in_place(self):
        scumm_adapter = dict(self.adapter)
        scumm_adapter["adapter_id"] = "t1-scumm"
        scumm_adapter["emulator_id"] = "org.scummvm.ScummVM"
        scumm_adapter["state"] = {
            "kind": "adapter-cli",
            "template": ["--savepath={state_dir}", "--save-slot=0"],
            "capture": ["--savepath={state_dir}"],
            "glob": ["*.s??"],
        }
        registry = defs._registry()
        registry["by_adapter_id"]["t1-scumm"] = scumm_adapter
        self.addCleanup(registry["by_adapter_id"].pop, "t1-scumm", None)
        game = _game(emulator_adapter_id="t1-scumm", path=str(self.rom))
        sdir = parity_resume.state_dir_for(game, self.data_parent)
        _write(sdir / "sky.s00", b"scumm")
        meta = parity_resume.collect_resume_state(game, {}, profiles={}, data_parent=self.data_parent)
        self.assertEqual(meta["file"], "sky.s00")
        self.assertTrue((sdir / "sky.s00").is_file())


    def test_unconfirmed_session_never_promotes_armed_state(self):
        _write(self.sdir / "game.state.auto", b"GOOD")
        m1 = parity_resume.collect_resume_state(
            self.game, {}, profiles={}, data_parent=self.data_parent,
        )
        self.assertIsNotNone(m1)
        parity_resume.arm_resume_launch(
            self.game, ["/bin/retroarch", str(self.rom)],
            profiles={}, settings={}, resume=False,
            data_parent=self.data_parent, config_paths=[], launch_id="L-UNCONF",
        )
        _write(self.sdir / "game.state.auto", b"TRUNCATED")
        self.assertIsNone(parity_resume.collect_resume_state(
            self.game, {}, profiles={}, data_parent=self.data_parent,
            launch_id="L-UNCONF", session_confirmed=False,
        ))
        self.assertEqual(
            parity_resume.load_meta(self.game, self.data_parent)["capture_id"],
            m1["capture_id"],
        )
        self.assertEqual((self.sdir / m1["file"]).read_bytes(), b"GOOD")

    def test_cleanup_aborted_staging_removes_scratch_and_armed_entry(self):
        _write(self.sdir / "game.state.auto", b"staged")
        parity_resume._record_armed_launch("L-ABORT", {
            "state_dir": str(self.sdir),
            "staged_files": ["game.state.auto"],
            "previous_file": "",
        })
        parity_resume.cleanup_aborted_staging("L-ABORT")
        self.assertFalse((self.sdir / "game.state.auto").exists())
        self.assertIsNone(parity_resume.pop_armed_launch("L-ABORT"))


class StatusAndStaleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_parent = Path(self.tmp.name)
        self.adapter = {
            "adapter_id": "t1-status",
            "emulator_id": "fake.emu",
            "label": "Fake",
            "platform": "SNES",
            "extensions": ["sfc"],
            "native_exe": FAKE_EMULATOR,
            "flatpak_app_id": "",
            "startup_args": ["{path}"],
            "executable_patterns": [],
            "state": {"kind": "adapter-cli", "template": ["--state={state_path}"], "capture": [], "glob": ["*"]},
        }
        registry = defs._registry()
        registry["by_adapter_id"]["t1-status"] = self.adapter
        self.addCleanup(registry["by_adapter_id"].pop, "t1-status", None)
        self.game = _game(emulator_adapter_id="t1-status")
        self.sdir = parity_resume.state_dir_for(self.game, self.data_parent)

    def _write_meta(self, version=None, data=b"state-bytes", slot=None):
        _write(self.sdir / "resume.bin", data)
        meta = {
            "adapter_id": "t1-status",
            "emulator_version": version or parity_resume.emulator_fingerprint(self.adapter),
            "kind": "adapter-cli",
            "file": "resume.bin",
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
            "captured_at": "2026-09-12T00:00:00",
            "capture_id": "capture-test",
        }
        if slot is not None:
            meta["slot"] = slot
        (self.sdir / "state.json").write_text(json.dumps(meta), encoding="utf-8")
        return meta

    def test_status_available_fresh(self):
        self._write_meta()
        status = parity_resume.resume_status(self.game, {}, profiles={}, data_parent=self.data_parent)
        self.assertTrue(status["capable"])
        self.assertFalse(status["capture"])
        self.assertTrue(status["available"])
        self.assertFalse(status["stale"])
        self.assertEqual(status["state"]["file"], "resume.bin")
        self.assertEqual(status["state"]["capture_id"], "capture-test")
        self.assertEqual(status["kind"], "adapter-cli")

    def test_status_no_state(self):
        status = parity_resume.resume_status(self.game, {}, profiles={}, data_parent=self.data_parent)
        self.assertTrue(status["capable"])
        self.assertFalse(status["available"])
        self.assertIsNone(status["state"])

    def test_status_swapped_file_marked_corrupt(self):
        self._write_meta(data=b"original-bytes")
        _write(self.sdir / "resume.bin", b"swapped-tampered")
        status = parity_resume.resume_status(self.game, {}, profiles={}, data_parent=self.data_parent)
        self.assertFalse(status["available"])
        self.assertTrue(status["corrupt"])
        self.assertEqual(status["reason"], "corrupt-state")

    def test_status_changed_slot_marked_stale(self):
        self._write_meta(slot="slot_a")
        changed_game = dict(self.game, resume_slot="slot_b")
        status = parity_resume.resume_status(changed_game, {}, profiles={}, data_parent=self.data_parent)
        self.assertTrue(status["available"])
        self.assertTrue(status["slot_changed"])
        self.assertTrue(status["stale"])
        self.assertEqual(status["reason"], "slot-changed")

    def test_status_stale_on_version_or_adapter_drift(self):
        self._write_meta(version="old")
        status = parity_resume.resume_status(self.game, {}, profiles={}, data_parent=self.data_parent)
        self.assertTrue(status["available"])
        self.assertTrue(status["stale"])
        self.assertFalse(status["adapter_changed"])
        meta = json.loads((self.sdir / "state.json").read_text(encoding="utf-8"))
        meta["adapter_id"] = "other-adapter"
        (self.sdir / "state.json").write_text(json.dumps(meta), encoding="utf-8")
        status = parity_resume.resume_status(self.game, {}, profiles={}, data_parent=self.data_parent)
        self.assertTrue(status["stale"])
        self.assertTrue(status["adapter_changed"])

    def test_status_vanished_file_not_available(self):
        self._write_meta()
        (self.sdir / "resume.bin").unlink()
        status = parity_resume.resume_status(self.game, {}, profiles={}, data_parent=self.data_parent)
        self.assertFalse(status["available"])
        self.assertFalse(status["stale"])

    def test_status_and_resume_reject_traversal_and_symlink_files(self):
        outside = self.data_parent / "outside.bin"
        outside.write_bytes(b"must remain untouched")
        meta = self._write_meta()
        meta["file"] = "../outside.bin"
        (self.sdir / "state.json").write_text(json.dumps(meta), encoding="utf-8")
        status = parity_resume.resume_status(self.game, {}, profiles={}, data_parent=self.data_parent)
        self.assertFalse(status["available"])
        with self.assertRaises(FileNotFoundError):
            parity_resume.inject_resume_args(
                self.game, ["/bin/true"], profiles={}, settings={}, resume=True,
                data_parent=self.data_parent,
            )

        link = self.sdir / "linked.bin"
        try:
            link.symlink_to(outside)
        except OSError:
            self.skipTest("symlinks unavailable in this environment")
        meta["file"] = "linked.bin"
        (self.sdir / "state.json").write_text(json.dumps(meta), encoding="utf-8")
        status = parity_resume.resume_status(self.game, {}, profiles={}, data_parent=self.data_parent)
        self.assertFalse(status["available"])
        self.assertTrue(parity_resume.discard_resume_state(self.game, self.data_parent))
        self.assertTrue(outside.is_file())

    def test_status_unsupported_custom_and_disabled(self):
        game = _game(emulator_adapter_id="", emulator_id="", platform="Nope", path="/missing/rom.nes")
        status = parity_resume.resume_status(game, {}, profiles={}, data_parent=self.data_parent, which=lambda name: None)
        self.assertFalse(status["capable"])
        self.assertEqual(status["reason"], "missing-path")
        game2 = _game(emulator_adapter_id="", emulator_id="", platform="Nope")
        status = parity_resume.resume_status(game2, {}, profiles={}, data_parent=self.data_parent, which=lambda name: None)
        self.assertFalse(status["capable"])
        self.assertEqual(status["reason"], "unsupported-adapter")
        custom = _game(launch="/bin/custom {path}")
        status = parity_resume.resume_status(custom, {}, profiles={}, data_parent=self.data_parent)
        self.assertFalse(status["capable"])
        self.assertEqual(status["reason"], "custom-launch")
        status = parity_resume.resume_status(
            self.game, {"quick_resume_enabled": False}, profiles={}, data_parent=self.data_parent)
        self.assertTrue(status["capable"])
        self.assertFalse(status["enabled"])

    def test_discard_removes_state_and_meta(self):
        self._write_meta()
        self.assertTrue(parity_resume.discard_resume_state(self.game, self.data_parent))
        self.assertFalse((self.sdir / "state.json").exists())
        self.assertFalse((self.sdir / "resume.bin").exists())
        self.assertFalse(parity_resume.discard_resume_state(self.game, self.data_parent))


class ControlledEmulatorRoundTripTests(unittest.TestCase):
    """Proves real clean Play vs explicit Resume argv & file bytes via controlled fixture."""

    @unittest.skipIf(os.name == "nt", "POSIX shell fixture")
    def test_retroarch_clean_vs_resume_roundtrip_and_unicode_rom(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_parent = root / "data"
            rom = _write(root / "roms" / "星のカービィ.sfc", b"ROM")
            sram = _write(root / "roms" / "星のカービィ.srm", b"ORIG-SRAM")
            log_file = root / "ra.log"
            fake_ra = root / "fake_ra.sh"
            fake_ra.write_text(
                f"""#!/bin/sh
LOG={str(log_file)!r}
CFG=""
ROM=""
while [ $# -gt 0 ]; do
  case "$1" in
    -s|--save) echo "HAZARD_S=$2" >> "$LOG"; exit 99 ;;
    --appendconfig) CFG="$2"; shift 2 ;;
    -L) shift 2 ;;
    *) ROM="$1"; shift ;;
  esac
done
AUTO_SAVE=$(sed -n 's/^savestate_auto_save = "\\(.*\\)"/\\1/p' "$CFG")
AUTO_LOAD=$(sed -n 's/^savestate_auto_load = "\\(.*\\)"/\\1/p' "$CFG")
STATE_DIR=$(sed -n 's/^savestate_directory = "\\(.*\\)"/\\1/p' "$CFG")
STEM=$(basename "$ROM" .sfc)
AUTO="$STATE_DIR/$STEM.state.auto"
LOADED="CLEAN"
if [ "$AUTO_LOAD" = "true" ] && [ -f "$AUTO" ]; then
  LOADED=$(cat "$AUTO")
fi
echo "LOAD=$LOADED AUTO_LOAD=$AUTO_LOAD AUTO_SAVE=$AUTO_SAVE" >> "$LOG"
if [ "$AUTO_SAVE" = "true" ]; then
  printf '%s->SAVED' "$LOADED" > "$AUTO"
fi
""",
                encoding="utf-8",
            )
            os.chmod(fake_ra, 0o755)

            adapter = {
                "adapter_id": "t1-ra-rt",
                "emulator_id": "org.libretro.RetroArch",
                "label": "FakeRA",
                "platform": "SNES",
                "extensions": ["sfc"],
                "native_exe": str(fake_ra),
                "flatpak_app_id": "",
                "startup_args": ["-L", "{retroarch_core}", "{path}"],
                "retroarch_core": "snes9x_libretro.so",
                "executable_patterns": [],
                "state": {
                    "kind": "retroarch",
                    "template": ["--appendconfig", "{state_config}"],
                    "capture": ["--appendconfig", "{state_config}"],
                    "glob": ["*.state*"],
                },
            }
            registry = defs._registry()
            registry["by_adapter_id"]["t1-ra-rt"] = adapter
            self.addCleanup(registry["by_adapter_id"].pop, "t1-ra-rt", None)
            game = _game(emulator_adapter_id="t1-ra-rt", path=str(rom), game_id="g-ra-py-rt")

            # Run 1: Clean Play
            plan1 = defs.resolve_launch(game, {}, data_dir=str(data_parent))
            arm1 = parity_resume.arm_resume_launch(
                game, plan1["args"], adapter=plan1["adapter"], precedence=plan1["precedence"],
                settings={}, resume=False, data_parent=data_parent, launch_id="L1", config_paths=[],
            )
            subprocess.run(arm1["args"], check=True)
            cap1 = parity_resume.collect_resume_capture(arm1["armed"], {}, game, data_parent=data_parent)
            self.assertTrue(cap1["captured"])
            cid1 = cap1["meta"]["capture_id"]

            # Run 2: Explicit Resume of cid1
            plan2 = defs.resolve_launch(game, {}, data_dir=str(data_parent))
            arm2 = parity_resume.arm_resume_launch(
                game, plan2["args"], adapter=plan2["adapter"], precedence=plan2["precedence"],
                settings={}, resume=True, expected_capture_id=cid1,
                data_parent=data_parent, launch_id="L2", config_paths=[],
            )
            subprocess.run(arm2["args"], check=True)
            cap2 = parity_resume.collect_resume_capture(arm2["armed"], {}, game, data_parent=data_parent)
            self.assertTrue(cap2["captured"])

            # Run 3: Clean Play again
            plan3 = defs.resolve_launch(game, {}, data_dir=str(data_parent))
            arm3 = parity_resume.arm_resume_launch(
                game, plan3["args"], adapter=plan3["adapter"], precedence=plan3["precedence"],
                settings={}, resume=False, data_parent=data_parent, launch_id="L3", config_paths=[],
            )
            subprocess.run(arm3["args"], check=True)

            self.assertEqual(
                log_file.read_text(encoding="utf-8").splitlines(),
                [
                    "LOAD=CLEAN AUTO_LOAD=false AUTO_SAVE=true",
                    "LOAD=CLEAN->SAVED AUTO_LOAD=true AUTO_SAVE=true",
                    "LOAD=CLEAN AUTO_LOAD=false AUTO_SAVE=true",
                ],
            )
            self.assertEqual(sram.read_bytes(), b"ORIG-SRAM")



class EdgeCaseAndMomentIntegrityTests(unittest.TestCase):
    """Covers Moment validation, corrupt/ambiguous states, manual-slot config variants, and fallbacks."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_parent = Path(self.tmp.name)
        self.rom = _write(self.data_parent / "roms" / "Chrono.sfc", b"ROM")
        self.adapter = {
            "adapter_id": "t1-edge-ra",
            "emulator_id": "org.libretro.RetroArch",
            "label": "FakeRA",
            "platform": "SNES",
            "extensions": ["sfc"],
            "native_exe": FAKE_EMULATOR,
            "flatpak_app_id": "",
            "startup_args": ["-L", "{retroarch_core}", "{path}"],
            "retroarch_core": "snes9x_libretro.so",
            "executable_patterns": [],
            "state": {
                "kind": "retroarch",
                "template": ["--appendconfig", "{state_config}"],
                "capture": ["--appendconfig", "{state_config}"],
                "glob": ["*.state*"],
            },
        }
        registry = defs._registry()
        registry["by_adapter_id"]["t1-edge-ra"] = self.adapter
        self.addCleanup(registry["by_adapter_id"].pop, "t1-edge-ra", None)
        self.game = _game(emulator_adapter_id="t1-edge-ra", path=str(self.rom))
        self.sdir = parity_resume.state_dir_for(self.game, self.data_parent)

    def test_state_key_and_dir_and_eligibility_edge_cases(self):
        self.assertEqual(parity_resume.state_key({"game_id": ".."})[:5], "game-")
        self.assertEqual(len(parity_resume.state_key({"name": "A", "path": "/p"})), 16)
        self.assertEqual(parity_resume.adapter_state(None)["kind"], "none")
        self.assertFalse(parity_resume._is_mame_adapter(None))
        self.assertIsNotNone(parity_resume.detect_unsafe_state_template({
            "adapter_id": "retroarch-x",
            "state": {"kind": "retroarch", "template": ["--save={state_path}"], "capture": [], "glob": []},
        }))
        self.assertTrue(parity_resume.is_hardcore_restricted({"ra_game_id": "99"}, None, {"ra_hardcore": True}))
        self.assertFalse(parity_resume.is_hardcore_restricted({}, None, {"ra_hardcore": True}))
        self.assertTrue(parity_resume.is_hardcore_restricted(
            {}, {"adapter_id": "dolphin-gc", "emulator_id": "org.dolphinemu.dolphin-emu", "state": {"kind": "adapter-cli"}},
            {"ra_hardcore": True},
        ))
        self.assertEqual(parity_resume._safe_single_component("../bad"), "")
        self.assertEqual(parity_resume._rom_stem_for({}), "")
        self.assertTrue(parity_resume._is_manual_ra_slot_name("foo.state", "foo"))
        self.assertEqual(parity_resume.emulator_fingerprint(None), "uninstalled")
        self.assertEqual(defs.effective_core_for_adapter(None), "")
        self.assertFalse(parity_resume.match_rel_path_glob("", "a.sta"))
        self.assertFalse(parity_resume.match_segment_glob("a*b", "a_c"))
        self.assertTrue(parity_resume._is_excluded_filename("save.srm", "retroarch"))
        self.assertFalse(parity_resume.is_stale(None, self.adapter))

        # Flatpak fingerprint + version fallback (force Flatpak prefix so macOS/Windows also cover it)
        fp_adapter = dict(self.adapter, native_exe="", flatpak_app_id="org.libretro.RetroArch")
        with patch(
            "pkg.parity.parity_resume.detect_adapter_prefix",
            return_value=["flatpak", "run", "org.libretro.RetroArch"],
        ), patch("pkg.parity.parity_resume.subprocess.run", side_effect=OSError("no flatpak")):
            fp = parity_resume.emulator_fingerprint(fp_adapter)
        self.assertIn("flatpak:org.libretro.RetroArch:unknown", fp)
        with patch("pkg.parity.parity_resume.subprocess.run", return_value=MagicMock(stdout="1.22.2\n")):
            self.assertEqual(parity_resume._flatpak_version("org.libretro.RetroArch"), "1.22.2")

        # Armed launch cache eviction
        for i in range(parity_resume._MAX_ARMED_CACHE + 2):
            parity_resume._record_armed_launch(f"lid-{i}", {"i": i})
        self.assertIsNone(parity_resume.pop_armed_launch("lid-0"))
        self.assertIsNotNone(parity_resume.pop_armed_launch(f"lid-{parity_resume._MAX_ARMED_CACHE + 1}"))
        self.assertIsNone(parity_resume.pop_armed_launch(""))

    def test_manual_slot_detection_variants(self):
        self.assertIsNone(parity_resume.detect_retroarch_manual_slots_with_configs({}, self.sdir, []))
        # Beside-ROM manual slot detected
        beside = _write(self.rom.parent / "Chrono.state", b"manual")
        self.assertEqual(
            parity_resume.detect_retroarch_manual_slots_with_configs(self.game, self.sdir, []),
            beside.resolve(),
        )
        beside.unlink()

        # Config variants: default, :/, ~/, sorted subdir, missing config, pointing at own state_dir
        cfg_dir = self.data_parent / "ra_cfg"
        cfg_dir.mkdir()
        states_sub = cfg_dir / "states" / "snes9x"
        slot_sub = _write(states_sub / "Chrono.state2", b"manual-sub")
        cfg_sorted = cfg_dir / "sorted.cfg"
        cfg_sorted.write_text('# comment\nsavestate_directory = "default"\nsort_savestates_enable = "true"\n', encoding="utf-8")
        self.assertEqual(
            parity_resume.detect_retroarch_manual_slots_with_configs(
                self.game, self.sdir, [cfg_dir / "missing.cfg", cfg_sorted]
            ),
            slot_sub.resolve(),
        )
        cfg_colon = cfg_dir / "colon.cfg"
        cfg_colon.write_text('savestate_directory = ":/states"\nsort_savestates_by_content_enable = "true"\n', encoding="utf-8")
        self.assertEqual(
            parity_resume.detect_retroarch_manual_slots_with_configs(self.game, self.sdir, [cfg_colon]),
            slot_sub.resolve(),
        )
        cfg_own = cfg_dir / "own.cfg"
        cfg_own.write_text(f'savestate_directory = "{self.sdir}"\n', encoding="utf-8")
        self.sdir.mkdir(parents=True, exist_ok=True)
        self.assertIsNone(
            parity_resume.detect_retroarch_manual_slots_with_configs(self.game, self.sdir, [cfg_own])
        )
        # Default config path resolver with XDG_CONFIG_HOME and Flatpak
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(cfg_dir)}):
            paths = parity_resume._default_ra_config_paths(self.adapter)
            self.assertEqual(paths[0], cfg_dir / "retroarch" / "retroarch.cfg")
        fp_adapter = dict(self.adapter, native_exe="", flatpak_app_id="org.libretro.RetroArch")
        with patch(
            "pkg.parity.parity_resume.detect_adapter_prefix",
            return_value=["flatpak", "run", "org.libretro.RetroArch"],
        ):
            fp_paths = parity_resume._default_ra_config_paths(fp_adapter)
        self.assertIn("org.libretro.RetroArch", str(fp_paths[0]))

    def test_validate_moment_resume_target_and_arm_dict_resume(self):
        # Missing/non-immutable/bad-prefix/stale/missing-file/size-mismatch/sha-mismatch
        for bad_link, code in [
            (None, "MOMENT_RESUME_MISSING"),
            ({"immutable": False}, "MOMENT_RESUME_MISSING"),
            ({"immutable": True, "file": "other.state"}, "MOMENT_RESUME_INVALID"),
            ({"immutable": True, "file": "moments/m.state", "adapter_id": "wrong"}, "MOMENT_RESUME_STALE"),
            ({"immutable": True, "file": "moments/m.state", "adapter_id": "t1-edge-ra", "emulator_version": "old"}, "MOMENT_RESUME_STALE"),
            ({"immutable": True, "file": "moments/missing.state", "adapter_id": "t1-edge-ra", "emulator_version": parity_resume.emulator_fingerprint(self.adapter)}, "MOMENT_RESUME_MISSING"),
        ]:
            with self.assertRaises(parity_resume.ResumeError) as ctx:
                parity_resume.validate_moment_resume_target(
                    self.game, self.adapter, {}, bad_link, data_parent=self.data_parent
                )
            self.assertEqual(ctx.exception.code, code)

        snap = _write(self.sdir / "moments" / "m1.state", b"MOMENT-DATA")
        good_sha = hashlib.sha256(b"MOMENT-DATA").hexdigest()
        fp = parity_resume.emulator_fingerprint(self.adapter)

        # Empty file rejected
        empty_snap = _write(self.sdir / "moments" / "empty.state", b"")
        with self.assertRaises(parity_resume.ResumeError) as ctx:
            parity_resume.validate_moment_resume_target(
                self.game, self.adapter, {},
                {"immutable": True, "file": "moments/empty.state", "adapter_id": "t1-edge-ra", "emulator_version": fp},
                data_parent=self.data_parent,
            )
        self.assertEqual(ctx.exception.code, "MOMENT_RESUME_INVALID")
        empty_snap.unlink()

        # Size mismatch & sha mismatch
        for bad_extra in ({"size": 999}, {"sha256": "0" * 64}):
            link = {
                "immutable": True, "file": "moments/m1.state", "adapter_id": "t1-edge-ra",
                "emulator_version": fp, "size": len(b"MOMENT-DATA"), "sha256": good_sha, **bad_extra,
            }
            with self.assertRaises(parity_resume.ResumeError) as ctx:
                parity_resume.validate_moment_resume_target(
                    self.game, self.adapter, {}, link, data_parent=self.data_parent
                )
            self.assertEqual(ctx.exception.code, "MOMENT_RESUME_INVALID")

        # Valid Moment dict armed directly via arm_resume_launch (without any state.json!)
        valid_link = {
            "immutable": True, "file": "moments/m1.state", "adapter_id": "t1-edge-ra",
            "emulator_version": fp, "size": len(b"MOMENT-DATA"), "sha256": good_sha,
        }
        armed = parity_resume.arm_resume_launch(
            self.game, ["/bin/retroarch", str(self.rom)],
            profiles={}, settings={}, resume=valid_link,
            data_parent=self.data_parent, config_paths=[],
        )
        self.assertTrue(armed["resumed_from_state"])
        self.assertEqual((self.sdir / "Chrono.state.auto").read_bytes(), b"MOMENT-DATA")
        self.assertTrue(snap.is_file())

    def test_corrupt_meta_game_id_mismatch_ambiguous_capture_and_merged_managed_settings(self):
        self.sdir.mkdir(parents=True, exist_ok=True)
        # Corrupt JSON & non-object JSON
        (self.sdir / "state.json").write_text("{bad json", encoding="utf-8")
        st = parity_resume.resume_status(self.game, {}, profiles={}, data_parent=self.data_parent, config_paths=[])
        self.assertTrue(st["corrupt"])
        with self.assertRaises(parity_resume.ResumeError) as ctx:
            parity_resume.validate_resume_action(self.game, self.adapter, {}, data_parent=self.data_parent)
        self.assertEqual(ctx.exception.code, "RESUME_STATE_CORRUPT")

        (self.sdir / "state.json").write_text("[]", encoding="utf-8")
        self.assertEqual(parity_resume._load_meta_checked(self.sdir)[0], "corrupt")

        # game_id mismatch
        (self.sdir / "state.json").write_text(json.dumps({"game_id": "other-game", "file": "x.state"}), encoding="utf-8")
        st = parity_resume.resume_status(self.game, {}, profiles={}, data_parent=self.data_parent, config_paths=[])
        self.assertEqual(st["reason"], "game-id-mismatch")
        with self.assertRaises(parity_resume.ResumeError) as ctx:
            parity_resume.validate_resume_action(self.game, self.adapter, {}, data_parent=self.data_parent)
        self.assertEqual(ctx.exception.reason, "game-id-mismatch")

        # Empty file reference
        (self.sdir / "state.json").write_text(json.dumps({"game_id": self.game["game_id"], "file": ""}), encoding="utf-8")
        with self.assertRaises(parity_resume.ResumeError) as ctx:
            parity_resume.validate_resume_action(self.game, self.adapter, {}, data_parent=self.data_parent)
        self.assertEqual(ctx.exception.code, "RESUME_STATE_CORRUPT")

        # Empty state file rejected in status & validate
        _write(self.sdir / "empty.state", b"")
        (self.sdir / "state.json").write_text(json.dumps({"file": "empty.state"}), encoding="utf-8")
        st = parity_resume.resume_status(self.game, {}, profiles={}, data_parent=self.data_parent, config_paths=[])
        self.assertTrue(st["corrupt"])
        with self.assertRaises(parity_resume.ResumeError) as ctx:
            parity_resume.validate_resume_action(self.game, self.adapter, {}, data_parent=self.data_parent)
        self.assertEqual(ctx.exception.code, "RESUME_STATE_CORRUPT")
        (self.sdir / "empty.state").unlink()
        (self.sdir / "state.json").unlink()

        # Managed state_root + unreadable --appendconfig= chaining
        state_root = {"emulator_settings": {"retroarch": {"managed": True, "global": {"run_ahead": 2}}}}
        res = parity_resume.arm_resume_launch(
            self.game,
            ["/bin/retroarch", "--appendconfig=/nonexistent/user.cfg", str(self.rom)],
            profiles={}, settings={}, state_root=state_root,
            resume=False, data_parent=self.data_parent, launch_id="L-merge", config_paths=[],
        )
        cfg_arg = res["args"][res["args"].index("--appendconfig") + 1]
        self.assertIn(f"{Path('/nonexistent/user.cfg')}|", cfg_arg)
        session_cfg_text = (self.sdir / parity_resume.RA_CONFIG_NAME).read_text(encoding="utf-8")
        self.assertIn('run_ahead_enabled = "true"', session_cfg_text)

        # Pop armed launch via collect_resume_state(launch_id="L-merge") + legacy archive pruning
        _write(self.sdir / "archive" / "1-old.state", b"old1")
        _write(self.sdir / "archive" / "2-old.state", b"old2")
        _write(self.sdir / "Chrono.state.auto", b"FRESH-MERGED")
        meta = parity_resume.collect_resume_state(
            self.game, {"state_retention": 1}, profiles={}, data_parent=self.data_parent, launch_id="L-merge"
        )
        self.assertIsNotNone(meta)
        self.assertEqual(list((self.sdir / "archive").glob("*")), [])

        # Ambiguous tied state files (same mtime_ns, different bytes, neither matches expected)
        armed = parity_resume.arm_resume_launch(
            self.game, ["/bin/retroarch", str(self.rom)],
            profiles={}, settings={}, resume=False, data_parent=self.data_parent, config_paths=[],
        )["armed"]
        p1 = _write(self.sdir / "other1.state", b"AAA")
        p2 = _write(self.sdir / "other2.state", b"BBB")
        ts = time.time_ns() + 10_000_000
        os.utime(p1, ns=(ts, ts))
        os.utime(p2, ns=(ts, ts))
        amb = parity_resume.collect_resume_capture(armed, {}, self.game, data_parent=self.data_parent)
        self.assertFalse(amb["captured"])
        self.assertEqual(amb["reason"], "ambiguous-state")

        # Effective launch inputs (emulator_platform_settings + launch_profile)
        eff_g, eff_p = parity_resume._effective_launch_inputs(
            {"platform": "SNES", "launch_profile": "alt"},
            {"alt": "custom-alt {path}"},
            {"emulator_platform_settings": {"SNES": {"adapter_id": "t1-edge-ra", "retroarch_core": "bsnes_libretro.so"}}},
        )
        self.assertEqual(eff_g["emulator_adapter_id"], "t1-edge-ra")
        self.assertEqual(eff_g["retroarch_core"], "bsnes_libretro.so")
        self.assertEqual(eff_p, {"SNES": "custom-alt {path}"})

        # Fallback collect_resume_state with started_at rejects older file
        p1.unlink()
        p2.unlink()
        old = _write(self.sdir / "Chrono.state.auto", b"OLD")
        old_ts = 1_000_000_000
        os.utime(old, (old_ts, old_ts))
        self.assertIsNone(parity_resume.collect_resume_state(
            self.game, {}, profiles={}, data_parent=self.data_parent, started_at=old_ts + 100
        ))
        old.unlink()

        # Disabled / state-dir mismatch / streaming errors
        self.assertEqual(
            parity_resume.collect_resume_capture(armed, {"quick_resume_enabled": False}, self.game, data_parent=self.data_parent)["reason"],
            "disabled",
        )
        bad_armed = dict(armed, state_dir=str(self.data_parent / "wrong"))
        self.assertEqual(
            parity_resume.collect_resume_capture(bad_armed, {}, self.game, data_parent=self.data_parent)["reason"],
            "state-dir-mismatch",
        )
        with self.assertRaises(ValueError):
            parity_resume.streaming_sha256_bounded(self.sdir / "does-not-exist")
        big = _write(self.sdir / "big.state", b"0" * 64)
        with self.assertRaises(ValueError):
            parity_resume.streaming_sha256_bounded(big, max_bytes=16)
        big.unlink()

        # resolve_launch adapter fallback when build_adapter_argv raises FileNotFoundError
        with patch.object(defs, "build_adapter_argv", side_effect=FileNotFoundError("no emu")):
            resolved = defs.resolve_launch(self.game, {}, data_dir=str(self.data_parent))
        self.assertEqual(resolved["precedence"], "direct_exe")
        self.assertIsNone(resolved["adapter"])

    def test_security_cleanup_eligibility_and_legacy_upgrade_branches(self):
        # _require_resume_eligible direct refusal checks
        for game_arg, adp_arg, set_arg, code in [
            (self.game, self.adapter, {"quick_resume_enabled": False}, "QUICK_RESUME_DISABLED"),
            ({**self.game, "path": "/nonexistent/rom.sfc"}, self.adapter, {}, "RESUME_PATH_MISSING"),
            (self.game, {**self.adapter, "state": {"kind": "retroarch", "template": ["-s", "{state_path}"], "capture": [], "glob": []}}, {}, "RESUME_UNSAFE_TEMPLATE"),
            (self.game, {**self.adapter, "state": {"kind": "none", "template": [], "capture": [], "glob": []}}, {}, "RESUME_UNSUPPORTED"),
            (self.game, self.adapter, {"ra_hardcore": True}, "RESUME_HARDCORE_RESTRICTED"),
        ]:
            with self.assertRaises(parity_resume.ResumeError) as ctx:
                parity_resume._require_resume_eligible(game_arg, adp_arg, set_arg)
            self.assertEqual(ctx.exception.code, code)

        # validate_resume_action size mismatch & sha256 mismatch
        self.sdir.mkdir(parents=True, exist_ok=True)
        _write(self.sdir / "resume.state", b"ACTUAL")
        (self.sdir / "state.json").write_text(json.dumps({
            "adapter_id": "t1-edge-ra",
            "emulator_version": parity_resume.emulator_fingerprint(self.adapter),
            "file": "resume.state",
            "size": 999,
        }), encoding="utf-8")
        with self.assertRaises(parity_resume.ResumeError) as ctx:
            parity_resume.validate_resume_action(self.game, self.adapter, {}, data_parent=self.data_parent)
        self.assertEqual(ctx.exception.code, "RESUME_STATE_CORRUPT")

        (self.sdir / "state.json").write_text(json.dumps({
            "adapter_id": "t1-edge-ra",
            "emulator_version": parity_resume.emulator_fingerprint(self.adapter),
            "file": "resume.state",
            "size": len(b"ACTUAL"),
            "sha256": "0" * 64,
        }), encoding="utf-8")
        with self.assertRaises(parity_resume.ResumeError) as ctx:
            parity_resume.validate_resume_action(self.game, self.adapter, {}, data_parent=self.data_parent)
        self.assertEqual(ctx.exception.code, "RESUME_STATE_CORRUPT")

        # Upgrade from legacy 3.1 state.json (no `generations` list) preserves legacy entry under retention=2
        (self.sdir / "state.json").write_text(json.dumps({
            "adapter_id": "t1-edge-ra",
            "emulator_version": parity_resume.emulator_fingerprint(self.adapter),
            "file": "resume.state",
            "capture_id": "capture-legacy",
            "size": len(b"ACTUAL"),
            "sha256": hashlib.sha256(b"ACTUAL").hexdigest(),
        }), encoding="utf-8")
        _write(self.sdir / "zero.state", b"")  # empty file ignored during capture
        _write(self.sdir / "Chrono.state.auto", b"UPGRADED-GEN")
        meta = parity_resume.collect_resume_state(
            self.game, {"state_retention": 2}, profiles={}, data_parent=self.data_parent
        )
        self.assertEqual(len(meta["generations"]), 2)
        self.assertEqual(meta["generations"][1]["file"], "resume.state")

        # Explicit resume with existing manual slot beside ROM loads checkpoint but leaves auto-save off
        beside = _write(self.rom.parent / "Chrono.state0", b"manual")
        self.addCleanup(lambda: beside.unlink(missing_ok=True))
        resumed = parity_resume.arm_resume_launch(
            self.game, ["/bin/retroarch", str(self.rom)],
            profiles={}, settings={}, resume=True, data_parent=self.data_parent, config_paths=[],
        )
        self.assertTrue(resumed["resumed_from_state"])
        self.assertFalse(resumed["armed"]["capture_armed"])
        self.assertIn('savestate_auto_save = "false"', (self.sdir / parity_resume.RA_CONFIG_NAME).read_text(encoding="utf-8"))
        beside.unlink()

        # Missing explicit moments/... path raises FileNotFoundError (never falls back to rolling)
        with self.assertRaises(FileNotFoundError):
            parity_resume.arm_resume_launch(
                self.game, ["/bin/retroarch", str(self.rom)],
                profiles={}, settings={}, resume="moments/does-not-exist.state",
                data_parent=self.data_parent, config_paths=[],
            )

        # CleanPlay with empty capture template is a safe no-op
        no_cap = dict(self.adapter, adapter_id="t1-edge-nocap", state={"kind": "adapter-cli", "template": ["--s={state_path}"], "capture": [], "glob": ["*.s??"]})
        clean_nocap = parity_resume.arm_resume_launch(
            self.game, ["/bin/emu", str(self.rom)], adapter=no_cap, precedence="game_adapter",
            settings={}, resume=False, data_parent=self.data_parent,
        )
        self.assertIsNone(clean_nocap["armed"])

        # collect_resume_capture skips when capture_armed=False
        self.assertEqual(
            parity_resume.collect_resume_capture({"capture_armed": False, "kind": "retroarch", "capture": []}, {}, self.game, data_parent=self.data_parent)["reason"],
            "capture-unsupported",
        )

        # Helper edge cases: _mame_machine_for from target_rel, _apply_rendered_state_args extra flag, non-regular & temp cleanup
        self.assertEqual(parity_resume._mame_machine_for({}, None, "galaga/slot.sta"), "galaga")
        self.assertIn("--extra", parity_resume._apply_rendered_state_args(
            ["ra", "rom.sfc"], ["--appendconfig", "/tmp/c.cfg", "--extra"],
            is_retroarch=True, session_cfg=Path("/tmp/c.cfg"), unreadable_cfgs=[],
        ))
        self.assertFalse(parity_resume._is_excluded_filename("noext", "adapter-cli"))
        self.assertEqual(parity_resume._safe_state_file(self.sdir, "/abs/path"), None)
        self.assertEqual(parity_resume._safe_state_path(self.sdir, self.data_parent / "other"), None)
        with self.assertRaises(ValueError):
            parity_resume.streaming_sha256_bounded(self.sdir)  # directory is not regular file
        with self.assertRaises(ValueError):
            parity_resume._atomic_copy_state_file(self.sdir / "zero.state", self.sdir / "out.state")
        with patch.object(parity_resume.subprocess, "run", side_effect=ValueError("mocked Popen")):
            self.assertIsNone(parity_resume._flatpak_version("org.libretro.RetroArch"))
        with patch.object(parity_resume.subprocess, "run", return_value=unittest.mock.Mock(stdout=None)):
            self.assertIsNone(parity_resume._flatpak_version("org.libretro.RetroArch"))
        with patch.object(parity_resume, "_write_state_text", side_effect=OSError("fail")):
            with self.assertRaises(OSError):
                parity_resume._atomic_write_state_text(self.sdir / "tmp_fail.json", "{}")

        # Symlink guards on root, generations dir, streaming, and atomic write
        sym_root = self.data_parent / "sym_base"
        outside = self.data_parent / "outside_dir"
        outside.mkdir()
        sym_root.mkdir()
        try:
            (sym_root / parity_resume.RESUME_DIRNAME).symlink_to(outside, target_is_directory=True)
            with self.assertRaises(ValueError):
                parity_resume.state_dir_for(self.game, sym_root)
            sym_file = self.sdir / "sym.state"
            sym_file.symlink_to(self.rom)
            with self.assertRaises(ValueError):
                parity_resume.streaming_sha256_bounded(sym_file)
            with self.assertRaises(ValueError):
                parity_resume._atomic_copy_state_file(self.rom, sym_file)
            with self.assertRaises(OSError):
                parity_resume._atomic_write_state_text(sym_file, "{}")
            sym_file.unlink()
        except OSError:
            pass


class LaunchPipelineTests(unittest.TestCase):
    """launch.py call-site threading (start path + finish_session capture)."""

    def setUp(self):
        from pkg.state.registry import PENDING_LAUNCHES, PROCESSES, RUNNING
        RUNNING.clear()
        PROCESSES.clear()
        PENDING_LAUNCHES.clear()
        self.addCleanup(RUNNING.clear)
        self.addCleanup(PROCESSES.clear)
        self.addCleanup(PENDING_LAUNCHES.clear)
        self.state = {
            "games": [{"game_id": "g1", "name": "Game", "path": FAKE_EMULATOR}],
            "profiles": {},
            "settings": {},
            "history": [],
            "active_sessions": [],
        }
        self.process = MagicMock(pid=4321)
        self.process.poll.return_value = None

    def test_start_game_threads_resume_and_expected_capture_id(self):
        spy = MagicMock(side_effect=lambda game, args, **kwargs: list(args))
        _deps.register("inject_resume_args", spy)
        self.addCleanup(_deps._REGISTRY.pop, "inject_resume_args", None)
        with patch.multiple(
            webapp_state,
            load_state=MagicMock(return_value=self.state),
            _resolve_start_game=MagicMock(return_value=(self.state["games"][0], 0)),
            _start_launch_command=MagicMock(
                return_value=([FAKE_EMULATOR, "-c", "pass"], tempfile.gettempdir())
            ),
            _apply_start_plugins=MagicMock(side_effect=lambda game, args, cwd: (args, cwd)),
            _validate_start_command=MagicMock(),
            apply_perf_profile=MagicMock(return_value=MagicMock(restore=MagicMock())),
            update_state=MagicMock(side_effect=lambda mutator: mutator(self.state)),
            _annotate_gamescope_start=MagicMock(),
            _publish_start_events=MagicMock(),
            finish_session=MagicMock(),
        ), patch(
            "pkg.state.launch.subprocess",
            MagicMock(Popen=MagicMock(return_value=self.process)),
        ), patch("pkg.state.launch.threading.Thread"):
            entry = webapp_state.start_game(0, resume=True, expected_capture_id="capture-xyz")
        self.assertTrue(entry["launch_id"])
        self.assertTrue(entry["resumed_from_state"])
        self.assertEqual(spy.call_args.kwargs.get("resume"), True)
        self.assertEqual(spy.call_args.kwargs.get("expected_capture_id"), "capture-xyz")

    def test_start_game_clean_by_default(self):
        spy = MagicMock(side_effect=lambda game, args, **kwargs: list(args))
        _deps.register("inject_resume_args", spy)
        self.addCleanup(_deps._REGISTRY.pop, "inject_resume_args", None)
        with patch.multiple(
            webapp_state,
            load_state=MagicMock(return_value=self.state),
            _resolve_start_game=MagicMock(return_value=(self.state["games"][0], 0)),
            _start_launch_command=MagicMock(
                return_value=([FAKE_EMULATOR, "-c", "pass"], tempfile.gettempdir())
            ),
            _apply_start_plugins=MagicMock(side_effect=lambda game, args, cwd: (args, cwd)),
            _validate_start_command=MagicMock(),
            apply_perf_profile=MagicMock(return_value=MagicMock(restore=MagicMock())),
            update_state=MagicMock(side_effect=lambda mutator: mutator(self.state)),
            _annotate_gamescope_start=MagicMock(),
            _publish_start_events=MagicMock(),
            finish_session=MagicMock(),
        ), patch(
            "pkg.state.launch.subprocess",
            MagicMock(Popen=MagicMock(return_value=self.process)),
        ), patch("pkg.state.launch.threading.Thread"):
            entry = webapp_state.start_game(0)
        self.assertFalse(entry["resumed_from_state"])
        self.assertEqual(spy.call_args.kwargs.get("resume"), False)

    def test_finish_session_invokes_collect(self):
        spy = MagicMock(return_value=None)
        _deps.register("collect_resume_state", spy)
        self.addCleanup(_deps._REGISTRY.pop, "collect_resume_state", None)
        for name in ("backup_saves", "enforce_backup_limit",
                     "auto_attach_obs_recording", "close_store_client"):
            _deps.register(name, MagicMock())
            self.addCleanup(_deps._REGISTRY.pop, name, None)
        started = datetime.now()
        lease = MagicMock()
        with patch.multiple(
            webapp_state,
            load_state=MagicMock(return_value=self.state),
            update_state=MagicMock(side_effect=lambda mutator: mutator(self.state)),
            wait_for_exit=MagicMock(return_value=0),
            run_plugins=MagicMock(),
            session_event=MagicMock(),
            _publish_session_event=MagicMock(),
        ):
            webapp_state.RUNNING["L9"] = {"stable_game_id": "g1", "game": "Game"}
            webapp_state.PROCESSES["L9"] = self.process
            self.process.poll.return_value = 0
            webapp_state.finish_session("L9", 0, started, self.process, lease)
        spy.assert_called_once()
        self.assertEqual(spy.call_args.args[0]["name"], "Game")


class DeeplinkTests(unittest.TestCase):
    def test_parse_resume_moment_clip(self):
        from pkg.parity import parity_deeplinks
        self.assertEqual(parity_deeplinks.parse_uri("openbox://resume/g1"), {"action": "resume", "id": "g1"})
        self.assertEqual(parity_deeplinks.parse_uri("openbox://moment/g2"), {"action": "moment", "id": "g2"})
        self.assertEqual(parity_deeplinks.parse_uri("openbox://clip/g3"), {"action": "clip", "id": "g3"})
        self.assertEqual(parity_deeplinks.parse_uri("openbox://resume"), {"action": "resume", "id": ""})
        self.assertEqual(parity_deeplinks.parse_uri("openbox://bogus/x"), {"action": "bogus"})

    def test_dispatch_resume_posts_to_v2_route(self):
        from pkg.parity import parity_deeplinks
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "server.token").write_text("tok", encoding="utf-8")
            with patch.object(parity_deeplinks, "_server_responds", return_value=True), \
                 patch.object(parity_deeplinks, "api_request", side_effect=lambda *a, **k: calls.append(a) or {"ok": True}):
                rc = parity_deeplinks.dispatch_uri("openbox://resume/g1", tmp, port=8080)
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][3], "/api/v2/resume")
        self.assertEqual(calls[0][4], "POST")
        self.assertEqual(calls[0][5], {"game_id": "g1"})

    def test_dispatch_resume_numeric_id(self):
        from pkg.parity import parity_deeplinks
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "server.token").write_text("tok", encoding="utf-8")
            with patch.object(parity_deeplinks, "_server_responds", return_value=True), \
                 patch.object(parity_deeplinks, "api_request", side_effect=lambda *a, **k: calls.append(a) or {"ok": True}):
                rc = parity_deeplinks.dispatch_uri("openbox://resume/7", tmp, port=8080)
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][5], {"id": 7})

    def test_dispatch_moment_clip_open_shell_url(self):
        from pkg.parity import parity_deeplinks
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "server.token").write_text("tok", encoding="utf-8")
            with patch.object(parity_deeplinks, "_server_responds", return_value=True), \
                 patch("webbrowser.open") as opened:
                rc = parity_deeplinks.dispatch_uri("openbox://moment/g9", tmp, port=8080, open_browser=True)
        self.assertEqual(rc, 0)
        url = opened.call_args.args[0]
        self.assertIn("deeplink=moment", url)
        self.assertIn("id=g9", url)

    def test_build_launch_url_new_actions(self):
        from pkg.parity import parity_deeplinks
        self.assertIn("deeplink=resume", parity_deeplinks.build_launch_url("http://h/", "resume", id="g1"))
        self.assertIn("deeplink=moment", parity_deeplinks.build_launch_url("http://h/", "moment", id="g1"))
        self.assertIn("deeplink=clip", parity_deeplinks.build_launch_url("http://h/", "clip", id="g1"))


class WriteStateTextTests(unittest.TestCase):
    def test_write_error_does_not_close_descriptor_twice(self):
        import os as _os

        real_os_close = _os.close

        class FailingFile:
            def __init__(self, fd):
                self.fd = fd

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                real_os_close(self.fd)
                return False

            def write(self, _text):
                raise OSError("disk full")

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "state.json"
            real_close = _os.close
            closed = []
            with patch.object(parity_resume.os, "fdopen", side_effect=lambda fd, *a, **k: FailingFile(fd)), \
                    patch.object(parity_resume.os, "close", side_effect=lambda fd: (closed.append(fd), real_close(fd))):
                with self.assertRaises(OSError):
                    parity_resume._write_state_text(target, "{}")
            self.assertEqual(closed, [])


class ResumeSlotTests(unittest.TestCase):
    """Per-game resume slots (P7.3 + B3/B4) keep default behavior and reject slot drift."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_parent = Path(self.tmp.name)
        self.rom = _write(self.data_parent / "roms" / "pacman.zip", b"ZIP")
        self.adapter = {
            "adapter_id": "t1-slot",
            "emulator_id": "org.mamedev.MAME",
            "label": "Slot Emulator",
            "platform": "Arcade",
            "extensions": ["zip"],
            "native_exe": FAKE_EMULATOR,
            "flatpak_app_id": "",
            "startup_args": ["{path}"],
            "executable_patterns": [],
            "state": {
                "kind": "adapter-cli",
                "template": ["-state_directory", "{state_dir}", "-state", "{state_name}"],
                "capture": ["-state_directory", "{state_dir}", "-state", "{state_name}"],
                "glob": ["**/*.sta"],
            },
        }
        registry = defs._registry()
        registry["by_adapter_id"]["t1-slot"] = self.adapter
        self.addCleanup(registry["by_adapter_id"].pop, "t1-slot", None)

    def _game(self, **extra):
        return _game(emulator_adapter_id="t1-slot", path=str(self.rom), **extra)

    def _sdir(self, game):
        return parity_resume.state_dir_for(game, self.data_parent)

    def test_validate_resume_slot(self):
        self.assertEqual(parity_resume.validate_resume_slot(""), "")
        self.assertEqual(parity_resume.validate_resume_slot(None), "")
        self.assertEqual(parity_resume.validate_resume_slot("a"), "a")
        self.assertEqual(parity_resume.validate_resume_slot("A-b_9"), "A-b_9")
        self.assertEqual(parity_resume.validate_resume_slot("x" * 32), "x" * 32)
        for invalid in ("x" * 33, "bad slot", "..", "a/b", "é", "a.b"):
            with self.assertRaises(ValueError):
                parity_resume.validate_resume_slot(invalid)

    def test_slot_helpers_default_to_capture_slot(self):
        self.assertEqual(parity_resume.resume_slot_for({}), parity_resume.CAPTURE_SLOT)
        self.assertEqual(parity_resume.resume_slot_for({"resume_slot": ""}), parity_resume.CAPTURE_SLOT)
        self.assertEqual(parity_resume.resume_slot_for({"resume_slot": "myslot"}), "myslot")
        self.assertEqual(parity_resume.resume_state_name_for({}), parity_resume.RESUME_SLOT)
        self.assertEqual(parity_resume.resume_state_name_for({"resume_slot": "myslot"}), "myslot")
        with self.assertRaises(ValueError):
            parity_resume.resume_slot_for({"resume_slot": "../escape"})

    def test_capture_uses_custom_slot(self):
        game = self._game(resume_slot="myslot")
        args = parity_resume.inject_resume_args(
            game, ["/bin/true", str(self.rom)],
            profiles={}, settings={}, resume=False, data_parent=self.data_parent,
        )
        self.assertEqual(args[-1], "myslot")
        default = parity_resume.inject_resume_args(
            self._game(), ["/bin/true", str(self.rom)],
            profiles={}, settings={}, resume=False, data_parent=self.data_parent,
        )
        self.assertEqual(default[-1], parity_resume.CAPTURE_SLOT)

    def test_resume_loads_custom_slot_and_stages_copy(self):
        game = self._game(resume_slot="myslot")
        sdir = self._sdir(game)
        gen_rel = "generations/capture-slot1.sta"
        _write(sdir / gen_rel, b"slot-state")
        meta = {
            "adapter_id": "t1-slot",
            "emulator_version": parity_resume.emulator_fingerprint(self.adapter),
            "kind": "adapter-cli",
            "slot": "myslot",
            "machine": "pacman",
            "file": gen_rel,
            "sha256": hashlib.sha256(b"slot-state").hexdigest(),
            "size": len(b"slot-state"),
        }
        (sdir / parity_resume.STATE_META).write_text(json.dumps(meta), encoding="utf-8")
        args = parity_resume.inject_resume_args(
            game, ["/bin/true", str(self.rom)],
            profiles={}, settings={}, resume=True, data_parent=self.data_parent,
        )
        self.assertEqual(args[args.index("-state") + 1], "myslot")
        self.assertNotIn(parity_resume.RESUME_SLOT, args)
        self.assertEqual((sdir / "pacman" / "myslot.sta").read_bytes(), b"slot-state")

    def test_collect_records_custom_slot_and_machine(self):
        game = self._game(resume_slot="myslot")
        sdir = self._sdir(game)
        _write(sdir / "pacman" / "myslot.sta", b"slot-state")
        meta = parity_resume.collect_resume_state(
            game, {}, profiles={}, data_parent=self.data_parent,
        )
        self.assertEqual(meta["slot"], "myslot")
        self.assertEqual(meta["machine"], "pacman")
        self.assertTrue(meta["file"].startswith("generations/capture-"))
        self.assertEqual((sdir / meta["file"]).read_bytes(), b"slot-state")

    def test_invalid_slot_rejected_before_launch(self):
        game = self._game(resume_slot="bad slot")
        with self.assertRaises(ValueError):
            parity_resume.inject_resume_args(
                game, ["/bin/true", str(self.rom)],
                profiles={}, settings={}, resume=False, data_parent=self.data_parent,
            )


class OlderGenerationAndResilienceTests(unittest.TestCase):
    """PP-203/204/205/206/207/208: older generations, UTC stamps, and I/O races."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_parent = Path(self.tmp.name)
        self.rom = _write(self.data_parent / "roms" / "Chrono.sfc", b"ROM")
        self.adapter = {
            "adapter_id": "t1-gen-ra",
            "emulator_id": "org.libretro.RetroArch",
            "label": "FakeRA",
            "platform": "SNES",
            "extensions": ["sfc"],
            "native_exe": FAKE_EMULATOR,
            "flatpak_app_id": "",
            "startup_args": ["-L", "{retroarch_core}", "{path}"],
            "retroarch_core": "snes9x_libretro.so",
            "executable_patterns": [],
            "state": {
                "kind": "retroarch",
                "template": ["--appendconfig", "{state_config}"],
                "capture": ["--appendconfig", "{state_config}"],
                "glob": ["*.state*"],
            },
        }
        registry = defs._registry()
        registry["by_adapter_id"]["t1-gen-ra"] = self.adapter
        self.addCleanup(registry["by_adapter_id"].pop, "t1-gen-ra", None)
        self.game = _game(emulator_adapter_id="t1-gen-ra", path=str(self.rom))
        self.sdir = parity_resume.state_dir_for(self.game, self.data_parent)

    def _write_meta(self, meta):
        self.sdir.mkdir(parents=True, exist_ok=True)
        (self.sdir / "state.json").write_text(json.dumps(meta), encoding="utf-8")

    def _sha(self, data):
        return hashlib.sha256(data).hexdigest()

    def test_an_older_generation_is_checked_against_its_own_hash(self):
        """PP-203: the top-level hash describes only meta["file"]."""
        old_bytes, new_bytes = b"OLD-STATE", b"NEW-STATE"
        (self.sdir / "generations").mkdir(parents=True)
        _write(self.sdir / "generations" / "old.state", old_bytes)
        _write(self.sdir / "generations" / "new.state", new_bytes)
        self._write_meta({
            "adapter_id": "t1-gen-ra",
            "emulator_version": parity_resume.emulator_fingerprint(self.adapter),
            "file": "generations/new.state",
            "size": len(new_bytes),
            "sha256": self._sha(new_bytes),
            "capture_id": "capture-new",
            "generations": [
                {"file": "generations/new.state", "size": len(new_bytes),
                 "sha256": self._sha(new_bytes), "capture_id": "capture-new"},
                {"file": "generations/old.state", "size": len(old_bytes),
                 "sha256": self._sha(old_bytes), "capture_id": "capture-old"},
            ],
        })
        validated = parity_resume.validate_resume_action(
            self.game, self.adapter, {},
            data_parent=self.data_parent,
            relative_override="generations/old.state",
        )
        self.assertEqual(validated["relative_path"], "generations/old.state")
        self.assertEqual(validated["sha256"], self._sha(old_bytes))

        # The latest generation still validates as before.
        latest = parity_resume.validate_resume_action(
            self.game, self.adapter, {}, data_parent=self.data_parent,
        )
        self.assertEqual(latest["relative_path"], "generations/new.state")

        # A tampered older generation is still caught.
        _write(self.sdir / "generations" / "old.state", b"TAMPERED")
        with self.assertRaises(parity_resume.ResumeError) as ctx:
            parity_resume.validate_resume_action(
                self.game, self.adapter, {},
                data_parent=self.data_parent,
                relative_override="generations/old.state",
            )
        self.assertEqual(ctx.exception.code, "RESUME_STATE_CORRUPT")

    def test_captured_at_is_an_explicit_utc_instant(self):
        """PP-204: a bare stamp is re-read as local time by `Date.parse`."""
        self.sdir.mkdir(parents=True, exist_ok=True)
        _write(self.sdir / "Chrono.state.auto", b"STATEBYTES")

        armed = {
            "game_id": self.game["game_id"],
            "launch_id": "launch-1",
            "adapter_id": "t1-gen-ra",
            "emulator_version": "",
            "effective_core": "",
            "kind": "retroarch",
            "slot": "",
            "state_dir": str(self.sdir),
            "expected_output_rel": "Chrono.state.auto",
            "expected_globs": ["*.state*"],
            "template": [],
            "capture": ["--appendconfig", "{state_config}"],
            "capture_armed": True,
            "is_explicit_resume": False,
            "resumed_file": "",
            "resumed_capture_id": "",
            "started_at_ns": 0,
            "pre_launch_snapshot_taken": False,
            "pre_launch_files": [],
            "staged_files": [],
            "previous_capture_id": "",
            "previous_file": "",
            "rom_stem": "Chrono",
            "warnings": [],
            "precedence": "",
        }
        outcome = parity_resume.collect_resume_capture(
            armed, {}, self.game, data_parent=self.data_parent,
        )
        captured_at = outcome["meta"]["captured_at"]
        self.assertTrue(captured_at.endswith("+00:00"), captured_at)
        self.assertEqual(
            datetime.fromisoformat(captured_at).utcoffset(), timedelta(0), captured_at
        )

    def test_unreadable_directories_never_break_the_scan(self):
        """PP-205: one unreadable subdirectory must not abort resume."""
        self.sdir.mkdir(parents=True, exist_ok=True)
        _write(self.sdir / "Chrono.state.auto", b"STATE")
        self._write_meta({})
        (self.sdir / "state.json").unlink()
        rom_dir = self.rom.parent
        locked = rom_dir / "locked"
        locked.mkdir()
        _write(locked / "Chrono.state", b"MANUAL")
        real_iterdir = Path.iterdir

        def guarded_iterdir(path):
            if path.name == "locked":
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_iterdir(path)

        with patch.object(Path, "iterdir", guarded_iterdir):
            self.assertIsNone(
                parity_resume._find_manual_slot_in_dir(rom_dir, "Chrono", 1)
            )
            self.assertIsInstance(parity_resume._scan_state_candidates(
                self.sdir, "retroarch", ["*.state*"], parity_resume.CaptureLimits(),
            ), list)

    def test_state_meta_read_errors_are_reported_not_raised(self):
        self.sdir.mkdir(parents=True, exist_ok=True)
        _write(self.sdir / "state.json", b"{}")
        with patch("os.lstat", side_effect=OSError(errno.EIO, "I/O error")):
            kind, meta, detail = parity_resume._load_meta_checked(self.sdir)
        self.assertEqual(kind, "corrupt")
        self.assertIsNone(meta)
        self.assertIn("could not be read", detail)

    def test_later_appendconfig_lines_win(self):
        """PP-206: RetroArch is last-write-wins, so an override must survive."""
        base = _write(self.data_parent / "base.cfg", b'video_shader_enable = "false"\n')
        override = _write(self.data_parent / "override.cfg", b'video_shader_enable = "true"\n')
        merged, unreadable = parity_resume._collect_merged_ra_lines(
            ["retroarch", "--appendconfig", f"{base}|{override}", "rom.sfc"], None, "SNES",
        )
        self.assertEqual(merged, ['video_shader_enable = "true"'])
        self.assertEqual(unreadable, [])

    def test_collect_resume_state_honours_platform_settings(self):
        """PP-207: the restart fallback must use the same inputs as the launch."""
        self.sdir.mkdir(parents=True, exist_ok=True)
        _write(self.sdir / "Chrono.state.auto", b"STATEBYTES")
        game = dict(self.game)
        game.pop("retroarch_core", None)
        settings = {"emulator_platform_settings": {"SNES": {"retroarch_core": "bsnes_libretro.so"}}}

        adopted = parity_resume.collect_resume_state(
            game, settings, data_parent=self.data_parent,
            which=lambda name: "/usr/bin/retroarch",
        )
        self.assertIsNotNone(adopted)
        self.assertIn("bsnes", adopted["effective_core"])
        # And it is therefore not immediately stale against `resume_status`.
        status = parity_resume.resume_status(
            game, settings, data_parent=self.data_parent,
            which=lambda name: "/usr/bin/retroarch",
        )
        self.assertFalse(status["stale"])

    def test_macos_and_windows_retroarch_config_paths_are_offered(self):
        """PP-208: without them a macOS/Windows user's manual slots are hidden."""
        home = Path.home()
        with patch.object(parity_resume, "_is_macos", lambda: True):
            paths = parity_resume._default_ra_config_paths(self.adapter, which=lambda n: "")
        self.assertIn(
            home / "Library" / "Application Support" / "RetroArch" / "config" / "retroarch.cfg",
            paths,
        )
        with patch.object(parity_resume, "_is_windows", lambda: True), \
                patch.dict(parity_resume.os.environ, {"APPDATA": str(home / "AppData" / "Roaming")}):
            paths = parity_resume._default_ra_config_paths(self.adapter, which=lambda n: "")
        self.assertIn(home / "AppData" / "Roaming" / "RetroArch" / "retroarch.cfg", paths)
        # Linux keeps its existing candidates and gains nothing else.
        with patch.object(parity_resume, "_is_macos", lambda: False), \
                patch.object(parity_resume, "_is_windows", lambda: False):
            paths = parity_resume._default_ra_config_paths(self.adapter, which=lambda n: "")
        self.assertEqual(paths[-1], home / ".config" / "retroarch" / "retroarch.cfg")
        self.assertFalse(any("RetroArch" in str(path) for path in paths))

class ResumePp265Tests(unittest.TestCase):
    """PP-265/266/267: invalid slots, orphaned generations, thumbnail naming."""

    def setUp(self):
        self.data_parent = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.data_parent, ignore_errors=True))

    def test_an_invalid_stored_slot_does_not_crash_the_status_read(self):
        """PP-265: `validate_resume_slot` raised out of `resume_status`."""
        game = _game(resume_slot="bad slot!")
        self.assertEqual(parity_resume._stored_slot(game), "")
        self.assertTrue(parity_resume._is_slot_changed({"slot": "slot_a"}, game))
        self.assertFalse(parity_resume._is_slot_changed({"slot": ""}, game))
        self.assertFalse(parity_resume._is_slot_changed({}, game))

    def test_arming_a_launch_reports_a_structured_slot_error(self):
        """PP-265: a bare ValueError must be a ResumeError(400)."""
        game = _game(resume_slot="bad slot!")
        with self.assertRaises(parity_resume.ResumeError) as caught:
            parity_resume.arm_resume_launch(
                game, ["--x"], adapter=None, data_parent=self.data_parent,
                settings={"quick_resume_enabled": True},
            )
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(caught.exception.code, "RESUME_SLOT_INVALID")

    def test_discarding_a_corrupt_state_removes_orphaned_generations(self):
        """PP-266: a truncated state.json orphaned every captured file."""
        game = _game()
        sdir = parity_resume.state_dir_for(game, self.data_parent)
        generation = sdir / parity_resume.GENERATIONS_DIRNAME / "capture-1.state"
        _write(generation, b"x" * 4096)
        moment = sdir / parity_resume.MOMENTS_DIRNAME / "moment.state"
        _write(moment, b"moment")
        (sdir / parity_resume.STATE_META).write_text("{ truncated", encoding="utf-8")

        self.assertTrue(parity_resume.discard_resume_state(game, self.data_parent))
        self.assertFalse(generation.exists(), "the generation must not be orphaned")
        self.assertFalse((sdir / parity_resume.STATE_META).exists())
        self.assertTrue(moment.exists(), "moments/ is never touched")

    def test_a_dotted_rom_name_keeps_its_full_thumbnail_name(self):
        """PP-267: `Super.Mario.World` was trimmed to `Super.Mario`."""
        self.assertEqual(
            parity_resume._state_stem("Super.Mario.World.state.auto"), "Super.Mario.World"
        )
        self.assertEqual(parity_resume._state_stem("Super.Mario.World.state"), "Super.Mario.World")
        names = parity_resume._thumbnail_candidate_names(
            Path("/sdir/Super.Mario.World.state.auto")
        )
        self.assertIn("Super.Mario.World.png", names)
        mame = parity_resume._thumbnail_candidate_names(Path("/sdir/pacman/auto.sta"))
        self.assertIn("pacman/auto.sta.png", mame)

    def test_a_subdirectory_thumbnail_is_found(self):
        game = _game()
        sdir = parity_resume.state_dir_for(game, self.data_parent)
        _write(sdir / "pacman" / "auto.sta.png", b"png")
        picked = sdir / "pacman" / "auto.sta"
        self.assertEqual(
            parity_resume._select_thumbnail(sdir, game, self.data_parent, picked),
            "pacman/auto.sta.png",
        )

    def test_thumbnail_fallbacks_stay_inside_the_library(self):
        """PP-267: any absolute path in the record used to be copied."""
        media = self.data_parent / "media" / "cover.png"
        _write(media, b"png")
        outside = self.data_parent.parent / "outside.png"
        _write(outside, b"png")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))

        self.assertEqual(
            parity_resume._approved_thumbnail_source(str(media), self.data_parent), media.resolve()
        )
        self.assertIsNone(
            parity_resume._approved_thumbnail_source(str(outside), self.data_parent)
        )
        self.assertIsNone(
            parity_resume._approved_thumbnail_source("/etc/hosts", self.data_parent)
        )
        self.assertIsNone(parity_resume._approved_thumbnail_source("", self.data_parent))


if __name__ == "__main__":
    unittest.main()
