#!/usr/bin/env python3
import contextlib
import json
import os
import re
import string
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


@contextlib.contextmanager
def linux_flatpak_registry():
    """Flatpak ids are an install path on Linux only (ADR 0086): pin Linux and rebuild the registry."""
    import pkg.parity.parity_emulator_defs as defs

    patcher = mock.patch.object(defs, "IS_LINUX", True)
    patcher.start()
    defs._reset_registry_cache()
    try:
        yield
    finally:
        patcher.stop()
        defs._reset_registry_cache()

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from emulators import (  # noqa: E402
    EMULATORS,
    emulator_status,
    install_all_emulators,
    install_emulator,
    launch_emulator,
    recommendations_for_platform,
    update_all_emulators,
    update_emulator,
)
from handlers.emulators import EmulatorsHandlers  # noqa: E402
from pkg.parity.parity_emulator_defs import (  # noqa: E402
    build_launch_command,
    find_adapter,
    load_definitions,
    load_registry,
    platform_for_extension,
    resolve_launch,
    scan_folder,
)
from openbox import build_launch  # noqa: E402
from pkg.state.launch import _start_launch_command  # noqa: E402
from webapp_state import INSTALLS, PROCESS_LOCK  # noqa: E402


class Result:
    returncode = 0
    stdout = ""
    stderr = ""


# YAML double-quoted scalars only accept the escapes the specification defines;
# anything else (``\c``, ``\m``) is a parse error for a strict loader. The
# vendored fallback parser accepts them, and requirements-dev.txt installs no
# PyYAML, so the defs have to be checked textually to stay loadable for the
# installs that do have it.
_YAML_SIMPLE_ESCAPES = set('0abtnvfre "\\/N_LP')
_YAML_HEX_ESCAPES = {"x": 2, "u": 4, "U": 8}
_YAML_DOUBLE_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"')
_YAML_SINGLE_QUOTED = re.compile(r"'([^']|'')*'")
_YAML_BLOCK_SCALAR = re.compile(r":[ \t]*[|>][0-9]*[+-]?[+-]?[ \t]*$")


def _drop_comment(line):
    """Return *line* without a trailing comment (quotes outside one counted)."""
    for match in re.finditer(r"(?<=\s)#", line):
        if line[: match.start()].count('"') % 2 == 0:
            return line[: match.start()]
    return line


def _invalid_yaml_escapes(body):
    """Yield the escapes in a double-quoted scalar that YAML does not define."""
    index = 0
    while index < len(body):
        if body[index] != "\\":
            index += 1
            continue
        escape = body[index + 1 : index + 2]
        if escape in _YAML_HEX_ESCAPES:
            width = _YAML_HEX_ESCAPES[escape]
            digits = body[index + 2 : index + 2 + width]
            if not (len(digits) == width and all(digit in string.hexdigits for digit in digits)):
                yield "\\" + escape + digits
        elif escape not in _YAML_SIMPLE_ESCAPES:
            yield "\\" + escape
        index += 2


def _invalid_double_quote_escapes(text):
    """Yield ``(line_number, escape)`` for strict-invalid def YAML escapes."""
    block_indent = None
    for number, raw in enumerate(text.splitlines(), 1):
        indent = len(raw) - len(raw.lstrip())
        if block_indent is not None:
            if not raw.strip() or indent > block_indent:
                continue
            block_indent = None
        if _YAML_BLOCK_SCALAR.search(raw):
            block_indent = indent
            continue
        line = _drop_comment(_YAML_SINGLE_QUOTED.sub('""', raw))
        for match in _YAML_DOUBLE_QUOTED.finditer(line):
            for escape in _invalid_yaml_escapes(match.group(1)):
                yield number, escape


class DummyEmulatorHandler(EmulatorsHandlers):
    def __init__(self, authorized=True):
        self._authorized = authorized
        self.status = None
        self.payload = None

    def authorized(self):
        return self._authorized

    def send_json(self, status, payload):
        self.status = status
        self.payload = payload

    def send_error(self, status, msg=""):
        self.status = status
        self.payload = {"error": msg}


class TestEmulatorCli(unittest.TestCase):
    def test_emulator_self_test(self):
        calls = []

        def run(args, **_):
            calls.append(args)
            return Result()

        dolphin_exe = EMULATORS["org.DolphinEmu.dolphin-emu"]["native"]
        with mock.patch("pkg.platform_compat.IS_MACOS", False):
            statuses = emulator_status(
                run=run,
                which=lambda name: f"/usr/bin/{name}" if name in {"flatpak", dolphin_exe} else None,
            )
        dolphin = next(item for item in statuses if item["name"] == "Dolphin")
        self.assertTrue(dolphin["mode"] == "native" and dolphin["profiles"]["Wii"].startswith(f"/usr/bin/{dolphin_exe}"))
        profiles = install_emulator(
            "org.ppsspp.PPSSPP",
            run=run,
            which=lambda name: "/usr/bin/flatpak" if name == "flatpak" else None,
        )
        self.assertTrue(profiles["PSP"].startswith("/usr/bin/flatpak run org.ppsspp.PPSSPP"))
        self.assertEqual(calls[-1][-1], "org.ppsspp.PPSSPP")

    def test_registry_emulators_generated(self):
        self.assertIn("org.libretro.RetroArch", EMULATORS)
        self.assertIn("NES", EMULATORS["org.libretro.RetroArch"]["profiles"])

    def test_recommendations_for_platform(self):
        recs = recommendations_for_platform("NES")
        self.assertTrue(any(item["app_id"] == "org.libretro.RetroArch" for item in recs))

    def test_launch_emulator_native(self):
        native = EMULATORS["org.ppsspp.PPSSPP"]["native"]
        with mock.patch("emulators.subprocess.Popen") as popen, \
             mock.patch("pkg.platform_compat.IS_MACOS", False):
            result = launch_emulator(
                "org.ppsspp.PPSSPP",
                which=lambda name: f"/usr/bin/{name}" if name == native else None,
            )
        self.assertEqual(result["mode"], "native")
        popen.assert_called_once()

    def test_launch_emulator_unknown(self):
        with self.assertRaises(ValueError):
            launch_emulator("unknown.app")

    def test_launch_emulator_flatpak(self):
        with mock.patch("emulators.subprocess.Popen") as popen, \
             mock.patch("emulators.subprocess.run", return_value=Result()):
            result = launch_emulator(
                "org.ppsspp.PPSSPP",
                which=lambda name: "/usr/bin/flatpak" if name == "flatpak" else None,
            )
        self.assertEqual(result["mode"], "flatpak")
        popen.assert_called_once()

    def test_launch_emulator_native_env_has_no_secrets(self):
        """RH-07: the emulator must not inherit OPENBOX_TOKEN or provider secrets."""
        native = EMULATORS["org.ppsspp.PPSSPP"]["native"]
        secret_env = {
            "PATH": "/usr/bin",
            "HOME": "/home/gamer",
            "DISPLAY": ":0",
            "OPENBOX_TOKEN": "server-token",
            "STEAMGRIDDB_API_KEY": "sgdb-key",
            "RETROACHIEVEMENTS_API_KEY": "ra-key",
            "IGDB_CLIENT_SECRET": "igdb-secret",
            "DISCORD_WEBHOOK_URL": "https://discord.example/hook",
        }
        with mock.patch.dict(os.environ, secret_env, clear=True), \
             mock.patch("emulators.subprocess.Popen") as popen, \
             mock.patch("pkg.platform_compat.IS_MACOS", False):
            launch_emulator(
                "org.ppsspp.PPSSPP",
                which=lambda name: f"/usr/bin/{name}" if name == native else None,
            )
        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["HOME"], "/home/gamer")
        self.assertEqual(env["DISPLAY"], ":0")
        for key in (
            "OPENBOX_TOKEN", "STEAMGRIDDB_API_KEY", "RETROACHIEVEMENTS_API_KEY",
            "IGDB_CLIENT_SECRET", "DISCORD_WEBHOOK_URL",
        ):
            self.assertNotIn(key, env)
        self.assertIsNot(os.environ, env, "the launcher environment must be copied, not aliased")

    def test_launch_emulator_flatpak_env_has_no_secrets(self):
        """RH-07: the Flatpak launch path scrubs the environment too."""
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin", "OPENBOX_TOKEN": "server-token"}, clear=True), \
             mock.patch("emulators.subprocess.Popen") as popen, \
             mock.patch("emulators.subprocess.run", return_value=Result()):
            launch_emulator(
                "org.ppsspp.PPSSPP",
                which=lambda name: "/usr/bin/flatpak" if name == "flatpak" else None,
            )
        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertNotIn("OPENBOX_TOKEN", env)

    def test_install_emulator_success(self):
        calls = []

        def run(args, **_kwargs):
            calls.append(args)
            result = Result()
            if args[:3] == ["/usr/bin/flatpak", "remotes", "--user"]:
                result.stdout = "flathub"
            return result

        profiles = install_emulator(
            "org.ppsspp.PPSSPP",
            run=run,
            which=lambda name: "/usr/bin/flatpak" if name == "flatpak" else None,
        )
        self.assertIn("PSP", profiles)

    def test_install_all_collects_errors(self):
        statuses = [
            {"app_id": app_id, "name": EMULATORS[app_id]["name"], "installed": app_id == "org.ppsspp.PPSSPP"}
            for app_id in EMULATORS
        ]
        with mock.patch("emulators.emulator_status", return_value=statuses), \
             mock.patch("emulators.install_emulator", side_effect=ValueError("fail")):
            result = install_all_emulators(which=lambda name: "/usr/bin/flatpak" if name == "flatpak" else None)
        self.assertTrue(result["errors"])

    def test_update_all_collects_errors(self):
        statuses = [
            {
                "app_id": app_id,
                "name": EMULATORS[app_id]["name"],
                "installed": app_id == "org.ppsspp.PPSSPP",
                "mode": "flatpak" if app_id == "org.ppsspp.PPSSPP" else "",
            }
            for app_id in EMULATORS
        ]
        with mock.patch("emulators.emulator_status", return_value=statuses), \
             mock.patch("emulators.update_emulator", side_effect=ValueError("fail")):
            result = update_all_emulators(which=lambda name: "/usr/bin/flatpak" if name == "flatpak" else None)
        self.assertTrue(result["errors"])

    def test_the_batch_operations_probe_the_emulator_list_once(self):
        """PC-117: emulator_status() probes every emulator, so it belongs outside the loop."""
        statuses = [
            {
                "app_id": app_id,
                "name": EMULATORS[app_id]["name"],
                "installed": False,
                "mode": "",
            }
            for app_id in EMULATORS
        ]
        probes = []

        def counting_status(**_kwargs):
            probes.append(1)
            return statuses

        which = lambda name: "/usr/bin/flatpak" if name == "flatpak" else None  # noqa: E731
        with mock.patch("emulators.emulator_status", side_effect=counting_status), \
             mock.patch("emulators.install_emulator", return_value={}) as install:
            install_all_emulators(which=which)
        self.assertEqual(len(probes), 1, "install_all_emulators must probe the emulator list once")
        self.assertEqual(install.call_count, len(EMULATORS))

        probes.clear()
        flatpak_rows = [dict(status, installed=True, mode="flatpak") for status in statuses]
        with mock.patch("emulators.emulator_status", side_effect=lambda **_kwargs: (probes.append(1), flatpak_rows)[1]), \
             mock.patch("emulators.update_emulator", return_value={}) as update:
            update_all_emulators(which=which)
        self.assertEqual(len(probes), 1, "update_all_emulators must probe the emulator list once")
        self.assertEqual(update.call_count, len(EMULATORS))

    def test_update_emulator(self):
        calls = []

        def run(args, **_kwargs):
            calls.append(args)
            return Result()

        updated = update_emulator(
            "org.ppsspp.PPSSPP",
            run=run,
            which=lambda name: "/usr/bin/flatpak" if name == "flatpak" else None,
        )
        self.assertEqual(updated["updated"], "PPSSPP")
        self.assertIn("update", calls[0])

    def test_update_emulator_unknown(self):
        with self.assertRaises(ValueError):
            update_emulator("missing.app")

    def test_install_emulator_install_failure(self):
        failed = Result()
        failed.returncode = 1
        failed.stderr = "install failed"
        with self.assertRaises(RuntimeError):
            install_emulator(
                "org.ppsspp.PPSSPP",
                run=lambda *_args, **_kwargs: failed,
                which=lambda name: "/usr/bin/flatpak" if name == "flatpak" else None,
            )

    def test_install_all_records_success(self):
        statuses = [
            {"app_id": app_id, "name": EMULATORS[app_id]["name"], "installed": app_id != "org.ppsspp.PPSSPP"}
            for app_id in EMULATORS
        ]
        with mock.patch("emulators.emulator_status", return_value=statuses), \
             mock.patch("emulators.install_emulator", return_value={"PSP": "cmd"}):
            result = install_all_emulators(which=lambda name: "/usr/bin/flatpak" if name == "flatpak" else None)
        self.assertIn("PPSSPP", result["installed"])

    def test_install_all_and_update_all(self):
        def run(args, **_kwargs):
            return Result()

        def which(name):
            return "/usr/bin/flatpak" if name == "flatpak" else None
        with mock.patch("emulators.install_emulator", return_value={"PSP": "cmd"}):
            installed = install_all_emulators(run=run, which=which)
        self.assertIn("installed", installed)
        with mock.patch("emulators.update_emulator", return_value={"updated": "PPSSPP"}):
            updated = update_all_emulators(run=run, which=which)
        self.assertIn("updated", updated)

    def test_install_emulator_errors(self):
        with self.assertRaises(ValueError):
            install_emulator("missing.app")
        with self.assertRaises(FileNotFoundError):
            install_emulator("org.ppsspp.PPSSPP", which=lambda _name: None)
        bad_remote = Result()
        bad_remote.returncode = 1
        bad_remote.stderr = "remote failed"
        with self.assertRaises(RuntimeError):
            install_emulator(
                "org.ppsspp.PPSSPP",
                run=lambda *_args, **_kwargs: bad_remote,
                which=lambda name: "/usr/bin/flatpak" if name == "flatpak" else None,
            )


class TestRegistryHelpers(unittest.TestCase):
    def test_find_adapter_by_id(self):
        adapter = find_adapter("retroarch-nes")
        self.assertEqual(adapter["platform"], "NES")

    def test_find_adapter_by_emulator_id(self):
        adapter = find_adapter("", "org.ppsspp.PPSSPP")
        self.assertEqual(adapter["emulator_id"], "org.ppsspp.PPSSPP")

    def test_scan_folder_filters_emulator_id(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "demo.iso").write_bytes(b"iso")
            games = scan_folder(root, emulator_id="org.duckstation.DuckStation")
            self.assertEqual(len(games), 1)
            self.assertEqual(games[0]["platform"], "PlayStation")

    def test_resolve_launch_precedence_metadata(self):
        with tempfile.NamedTemporaryFile(suffix=".nes", delete=False) as rom:
            rom.write(b"nes")
            path = rom.name
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        resolved = resolve_launch(
            {"name": "Game", "path": path, "platform": "NES", "launch": "custom {path}"},
            {"NES": "profile {path}"},
        )
        self.assertEqual(resolved["precedence"], "game_launch")

    def test_build_launch_command_missing_emulator(self):
        with self.assertRaises(FileNotFoundError):
            build_launch_command({"id": "x", "name": "X", "startup": "{path}"}, "/tmp/a.nes", prefix=[])

    def test_resolve_launch_profile_and_registry(self):
        with tempfile.NamedTemporaryFile(suffix=".nes", delete=False) as rom:
            rom.write(b"nes")
            path = rom.name
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        profile = resolve_launch({"name": "Game", "path": path, "platform": "NES"}, {"NES": "profile {path}"})
        self.assertEqual(profile["precedence"], "platform_profile")
        with mock.patch("pkg.parity.parity_emulator_defs.shutil.which", return_value="/usr/bin/retroarch"):
            detected = resolve_launch({"name": "Game", "path": path, "platform": "NES"}, {})
        self.assertEqual(detected["precedence"], "registry_adapter")

    def test_resolve_launch_shell_script(self):
        sh = tempfile.NamedTemporaryFile(suffix=".sh", delete=False)
        sh.write(b"#!/bin/sh\n")
        sh.close()
        os.chmod(sh.name, 0o755)
        self.addCleanup(lambda: os.path.exists(sh.name) and os.unlink(sh.name))
        if os.name == "nt":
            with mock.patch("pkg.parity.parity_emulator_defs.shutil.which", return_value=None):
                with self.assertRaises(FileNotFoundError):
                    resolve_launch({"name": "Game", "path": sh.name, "platform": "Unknown"}, {})
            return
        resolved = resolve_launch({"name": "Game", "path": sh.name, "platform": "Unknown"}, {})
        self.assertEqual(resolved["args"][0], "bash")

    def test_fallback_parser_without_pyyaml(self):
        import pkg.parity.parity_emulator_defs as module
        with mock.patch.object(module, "yaml", None):
            data = module._parse_yaml(
                "adapter_id: demo\nlabel: Demo\nextensions:\n  - nes\nplatform: NES\n"
            )
        self.assertEqual(data["adapter_id"], "demo")
        self.assertEqual(data["extensions"], ["nes"])

    def test_definitions_use_valid_yaml_quote_escapes(self):
        """A backslash escape a strict YAML loader rejects must not ship.

        ``- "{EmulatorDir}\\cores\\mame_libretro.dll"`` is a parse error for
        PyYAML: only the vendored fallback parser tolerates it, and CI installs
        no PyYAML, so the registry import broke for everyone who had it. Eight
        defs carried that spelling; this keeps the strict parser's rules in the
        gate without adding it as a dependency.
        """
        defs = sorted((Path(__file__).resolve().parent.parent / "emulator_defs").glob("*.yaml"))
        self.assertTrue(defs, "no emulator defs found to check")
        offenders = [
            f"{path.name}:{number}: {escape!r}"
            for path in defs
            for number, escape in _invalid_double_quote_escapes(path.read_text(encoding="utf-8"))
        ]
        self.assertEqual(offenders, [])

    def test_yaml_escape_check_flags_the_shipped_spelling(self):
        """The lint has to fail on the spelling the eight defs shipped with.

        ``- "{EmulatorDir}\\cores\\mame_libretro.dll"`` and ``"\\xZZ"`` are what
        PyYAML rejects; single quotes, comments and block scalars keep a
        backslash literal and must stay unflagged.
        """
        broken = 'startup_args_windows:\n  - "{EmulatorDir}\\cores\\mame_libretro.dll"\n'
        self.assertEqual(list(_invalid_double_quote_escapes(broken)), [(2, "\\c"), (2, "\\m")])
        self.assertEqual(list(_invalid_double_quote_escapes('note: "\\xZZ"\n')), [(1, "\\xZZ")])
        self.assertEqual(list(_invalid_double_quote_escapes("note: '{EmulatorDir}\\cores\\x.dll'\n")), [])
        self.assertEqual(list(_invalid_double_quote_escapes('exe: retroarch.exe  # "C:\\Users\\me"\n')), [])
        self.assertEqual(list(_invalid_double_quote_escapes('note: |\n  "C:\\Users\\me"\n')), [])
        self.assertEqual(list(_invalid_double_quote_escapes('note: "line\\nbreak\\x41"\n')), [])

    def test_registry_self_test_main(self):
        import pkg.parity.parity_emulator_defs as module
        module.main()

    def test_resolve_launch_errors(self):
        with self.assertRaises(ValueError):
            resolve_launch({"name": "Game", "path": ""}, {})
        with tempfile.NamedTemporaryFile(suffix=".nes", delete=False) as rom:
            path = rom.name
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        os.unlink(path)
        with self.assertRaises(FileNotFoundError):
            resolve_launch({"name": "Game", "path": path}, {})

    def test_save_scan_config_validation(self):
        from pkg.parity.parity_emulator_defs import list_scan_configs, save_scan_config

        with self.assertRaises(ValueError):
            save_scan_config({}, "", "emu")
        state = {"settings": {"emulator_scan_configs": "bad"}}
        self.assertEqual(list_scan_configs(state), [])

    def test_load_skips_invalid_adapter_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "bad.yaml").write_text("platform: only\n", encoding="utf-8")
            (root / "good.yaml").write_text(
                "schema_version: 1\nadapter_id: ok\nemulator_id: emu\nlabel: OK\nplatform: NES\nextensions:\n  - nes\nstartup_args:\n  - \"{path}\"\n",
                encoding="utf-8",
            )
            registry = load_registry(root)
            self.assertEqual(len(registry["adapters"]), 1)

    def test_fallback_parser_scalar_and_comments(self):
        import pkg.parity.parity_emulator_defs as module
        with mock.patch.object(module, "yaml", None):
            data = module._parse_yaml("# comment\nname: Demo\nvalue: plain\nlist:\n  - one\n  - two\n")
        self.assertEqual(data["name"], "Demo")
        self.assertEqual(data["list"], ["one", "two"])

    def test_find_adapter_ambiguous_emulator_id(self):
        self.assertIsNone(find_adapter("", "org.libretro.RetroArch"))

    def test_platform_for_extension_with_definitions(self):
        definitions = load_definitions()
        platform, definition = platform_for_extension("nes", definitions=definitions)
        self.assertEqual(platform, "NES")
        self.assertIsNotNone(definition)

    def test_resolve_launch_profile_without_path_token(self):
        with tempfile.NamedTemporaryFile(suffix=".nes", delete=False) as rom:
            rom.write(b"nes")
            path = rom.name
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        resolved = resolve_launch({"name": "Game", "path": path, "platform": "NES"}, {"NES": "profile-cmd"})
        self.assertEqual(resolved["precedence"], "platform_profile")
        self.assertEqual(resolved["args"][-1], path)

    def test_resolve_launch_missing_adapter_falls_back(self):
        with tempfile.NamedTemporaryFile(suffix=".nes", delete=False) as rom:
            rom.write(b"nes")
            path = rom.name
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        with mock.patch("pkg.parity.parity_emulator_defs.shutil.which", return_value=None), \
             mock.patch("pkg.platform_compat.IS_MACOS", False):
            resolved = resolve_launch(
                {"name": "Game", "path": path, "platform": "NES", "emulator_adapter_id": "retroarch-nes"},
                {},
            )
        self.assertEqual(resolved["precedence"], "direct_exe")

    def test_build_launch_command_legacy_startup(self):
        command = build_launch_command(
            {"id": "legacy", "name": "Legacy", "startup": "-batch {path}"},
            "/tmp/game.bin",
            prefix=["duckstation-qt"],
        )
        self.assertEqual(command, ["duckstation-qt", "-batch", "/tmp/game.bin"])

    def test_save_scan_config_success(self):
        from pkg.parity.parity_emulator_defs import save_scan_config

        state = {"settings": {}}
        entry = save_scan_config(state, "/roms", "org.DolphinEmu.dolphin-emu", auto_update=True)
        self.assertEqual(entry["folder"], "/roms")
        self.assertTrue(state["settings"]["emulator_scan_configs"])


class TestEmulatorsHandlers(unittest.TestCase):
    def setUp(self):
        with PROCESS_LOCK:
            INSTALLS.clear()

    def tearDown(self):
        with PROCESS_LOCK:
            INSTALLS.clear()

    def test_get_emulators(self):
        h = DummyEmulatorHandler()
        fake_emulators = [{"app_id": "app1", "name": "Emu1"}]
        with mock.patch("handlers.emulators.emulator_status", return_value=fake_emulators):
            h._api_get_api_emulators(mock.Mock())
        self.assertEqual(h.status, 200)
        self.assertEqual(len(h.payload["emulators"]), 1)
        self.assertEqual(h.payload["emulators"][0]["app_id"], "app1")
        self.assertEqual(h.payload["emulators"][0]["job"], {})
        self.assertEqual(h.payload["install_all"], {})
        self.assertEqual(h.payload["update_all"], {})

    def test_get_emulators_with_active_job(self):
        h = DummyEmulatorHandler()
        fake_emulators = [{"app_id": "app1", "name": "Emu1"}]
        with PROCESS_LOCK:
            INSTALLS["app1"] = {"state": "installing"}
        with mock.patch("handlers.emulators.emulator_status", return_value=fake_emulators):
            h._api_get_api_emulators(mock.Mock())
        self.assertEqual(h.status, 200)
        self.assertEqual(h.payload["emulators"][0]["job"], {"state": "installing"})

    def test_get_emulators_recommend(self):
        h = DummyEmulatorHandler()
        parsed = mock.Mock(query="platform=Wii")
        with mock.patch("handlers.emulators.recommendations_for_platform", return_value=[{"name": "Dolphin"}]):
            h._api_get_api_emulators_recommend(parsed)
        self.assertEqual(h.status, 200)
        self.assertEqual(h.payload, {"recommendations": [{"name": "Dolphin"}]})

    def test_get_emulators_dependencies(self):
        h = DummyEmulatorHandler()
        parsed = mock.Mock(query="name=pcsx2")
        with mock.patch("handlers.emulators.detect_dependencies", return_value={"dependencies": ["libaio"]}):
            h._api_get_api_emulators_dependencies(parsed)
        self.assertEqual(h.status, 200)
        self.assertEqual(h.payload, {"dependencies": ["libaio"]})

    def test_get_emulators_definitions(self):
        h = DummyEmulatorHandler()
        with mock.patch("handlers.emulators.load_definitions", return_value=[{"id": "def1"}]):
            h._api_get_api_emulators_definitions(mock.Mock())
        self.assertEqual(h.status, 200)
        self.assertEqual(h.payload, {"definitions": [{"id": "def1"}]})

    def test_get_emulators_scan_configs(self):
        h = DummyEmulatorHandler()
        with mock.patch("handlers.emulators.load_state_view", return_value={}), \
             mock.patch("handlers.emulators.list_scan_configs", return_value=[{"folder": "/roms"}]):
            h._api_get_api_emulators_scan_configs(mock.Mock())
        self.assertEqual(h.status, 200)
        self.assertEqual(h.payload, {"configs": [{"folder": "/roms"}]})

    def test_post_install_validation(self):
        h = DummyEmulatorHandler()
        with self.assertRaises(ValueError):
            h._api_post_api_emulators_install({})
        with self.assertRaises(ValueError):
            h._api_post_api_emulators_install({"app_id": "   "})

    def test_post_install_already_running(self):
        h = DummyEmulatorHandler()
        with PROCESS_LOCK:
            INSTALLS["app1"] = {"state": "installing"}
        h._api_post_api_emulators_install({"app_id": "app1"})
        self.assertEqual(h.status, 200)
        self.assertEqual(h.payload, {"state": "installing"})

    def test_post_install_success_worker(self):
        h = DummyEmulatorHandler()
        with mock.patch("handlers.emulators.JOB_MANAGER.submit", side_effect=lambda name, fn, **kw: fn()), \
             mock.patch("handlers.emulators.install_emulator", return_value={"Wii": "dolphin"}), \
             mock.patch("handlers.emulators.transact_state", side_effect=lambda fn: fn({"profiles": {}})):
            h._api_post_api_emulators_install({"app_id": "app_new"})
        self.assertEqual(h.status, 202)
        self.assertEqual(h.payload, {"state": "installing"})
        with PROCESS_LOCK:
            self.assertEqual(INSTALLS["app_new"]["state"], "done")
            self.assertEqual(INSTALLS["app_new"]["profiles"], {"Wii": "dolphin"})

    def test_post_install_error_worker(self):
        h = DummyEmulatorHandler()
        with mock.patch("handlers.emulators.JOB_MANAGER.submit", side_effect=lambda name, fn, **kw: fn()), \
             mock.patch("handlers.emulators.install_emulator", side_effect=RuntimeError("Install failed")):
            h._api_post_api_emulators_install({"app_id": "app_err"})
        self.assertEqual(h.status, 202)
        with PROCESS_LOCK:
            self.assertEqual(INSTALLS["app_err"]["state"], "error")
            self.assertIn("Install failed", INSTALLS["app_err"]["error"])

    def test_post_install_all_already_running(self):
        h = DummyEmulatorHandler()
        with PROCESS_LOCK:
            INSTALLS["__all__"] = {"state": "installing"}
        h._api_post_api_emulators_install_all({})
        self.assertEqual(h.status, 200)
        self.assertEqual(h.payload, {"state": "installing"})

    def test_post_install_all_success_worker(self):
        h = DummyEmulatorHandler()
        with mock.patch("handlers.emulators.JOB_MANAGER.submit", side_effect=lambda name, fn, **kw: fn()), \
             mock.patch("handlers.emulators.install_all_emulators", return_value={"installed": ["emu1"]}):
            h._api_post_api_emulators_install_all({})
        self.assertEqual(h.status, 202)
        with PROCESS_LOCK:
            self.assertEqual(INSTALLS["__all__"]["state"], "done")
            self.assertEqual(INSTALLS["__all__"]["installed"], ["emu1"])

    def test_post_install_all_error_worker(self):
        h = DummyEmulatorHandler()
        with mock.patch("handlers.emulators.JOB_MANAGER.submit", side_effect=lambda name, fn, **kw: fn()), \
             mock.patch("handlers.emulators.install_all_emulators", side_effect=OSError("network error")):
            h._api_post_api_emulators_install_all({})
        self.assertEqual(h.status, 202)
        with PROCESS_LOCK:
            self.assertEqual(INSTALLS["__all__"]["state"], "error")
            self.assertIn("network error", INSTALLS["__all__"]["error"])

    def test_post_update_validation(self):
        h = DummyEmulatorHandler()
        with self.assertRaises(ValueError):
            h._api_post_api_emulators_update({})

    def test_post_update_already_running(self):
        h = DummyEmulatorHandler()
        with PROCESS_LOCK:
            INSTALLS["update:app1"] = {"state": "updating"}
        h._api_post_api_emulators_update({"app_id": "app1"})
        self.assertEqual(h.status, 200)
        self.assertEqual(h.payload, {"state": "updating"})

    def test_post_update_success_worker(self):
        h = DummyEmulatorHandler()
        with mock.patch("handlers.emulators.JOB_MANAGER.submit", side_effect=lambda name, fn, **kw: fn()), \
             mock.patch("handlers.emulators.update_emulator", return_value={"updated": True}):
            h._api_post_api_emulators_update({"app_id": "app1"})
        self.assertEqual(h.status, 202)
        with PROCESS_LOCK:
            self.assertEqual(INSTALLS["update:app1"]["state"], "done")
            self.assertTrue(INSTALLS["update:app1"]["updated"])

    def test_post_update_error_worker(self):
        h = DummyEmulatorHandler()
        with mock.patch("handlers.emulators.JOB_MANAGER.submit", side_effect=lambda name, fn, **kw: fn()), \
             mock.patch("handlers.emulators.update_emulator", side_effect=ValueError("update failed")):
            h._api_post_api_emulators_update({"app_id": "app1"})
        self.assertEqual(h.status, 202)
        with PROCESS_LOCK:
            self.assertEqual(INSTALLS["update:app1"]["state"], "error")

    def test_post_update_all_already_running(self):
        h = DummyEmulatorHandler()
        with PROCESS_LOCK:
            INSTALLS["__update_all__"] = {"state": "updating"}
        h._api_post_api_emulators_update_all({})
        self.assertEqual(h.status, 200)
        self.assertEqual(h.payload, {"state": "updating"})

    def test_post_update_all_success_worker(self):
        h = DummyEmulatorHandler()
        with mock.patch("handlers.emulators.JOB_MANAGER.submit", side_effect=lambda name, fn, **kw: fn()), \
             mock.patch("handlers.emulators.update_all_emulators", return_value={"updated": ["app1"]}):
            h._api_post_api_emulators_update_all({})
        self.assertEqual(h.status, 202)
        with PROCESS_LOCK:
            self.assertEqual(INSTALLS["__update_all__"]["state"], "done")
            self.assertEqual(INSTALLS["__update_all__"]["updated"], ["app1"])

    def test_post_update_all_error_worker(self):
        h = DummyEmulatorHandler()
        with mock.patch("handlers.emulators.JOB_MANAGER.submit", side_effect=lambda name, fn, **kw: fn()), \
             mock.patch("handlers.emulators.update_all_emulators", side_effect=ValueError("fail")):
            h._api_post_api_emulators_update_all({})
        self.assertEqual(h.status, 202)
        with PROCESS_LOCK:
            self.assertEqual(INSTALLS["__update_all__"]["state"], "error")

    def test_submit_failure_releases_the_install_claim(self):
        h = DummyEmulatorHandler()
        with mock.patch("handlers.emulators.JOB_MANAGER.submit", side_effect=RuntimeError("queue is full")):
            with self.assertRaises(RuntimeError):
                h._api_post_api_emulators_install({"app_id": "app_fail"})
        with PROCESS_LOCK:
            # The claim must not survive a submit that never queued a worker:
            # otherwise every retry answered 200 "installing" forever.
            self.assertNotIn("app_fail", INSTALLS)
        h.status = None
        with mock.patch("handlers.emulators.JOB_MANAGER.submit", side_effect=lambda name, fn, **kw: fn()), \
             mock.patch("handlers.emulators.install_emulator", return_value={"Wii": "dolphin"}), \
             mock.patch("handlers.emulators.transact_state", side_effect=lambda fn: fn({"profiles": {}})):
            h._api_post_api_emulators_install({"app_id": "app_fail"})
        self.assertEqual(h.status, 202)
        with PROCESS_LOCK:
            self.assertEqual(INSTALLS["app_fail"]["state"], "done")

    def test_reused_job_releases_the_install_claim(self):
        h = DummyEmulatorHandler()
        with PROCESS_LOCK:
            INSTALLS["app_reuse"] = {"state": "done", "profiles": {}}

        def reuse(name, worker, *, on_unscheduled=None, **_kw):
            on_unscheduled()
            return {"job_id": "existing", "name": name, "state": "running"}

        with mock.patch("handlers.emulators.JOB_MANAGER.submit", side_effect=reuse):
            h._api_post_api_emulators_install({"app_id": "app_reuse"})
        self.assertEqual(h.status, 202)
        with PROCESS_LOCK:
            # submit() reused a running job, so our worker never runs and the
            # reservation must fall back to the previous terminal state.
            self.assertEqual(INSTALLS["app_reuse"]["state"], "done")

    def test_update_worker_settles_unexpected_errors(self):
        h = DummyEmulatorHandler()
        with mock.patch("handlers.emulators.JOB_MANAGER.submit", side_effect=lambda name, fn, **kw: fn()), \
             mock.patch("handlers.emulators.update_emulator", side_effect=RuntimeError("flatpak exploded")):
            h._api_post_api_emulators_update({"app_id": "app_boom"})
        self.assertEqual(h.status, 202)
        with PROCESS_LOCK:
            self.assertEqual(INSTALLS["update:app_boom"]["state"], "error")
            self.assertIn("flatpak exploded", INSTALLS["update:app_boom"]["error"])

    def test_get_emulators_returns_a_snapshot(self):
        h = DummyEmulatorHandler()
        with PROCESS_LOCK:
            INSTALLS["__all__"] = {"state": "installing"}
            INSTALLS["__update_all__"] = {"state": "updating"}
        with mock.patch("handlers.emulators.emulator_status", return_value=[]):
            h._api_get_api_emulators(mock.Mock())
        with PROCESS_LOCK:
            INSTALLS["__all__"]["state"] = "done"
        self.assertEqual(h.payload["install_all"], {"state": "installing"})
        self.assertEqual(h.payload["update_all"], {"state": "updating"})

    def test_post_open_emulator(self):
        h = DummyEmulatorHandler()
        with self.assertRaises(ValueError):
            h._api_post_api_emulators_open({})
        with mock.patch("handlers.emulators.launch_emulator", return_value={"launched": True}):
            h._api_post_api_emulators_open({"app_id": "dolphin"})
        self.assertEqual(h.status, 200)
        self.assertEqual(h.payload, {"launched": True})

    def test_open_emulator_bad_request(self):
        h = DummyEmulatorHandler()
        from api_errors import BadRequest
        with mock.patch("handlers.emulators.launch_emulator", side_effect=ValueError("bad")):
            with self.assertRaises(BadRequest):
                h._api_post_api_emulators_open({"app_id": "missing"})

    def test_post_scan_emulator_folder(self):
        h = DummyEmulatorHandler()
        with mock.patch("handlers.emulators.scan_emulator_folder", return_value=[{"path": "/tmp/game.iso"}]), \
             mock.patch("handlers.emulators.merge_imported_games", return_value=(1, 1)), \
             mock.patch("handlers.emulators.clear_file_probe_cache"):
            h._api_post_api_emulators_scan({"folder": "/tmp/roms"})
        self.assertEqual(h.status, 200)
        self.assertEqual(h.payload, {"added": 1, "found": 1})

    def test_post_save_scan_config(self):
        h = DummyEmulatorHandler()
        fake_entry = {"folder": "/tmp/roms", "emulator_id": "dolphin", "auto_update": True}
        with mock.patch("handlers.emulators.transact_state", return_value=(None, fake_entry)):
            h._api_post_api_emulators_scan_configs({"folder": "/tmp/roms", "emulator_id": "dolphin", "auto_update": True})
        self.assertEqual(h.status, 200)
        self.assertEqual(h.payload, {"config": fake_entry})

    @linux_flatpak_registry()
    def test_get_emulators_registry(self):
        h = DummyEmulatorHandler()
        h._api_get_api_v2_emulators_registry(mock.Mock())
        self.assertEqual(h.status, 200)
        self.assertIn("schema_version", h.payload)
        self.assertIn("adapters", h.payload)
        self.assertTrue(h.payload["adapters"])
        required = (
            "adapter_id", "emulator_id", "label", "platform", "extensions",
            "native_exe", "flatpak_app_id", "startup_args", "recommended", "priority",
        )
        for key in required:
            self.assertIn(key, h.payload["adapters"][0])
        flatpak = next(item for item in h.payload["adapters"] if item.get("flatpak_app_id"))
        self.assertIsNotNone(flatpak["flatpak_app_id"])

    def test_post_scan_emulator_folder_passes_emulator_id(self):
        h = DummyEmulatorHandler()
        with mock.patch("handlers.emulators.scan_emulator_folder", return_value=[]) as scan, \
             mock.patch("handlers.emulators.merge_imported_games", return_value=(0, 0)), \
             mock.patch("handlers.emulators.clear_file_probe_cache"):
            h._api_post_api_emulators_scan({"folder": "/tmp/roms", "emulator_id": "org.DolphinEmu.dolphin-emu"})
        scan.assert_called_once_with("/tmp/roms", emulator_id="org.DolphinEmu.dolphin-emu")

    def test_post_scan_requires_folder(self):
        h = DummyEmulatorHandler()
        from api_errors import BadRequest
        with self.assertRaises(BadRequest):
            h._api_post_api_emulators_scan({})

    def test_save_scan_config_requires_fields(self):
        h = DummyEmulatorHandler()
        from api_errors import BadRequest
        with self.assertRaises(BadRequest):
            h._api_post_api_emulators_scan_configs({"folder": "/tmp"})
        with self.assertRaises(BadRequest):
            h.save_emulator_scan_config({"folder": "", "emulator_id": "x"})


class TestBuildLaunchPrecedence(unittest.TestCase):
    def setUp(self):
        self.rom = tempfile.NamedTemporaryFile(suffix=".nes", delete=False)
        self.rom.write(b"nes")
        self.rom.close()
        self.addCleanup(lambda: os.path.exists(self.rom.name) and os.unlink(self.rom.name))

    def test_game_launch_wins_over_adapter(self):
        game = {
            "name": "Game",
            "path": self.rom.name,
            "platform": "NES",
            "launch": "custom-launch {path}",
            "emulator_adapter_id": "retroarch-nes",
        }
        profiles = {"NES": "profile-launch {path}"}
        args, _cwd = build_launch(game, profiles)
        self.assertEqual(args[0], "custom-launch")

    def test_adapter_wins_over_profile(self):
        game = {
            "name": "Game",
            "path": self.rom.name,
            "platform": "NES",
            "launch": "",
            "emulator_adapter_id": "retroarch-nes",
        }
        profiles = {"NES": "profile-launch {path}"}
        with mock.patch("shutil.which", return_value="/usr/bin/retroarch"), \
             mock.patch("pkg.platform_compat.IS_MACOS", False):
            args, _cwd = build_launch(game, profiles)
        self.assertEqual(args[0], "/usr/bin/retroarch")
        self.assertIn("-L", args)

    def test_profile_used_when_no_launch_or_adapter(self):
        game = {"name": "Game", "path": self.rom.name, "platform": "NES", "launch": ""}
        profiles = {"NES": "profile-launch {path}"}
        args, _cwd = build_launch(game, profiles)
        self.assertEqual(args[0], "profile-launch")

    def test_registry_adapter_when_no_profile(self):
        game = {"name": "Game", "path": self.rom.name, "platform": "NES", "launch": ""}
        with mock.patch("shutil.which", return_value="/usr/bin/retroarch"), \
             mock.patch("pkg.platform_compat.IS_MACOS", False):
            args, _cwd = build_launch(game, {})
        self.assertEqual(args[0], "/usr/bin/retroarch")

    def test_direct_exe_fallback(self):
        exe = tempfile.NamedTemporaryFile(suffix=".bin", delete=False)
        exe.write(b"#!/bin/sh\nexit 0\n")
        exe.close()
        os.chmod(exe.name, 0o755)
        self.addCleanup(lambda: os.path.exists(exe.name) and os.unlink(exe.name))
        game = {"name": "Game", "path": exe.name, "platform": "Unknown", "launch": ""}
        args, _cwd = build_launch(game, {})
        self.assertEqual(args, [exe.name])

    def test_build_launch_extract_archive(self):
        archive = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        archive.write(b"data")
        archive.close()
        extracted = tempfile.NamedTemporaryFile(suffix=".bin", delete=False)
        extracted.write(b"rom")
        extracted.close()
        self.addCleanup(lambda: os.path.exists(archive.name) and os.unlink(archive.name))
        self.addCleanup(lambda: os.path.exists(extracted.name) and os.unlink(extracted.name))
        with mock.patch("openbox.extract_game", return_value=extracted.name) as extract:
            args, _cwd = build_launch(
                {"name": "Game", "path": archive.name, "platform": "NES", "extract_archive": True, "launch": "run {path}"},
                {},
            )
        extract.assert_called_once()
        self.assertEqual(args[0], "run")
        self.assertEqual(args[1], extracted.name)

    def test_build_launch_rejects_empty_path(self):
        with self.assertRaises(ValueError):
            build_launch({"name": "Game", "path": ""}, {})

    def test_build_launch_rejects_missing_path(self):
        with self.assertRaises(FileNotFoundError):
            build_launch({"name": "Game", "path": "/no/such/file.nes"}, {})


class TestStartLaunchCommandAdapter(unittest.TestCase):
    def test_adapter_only_does_not_raise(self):
        rom = tempfile.NamedTemporaryFile(suffix=".nes", delete=False)
        rom.write(b"nes")
        rom.close()
        self.addCleanup(lambda: os.path.exists(rom.name) and os.unlink(rom.name))
        game = {
            "name": "Game",
            "path": rom.name,
            "platform": "NES",
            "emulator_adapter_id": "retroarch-nes",
        }
        with mock.patch("shutil.which", return_value="/usr/bin/retroarch"), \
             mock.patch("pkg.platform_compat.IS_MACOS", False):
            args, cwd = _start_launch_command(game, {"NES": "ignored {path}"})
        self.assertEqual(args[0], "/usr/bin/retroarch")
        self.assertTrue(cwd)

    def test_missing_launch_command_raises(self):
        rom = tempfile.NamedTemporaryFile(suffix=".nes", delete=False)
        rom.write(b"nes")
        rom.close()
        self.addCleanup(lambda: os.path.exists(rom.name) and os.unlink(rom.name))
        game = {"name": "Game", "path": rom.name, "platform": "NES"}
        with mock.patch("pkg.parity.parity_emulator_defs.shutil.which", return_value=None), \
             mock.patch("pkg.platform_compat.IS_MACOS", False):
            with self.assertRaises(ValueError):
                _start_launch_command(game, {})


class WindowsDefinitionTests(unittest.TestCase):
    """Every adapter ships a Windows executable and core layout."""

    def test_every_adapter_declares_a_windows_executable(self):
        from pkg.parity.parity_emulator_defs import load_adapters

        missing = [a["adapter_id"] for a in load_adapters() if not a["native_exe_windows"]]
        self.assertEqual(missing, [])

    def test_windows_executables_are_windows_programs(self):
        from pkg.parity.parity_emulator_defs import load_adapters

        for adapter in load_adapters():
            self.assertTrue(
                adapter["native_exe_windows"].casefold().endswith(".exe"),
                adapter["adapter_id"],
            )

    def test_posix_executables_stay_posix(self):
        from pkg.parity.parity_emulator_defs import load_adapters

        for adapter in load_adapters():
            self.assertFalse(adapter["native_exe"].casefold().endswith(".exe"), adapter["adapter_id"])


class MacOSDefinitionTests(unittest.TestCase):
    """Every adapter declares what macOS runs (ADR 0085)."""

    def test_flatpak_ids_are_an_install_path_on_linux_only(self):
        from pkg.parity import parity_emulator_defs as defs

        root = Path(__file__).resolve().parent.parent / "emulator_defs"
        with mock.patch.object(defs, "IS_LINUX", False):
            off_linux = defs.load_adapters(root)
        with mock.patch.object(defs, "IS_LINUX", True):
            on_linux = defs.load_adapters(root)
        self.assertTrue(all(adapter["flatpak_app_id"] is None for adapter in off_linux))
        self.assertTrue(any(adapter["flatpak_app_id"] for adapter in on_linux))

    def test_every_adapter_declares_a_macos_executable(self):
        from pkg.parity.parity_emulator_defs import load_adapters

        for adapter in load_adapters():
            self.assertIn("native_exe_macos", adapter, adapter["adapter_id"])

    def test_the_macos_executable_is_a_bundle_or_a_program(self):
        from pkg.parity.parity_emulator_defs import load_adapters

        for adapter in load_adapters():
            value = adapter.get("native_exe_macos") or ""
            if not value:
                # No verified macOS build: the emulator is reported missing.
                continue
            self.assertNotIn("/", value, adapter["adapter_id"])
            if value.endswith(".app"):
                self.assertTrue(value.endswith(".app"), adapter["adapter_id"])
            else:
                self.assertFalse(value.casefold().endswith(".exe"), adapter["adapter_id"])

    def test_the_macos_bundle_is_preferred_on_macos(self):
        from pkg.parity.parity_emulator_defs import adapter_executable, find_adapter

        adapter = find_adapter("retroarch-snes")
        with mock.patch("pkg.parity.parity_emulator_defs.IS_MACOS", True), mock.patch(
            "pkg.parity.parity_emulator_defs.IS_WINDOWS", False
        ):
            self.assertEqual(adapter_executable(adapter), "RetroArch.app")
        with mock.patch("pkg.parity.parity_emulator_defs.IS_MACOS", False), mock.patch(
            "pkg.parity.parity_emulator_defs.IS_WINDOWS", False
        ):
            self.assertEqual(adapter_executable(adapter), adapter["native_exe"])

    @unittest.skipIf(os.name == "nt", "POSIX defs keep the libretro directory layout")
    def test_posix_retroarch_uses_the_libretro_directory(self):
        adapter = find_adapter("retroarch-snes")
        from pkg.parity.parity_emulator_defs import resolved_startup_args
        from pkg.platform_compat import libretro_core_filename, libretro_system_core_dir

        self.assertIn(libretro_system_core_dir() + libretro_core_filename("snes9x_libretro.so"), resolved_startup_args(adapter))

    @unittest.skipUnless(os.name == "nt", "Windows defs keep cores beside the executable")
    def test_windows_retroarch_uses_cores_beside_the_executable(self):
        adapter = find_adapter("retroarch-snes")
        self.assertNotIn(".so", " ".join(adapter["startup_args"]))
        self.assertIn("{EmulatorDir}\\cores\\snes9x_libretro.dll", adapter["startup_args"])

    @unittest.skipUnless(os.name == "nt", "the Windows binary is only preferred there")
    def test_windows_prefix_prefers_the_windows_binary(self):
        from pkg.parity.parity_emulator_defs import detect_adapter_prefix

        adapter = find_adapter("retroarch-snes")
        probed = []

        def which(name):
            probed.append(name)
            return "C:\\emulators\\" + name

        prefix = detect_adapter_prefix(adapter, which=which)
        self.assertEqual(prefix, ["C:\\emulators\\retroarch.exe"])
        self.assertEqual(probed[0], "retroarch.exe")


class SystemCoverageDefinitionTests(unittest.TestCase):
    """The 1.16.1 definitions for systems the bundle did not cover.

    Core file names are the official libretro buildbot names (checked against the
    nightly listing); Flathub ids were checked with `flatpak remote-info`.
    """

    RETROARCH_IDS = (
        "retroarch-genesis", "retroarch-sms", "retroarch-gamegear", "retroarch-segacd", "retroarch-pce",
        "retroarch-ngp", "retroarch-atari2600", "retroarch-atari7800", "retroarch-lynx", "retroarch-jaguar",
        "retroarch-wonderswan", "retroarch-virtualboy", "retroarch-c64", "retroarch-msx", "retroarch-amiga",
    )
    STANDALONE = {
        "flycast-dreamcast": "org.flycast.Flycast",
        "azahar-3ds": "org.azahar_emu.Azahar",
        "dosbox-staging-dos": "io.github.dosbox-staging",
    }

    def test_every_new_definition_loads_and_builds_a_launch_command(self):
        from pkg.parity.parity_emulator_defs import build_adapter_argv, find_adapter

        for adapter_id in self.RETROARCH_IDS + tuple(self.STANDALONE):
            with self.subTest(adapter=adapter_id):
                adapter = find_adapter(adapter_id)
                self.assertIsNotNone(adapter, adapter_id)
                prefix = (["flatpak", "run", adapter["flatpak_app_id"]] if adapter.get("flatpak_app_id")
                          else ["/usr/bin/emulator"])
                argv = build_adapter_argv(adapter, {"name": "G"}, "/roms/game.bin", prefix=prefix)
                self.assertEqual(argv[-1], "/roms/game.bin")

    @linux_flatpak_registry()
    def test_standalone_definitions_use_the_verified_flathub_ids(self):
        from pkg.parity.parity_emulator_defs import find_adapter

        for adapter_id, flatpak_id in self.STANDALONE.items():
            with self.subTest(adapter=adapter_id):
                self.assertEqual(find_adapter(adapter_id)["flatpak_app_id"], flatpak_id)

    @unittest.skipIf(sys.platform == "win32", "the system core path is /usr/lib/libretro; Windows uses cores\\ beside the emulator")
    def test_retroarch_cores_use_the_buildbot_names(self):
        from pkg.parity.parity_emulator_defs import find_adapter, resolved_startup_args
        from pkg.platform_compat import libretro_core_filename, libretro_system_core_dir

        expected = {
            "retroarch-genesis": "genesis_plus_gx", "retroarch-sms": "genesis_plus_gx",
            "retroarch-pce": "mednafen_pce_fast", "retroarch-ngp": "mednafen_ngp", "retroarch-atari2600": "stella",
            "retroarch-atari7800": "prosystem", "retroarch-lynx": "handy", "retroarch-jaguar": "virtualjaguar",
            "retroarch-wonderswan": "mednafen_wswan", "retroarch-virtualboy": "mednafen_vb",
            "retroarch-c64": "vice_x64sc", "retroarch-msx": "fmsx", "retroarch-amiga": "puae",
        }
        for adapter_id, core in expected.items():
            with self.subTest(adapter=adapter_id):
                startup = resolved_startup_args(find_adapter(adapter_id))
                self.assertIn(f"{libretro_system_core_dir()}{libretro_core_filename(core + '_libretro.so')}", startup)


@unittest.skipIf(sys.platform == "win32", "the Flatpak sandbox and the system core folder are Linux-only")
class FlatpakRetroArchCoreTests(unittest.TestCase):
    """RetroArch's Flatpak cannot load /usr/lib/libretro: its cores live in the user's app config.

    Verified in the sandbox: a core in ~/.var/app/org.libretro.RetroArch/config/retroarch/cores
    loads, and /usr/lib/libretro/<core> is refused ("path is not set"). Native launches keep
    the system path.
    """

    def setUp(self):
        from pkg.parity.parity_emulator_defs import find_adapter

        self.adapter = find_adapter("retroarch-snes")
        self.assertIsNotNone(self.adapter)

    def test_flatpak_launch_uses_the_sandboxs_user_cores_directory(self):
        from pkg.parity.parity_emulator_defs import build_adapter_argv
        from pkg.platform_compat import libretro_core_filename, libretro_system_core_dir

        argv = build_adapter_argv(
            self.adapter, {"name": "G"}, "/roms/g.sfc",
            prefix=["flatpak", "run", "org.libretro.RetroArch"],
        )
        core_index = argv.index("-L") + 1
        self.assertTrue(argv[core_index].endswith("/.var/app/org.libretro.RetroArch/config/retroarch/cores/" + libretro_core_filename("snes9x_libretro.so")), argv)
        self.assertNotIn(libretro_system_core_dir(), " ".join(argv))
        self.assertEqual(argv[-1], "/roms/g.sfc")

    def test_native_launch_keeps_the_system_core_path(self):
        from pkg.parity.parity_emulator_defs import build_adapter_argv
        from pkg.platform_compat import libretro_core_filename, libretro_system_core_dir

        argv = build_adapter_argv(self.adapter, {"name": "G"}, "/roms/g.sfc", prefix=["/usr/bin/retroarch"])
        self.assertIn(libretro_system_core_dir() + libretro_core_filename("snes9x_libretro.so"), argv)

    def test_only_a_system_core_under_a_flatpak_prefix_is_rewritten(self):
        from pkg.parity.parity_emulator_defs import flatpak_core_path
        from pkg.platform_compat import libretro_system_core_dir

        system = libretro_system_core_dir()
        self.assertEqual(flatpak_core_path(system + "x_libretro.so", ["/usr/bin/retroarch"]),
                         system + "x_libretro.so")
        self.assertEqual(flatpak_core_path("/opt/cores/y_libretro.so", ["flatpak", "run", "org.libretro.RetroArch"]),
                         "/opt/cores/y_libretro.so")
        self.assertTrue(flatpak_core_path(system + "z_libretro.so", ["flatpak", "run", "x"], home="/home/u")
                        .startswith("/home/u/.var/app/org.libretro.RetroArch/config/retroarch/cores/"))

class CoreChoiceTests(unittest.TestCase):
    """A game can launch with an installed RetroArch core instead of the definition's default."""

    def setUp(self):
        from pkg.parity import parity_emulator_defs as defs
        from pkg.platform_compat import libretro_system_core_dir

        self.defs = defs
        self.system_core_dir = libretro_system_core_dir()
        self.adapter = {"adapter_id": "retroarch-snes", "startup_args": ["-L", self.system_core_dir + "snes9x_libretro.so", "{path}"]}

    def test_only_a_plain_core_file_name_is_accepted(self):
        self.assertTrue(self.defs.valid_core_name("bsnes_libretro.so"))
        self.assertTrue(self.defs.valid_core_name("bsnes_libretro.dylib"))
        # Windows RetroArch cores are `.dll`; Rust `defs.rs` accepts them, so the
        # Python backend must not silently drop a core override chosen there.
        self.assertTrue(self.defs.valid_core_name("snes9x_libretro.dll"))
        for bad in ("", "../x_libretro.so", "a/b_libretro.so", "snes9x.so", "x_libretro.so; rm"):
            with self.subTest(bad=bad):
                self.assertFalse(self.defs.valid_core_name(bad))

    def test_the_choice_replaces_the_system_core_and_nothing_else(self):
        from pkg.platform_compat import libretro_core_filename
        chosen = self.defs.apply_core_override(self.adapter, {"retroarch_core": "bsnes_libretro.so"})
        self.assertEqual(chosen["startup_args"], ["-L", self.system_core_dir + libretro_core_filename("bsnes_libretro.so"), "{path}"])
        self.assertIs(self.defs.apply_core_override(self.adapter, {}), self.adapter)
        self.assertIs(self.defs.apply_core_override(self.adapter, {"retroarch_core": "../evil_libretro.so"}), self.adapter)
        other = {"adapter_id": "dolphin", "startup_args": ["--batch", "{path}"]}
        self.assertIs(self.defs.apply_core_override(other, {"retroarch_core": "bsnes_libretro.so"}), other)
        elsewhere = {"adapter_id": "retroarch-snes", "startup_args": ["-L", "/opt/cores/snes9x_libretro.so", "{path}"]}
        self.assertIs(self.defs.apply_core_override(elsewhere, {"retroarch_core": "bsnes_libretro.so"}), elsewhere)

    def test_the_choice_replaces_a_windows_core_beside_the_executable_as_a_dll(self):
        windows = {"adapter_id": "retroarch-snes", "startup_args": ["-L", "{EmulatorDir}\\cores\\snes9x_libretro.dll", "{path}"]}
        chosen = self.defs.apply_core_override(windows, {"retroarch_core": "bsnes_libretro.so"})
        self.assertEqual(chosen["startup_args"], ["-L", "{EmulatorDir}\\cores\\bsnes_libretro.dll", "{path}"])
        self.assertEqual(windows["startup_args"][1], "{EmulatorDir}\\cores\\snes9x_libretro.dll")

    @unittest.skipIf(sys.platform == "win32", "Windows definitions list their cores in startup_args_windows")
    def test_every_retroarch_definition_names_its_core_once_and_resolves_to_it(self):
        from pkg.parity import parity_emulator_defs as defs_module

        migrated = [a for a in defs_module.load_adapters() if a.get("retroarch_core")]
        self.assertEqual(len(migrated), 23)
        for adapter in migrated:
            with self.subTest(adapter=adapter["adapter_id"]):
                self.assertEqual(adapter["startup_args"].count("{retroarch_core}"), 1)
                self.assertEqual(
                    defs_module.resolved_startup_args(adapter)[:2],
                    ["-L", defs_module.RETROARCH_SYSTEM_CORE_DIR + defs_module.libretro_core_filename(adapter["retroarch_core"])],
                )

    def test_the_argv_uses_the_chosen_core_on_a_native_install(self):
        from pkg.platform_compat import libretro_core_filename
        argv = self.defs.build_adapter_argv(
            self.adapter, {"name": "G", "retroarch_core": "bsnes_libretro.so"}, "/roms/g.sfc", prefix=["/usr/bin/retroarch"],
        )
        self.assertEqual(argv, ["/usr/bin/retroarch", "-L", self.system_core_dir + libretro_core_filename("bsnes_libretro.so"), "/roms/g.sfc"])

    @unittest.skipIf(sys.platform == "win32", "the Flatpak sandbox is Linux-only")
    def test_the_argv_maps_the_chosen_core_into_the_flatpak_sandbox(self):
        from pkg.platform_compat import libretro_core_filename
        argv = self.defs.build_adapter_argv(
            self.adapter, {"name": "G", "retroarch_core": "bsnes_libretro.so"}, "/roms/g.sfc",
            prefix=["flatpak", "run", "org.libretro.RetroArch"],
        )
        self.assertEqual(argv[3], "-L")
        self.assertTrue(argv[4].endswith("/retroarch/cores/" + libretro_core_filename("bsnes_libretro.so")), argv)

    @unittest.skipIf(sys.platform == "win32", "the system and Flatpak core folders are Linux paths")
    def test_installed_cores_are_listed_once_with_where_they_are(self):
        with tempfile.TemporaryDirectory() as system, tempfile.TemporaryDirectory() as flatpak:
            Path(system, "snes9x_libretro.so").touch()
            Path(system, "readme.txt").touch()
            Path(flatpak, "snes9x_libretro.so").touch()
            Path(flatpak, "bsnes_libretro.so").touch()
            with mock.patch.object(self.defs, "RETROARCH_SYSTEM_CORE_DIR", system + "/"), \
                    mock.patch.object(self.defs, "retroarch_flatpak_core_dir", return_value=flatpak):
                cores = self.defs.installed_retroarch_cores()
        self.assertEqual(cores, [
            {"name": "bsnes_libretro.so", "location": "flatpak"},
            {"name": "snes9x_libretro.so", "location": "system"},
        ])

    @unittest.skipIf(sys.platform == "win32", "the table holds the Linux system core path")
    def test_the_emulator_table_and_platform_lookup_carry_the_core_not_the_token(self):
        from pkg.parity import parity_emulator_defs as defs_module

        self.assertNotIn("{retroarch_core}", json.dumps(defs_module.EMULATORS))
        self.assertIn(defs_module.RETROARCH_SYSTEM_CORE_DIR + defs_module.libretro_core_filename("snes9x_libretro.so"), json.dumps(defs_module.EMULATORS))
        _platform, info = defs_module.platform_for_extension("sfc")
        self.assertNotIn("{retroarch_core}", info["startup_args"])

    def test_the_cores_route_lists_what_is_installed(self):
        from handlers.launch import LaunchHandlers

        class Handler(LaunchHandlers):
            def __init__(self):
                self.responses = []

            def send_json(self, status, payload, **kwargs):
                self.responses.append((status, payload))

        listed = [{"name": "snes9x_libretro.so", "location": "system"}]
        with mock.patch("pkg.parity.parity_emulator_defs.installed_retroarch_cores", return_value=listed):
            handler = Handler()
            handler._api_get_api_v2_launch_cores(None)
        self.assertEqual(handler.responses, [(200, {"cores": listed})])

    def test_a_core_choice_needs_a_game_and_a_request_body_must_be_an_object(self):
        from api_errors import BadRequest
        from handlers.launch import LaunchHandlers

        handler = LaunchHandlers()
        with self.assertRaises(BadRequest):
            handler._api_post_api_v2_launch_core({"core": "bsnes_libretro.so"})
        with self.assertRaises(BadRequest):
            handler.launch_preflight("not an object")
        with self.assertRaises(BadRequest):
            handler.launch_preflight_batch("not an object")

    def test_a_token_without_a_valid_core_is_refused_when_the_definition_loads(self):
        from pkg.parity import parity_emulator_defs as defs_module

        raw = defs_module._parse_yaml((Path(__file__).resolve().parent.parent / "emulator_defs" / "retroarch-snes.yaml").read_text(encoding="utf-8"))
        raw.pop("retroarch_core", None)
        raw.pop("startup_args_windows", None)  # Windows would load those instead of the token
        with self.assertRaises(ValueError):
            defs_module._normalize_adapter(raw)

    def test_the_route_refuses_a_bad_name_and_stores_and_clears_a_good_one(self):
        from api_errors import BadRequest
        from handlers.launch import LaunchHandlers

        class Handler(LaunchHandlers):
            def __init__(self):
                self.responses = []

            def send_json(self, status, payload, **kwargs):
                self.responses.append((status, payload))

        state = {"games": [{"game_id": "g1", "name": "Chrono", "path": "/roms/c.sfc", "platform": "SNES"}], "profiles": {}}

        def apply(mutate):
            return None, mutate(state)

        handler = Handler()
        with mock.patch("webapp_state.transact_state", side_effect=apply):
            with self.assertRaises(BadRequest):
                handler._api_post_api_v2_launch_core({"game_id": "g1", "core": "../evil_libretro.so"})
            self.assertNotIn("retroarch_core", state["games"][0])
            handler._api_post_api_v2_launch_core({"game_id": "g1", "core": "bsnes_libretro.so"})
            self.assertEqual(state["games"][0]["retroarch_core"], "bsnes_libretro.so")
            handler._api_post_api_v2_launch_core({"game_id": "g1", "core": ""})
            self.assertNotIn("retroarch_core", state["games"][0])
        self.assertEqual(handler.responses[-1][0], 200)
        self.assertEqual(handler.responses[-1][1]["name"], "Chrono")


class EmulatorDefinitionConsistencyTests(unittest.TestCase):
    """IN-36: Amiga platform split, Cemu's missing .wua, DuckStation's `"*"` glob."""

    def test_amiga_definitions_share_one_platform(self):
        # Two spellings ("Amiga" from amiga-whdload.yaml and the WHDLoad
        # importer, "Commodore Amiga" from retroarch-amiga.yaml) split one
        # library into two platform buckets, so neither definition could fall
        # back to the other when its own emulator was missing.
        from pkg.parity.parity_emulator_defs import (
            build_platform_by_extension,
            build_platform_emulators,
            find_adapter,
        )

        whdload = find_adapter("amiga-whdload")
        retroarch = find_adapter("retroarch-amiga")
        self.assertEqual(whdload["platform"], "Amiga")
        self.assertEqual(retroarch["platform"], "Amiga")

        bucket = dict(build_platform_emulators()["Amiga"])
        self.assertIn("net.fsuae.FS-UAE", bucket)
        self.assertIn("org.libretro.RetroArch", bucket)

        # Both sets of dumps land in that one bucket, so a folder scan and a
        # WHDLoad import agree on the platform.
        by_extension = build_platform_by_extension()
        self.assertEqual(by_extension[".lha"], "Amiga")
        self.assertEqual(by_extension[".adf"], "Amiga")

        # The merged platform keeps its vendor family instead of falling into
        # "Other" in the constellation graph.
        from pkg.parity.parity_constellation import _family

        self.assertEqual(_family("Amiga"), "Commodore")

    def test_cemu_accepts_wua_archives(self):
        from pkg.parity.parity_emulator_defs import find_adapter, match_extension

        cemu = find_adapter("cemu-wiiu")
        self.assertIn("wua", cemu["extensions"], "Cemu ships .wua archives since 1.27/2.0")
        self.assertEqual(match_extension("Game (USA).wua", cemu["extensions"]), ".wua")
        # A folder scan only sees extensions the whitelist knows, and the
        # whitelist is built from the definitions.
        import openbox

        self.assertIn(".wua", openbox.EXTENSIONS)
        from pkg.state.imports import EXTENSIONS as state_extensions

        self.assertIn(".wua", state_extensions)

    def test_duckstation_state_glob_is_narrow(self):
        from pkg.parity.parity_emulator_defs import find_adapter
        from pkg.parity.parity_resume import match_rel_path_glob

        globs = find_adapter("duckstation-psx")["state"]["glob"]
        self.assertEqual(globs, ["*.sav"])
        # DuckStation writes "<serial> - <title>.sav" save states; "*" also
        # claimed memory cards, textures and any stray file in the directory.
        self.assertTrue(match_rel_path_glob(globs[0], "SLUS-00594 - Chrono.sav"))
        for other in ("SLUS-00594 - Chrono.mcd", "textures.png", "notes.txt"):
            with self.subTest(candidate=other):
                self.assertFalse(match_rel_path_glob(globs[0], other))

    def test_no_definition_claims_every_file_in_the_state_dir(self):
        # A bare "*" glob turns the whole state directory into resume
        # candidates; a definition that advertises state has to name a pattern.
        from pkg.parity.parity_emulator_defs import load_adapters

        offenders = [
            adapter["adapter_id"]
            for adapter in load_adapters()
            if "*" in (adapter["state"]["glob"] or [])
        ]
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
