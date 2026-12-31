#!/usr/bin/env python3
"""Tests for Steam gamescope guest helpers."""

import unittest
from unittest import mock

import os
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import pkg.parity.parity_gamescope as parity_gamescope
from pkg.parity.parity_gamescope import (
    OPENBOX_STEAM_GAME_ID,
    game_mode_url,
    is_gamescope_guest,
    is_steam_launch,
    kiosk_command,
    mark_process_windows,
    open_ui,
    resolve_app_window_browser,
    resolve_kiosk_browser,
    set_steam_game_prop,
    should_nest_gamescope,
    steam_game_id_for,
)


def desktop_opener():
    """Return the command this platform opens URLs with, and the mode it reports."""
    if sys.platform == "darwin":
        return ["/usr/bin/open"], "default"
    return ["/usr/bin/xdg-open"], "xdg-open"


class DetectionTests(unittest.TestCase):
    def test_empty_env_is_not_guest(self):
        self.assertFalse(is_gamescope_guest({}))

    def test_force_makes_guest(self):
        self.assertTrue(is_gamescope_guest({}, force=True))

    def test_gamescope_wayland_display(self):
        self.assertTrue(is_gamescope_guest({"GAMESCOPE_WAYLAND_DISPLAY": "gamescope-0"}))

    def test_xdg_current_desktop_gamescope(self):
        self.assertTrue(is_gamescope_guest({"XDG_CURRENT_DESKTOP": "gamescope"}))

    def test_gnome_desktop_not_guest(self):
        self.assertFalse(
            is_gamescope_guest(
                {
                    "XDG_CURRENT_DESKTOP": "GNOME",
                    "XDG_SESSION_TYPE": "wayland",
                    "DISPLAY": ":0",
                }
            )
        )

    def test_should_not_nest_when_guest(self):
        self.assertFalse(should_nest_gamescope({"GAMESCOPE_WAYLAND_DISPLAY": "1"}))
        self.assertTrue(should_nest_gamescope({}))


class UrlAndBrowserTests(unittest.TestCase):
    def test_game_mode_url_adds_deeplink(self):
        url = game_mode_url("http://127.0.0.1:9/?token=abc")
        self.assertIn("token=abc", url)
        self.assertIn("deeplink=bigbox", url)

    def test_resolve_kiosk_browser_order(self):
        def which(name):
            return "/usr/bin/google-chrome" if name == "google-chrome" else None

        with mock.patch.object(
            parity_gamescope, "browser_application_commands",
            return_value=["google-chrome", "chromium", "brave-browser", "firefox"],
        ):
            self.assertEqual(resolve_kiosk_browser(which=which), ["/usr/bin/google-chrome"])

    def test_resolve_kiosk_browser_none(self):
        with mock.patch.object(
            parity_gamescope, "browser_application_commands",
            return_value=["google-chrome", "chromium", "brave-browser", "firefox"],
        ):
            self.assertIsNone(resolve_kiosk_browser(which=lambda name: None))

    def test_resolve_app_window_browser_uses_chromium_family(self):
        def which(name):
            return "/usr/bin/brave-browser" if name == "brave-browser" else None

        with mock.patch.object(
            parity_gamescope, "browser_application_commands",
            return_value=["google-chrome", "chromium", "brave-browser", "firefox"],
        ):
            self.assertEqual(resolve_app_window_browser(which=which), ["/usr/bin/brave-browser"])

    def test_resolve_app_window_browser_firefox_fallback(self):
        def which(name):
            return "/usr/bin/firefox" if name == "firefox" else None

        with mock.patch.object(
            parity_gamescope, "browser_application_commands",
            return_value=["google-chrome", "chromium", "brave-browser", "firefox"],
        ):
            self.assertEqual(resolve_app_window_browser(which=which), ["/usr/bin/firefox"])

    def test_resolve_app_window_browser_none(self):
        with mock.patch.object(
            parity_gamescope, "browser_application_commands",
            return_value=["google-chrome", "chromium", "brave-browser", "firefox"],
        ):
            self.assertIsNone(resolve_app_window_browser(which=lambda name: None))

    def test_an_injected_finder_does_not_hide_platform_browser_paths(self):
        """`browser_application_commands()` carries the macOS/Windows absolute paths."""
        absolute = "/opt/host/Google Chrome"
        with mock.patch.object(
            parity_gamescope, "browser_application_commands", return_value=[absolute, "firefox"]
        ), mock.patch.object(Path, "is_file", return_value=True):
            self.assertEqual(resolve_kiosk_browser(which=lambda name: None), [absolute])
        # Firefox stays out of the kiosk list even when it is the only install.
        with mock.patch.object(
            parity_gamescope, "browser_application_commands", return_value=["firefox"]
        ), mock.patch.object(parity_gamescope, "IS_LINUX", False):
            self.assertIsNone(resolve_kiosk_browser(which=lambda name: None))

    def test_app_window_retries_the_platform_list_before_firefox(self):
        """Rust `resolve_app_window_browser` retries the platform list; Python must too."""
        seen = []

        def which(name):
            seen.append(name)
            return "/usr/bin/msedge" if name == "microsoft-edge" else None

        with mock.patch.object(
            parity_gamescope,
            "browser_application_commands",
            return_value=["chromium", "firefox", "microsoft-edge"],
        ):
            self.assertEqual(resolve_app_window_browser(which=which), ["/usr/bin/msedge"])
        self.assertIn("microsoft-edge", seen)

    def test_host_helper_env_drops_credentials_and_keeps_the_display(self):
        """xdg-open and host browsers must not inherit the server's secrets."""
        source = {
            "PATH": "/usr/bin",
            "DISPLAY": ":0",
            "WAYLAND_DISPLAY": "wayland-0",
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "SSH_AUTH_SOCK": "/run/agent.sock",
            "LD_LIBRARY_PATH": "/tmp/.mount/lib",
            "OPENBOX_TOKEN": "server-token",
            "IGDB_CLIENT_SECRET": "igdb-secret",
            "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE",
            "TLS_PRIVATE_KEY": "key-material",
            "SUDO_PASSWD": "hunter2",
            "SESSION_COOKIE": "cookie",
            "HTTP_AUTHORIZATION": "Bearer x",
        }
        env = parity_gamescope.host_helper_env(source)
        for kept in ("PATH", "DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK"):
            self.assertIn(kept, env)
        for dropped in (
            "LD_LIBRARY_PATH",
            "OPENBOX_TOKEN",
            "IGDB_CLIENT_SECRET",
            "AWS_ACCESS_KEY_ID",
            "TLS_PRIVATE_KEY",
            "SUDO_PASSWD",
            "SESSION_COOKIE",
            "HTTP_AUTHORIZATION",
        ):
            self.assertNotIn(dropped, env)

    def test_kiosk_command_app_flag(self):
        cmd = kiosk_command(["/usr/bin/google-chrome"], "http://127.0.0.1/?token=1")
        self.assertEqual(cmd[0], "/usr/bin/google-chrome")
        self.assertIn("--app=http://127.0.0.1/?token=1", cmd)

    def test_a_flatpak_chromium_browser_gets_chromium_flags(self):
        """PP-27: flatpak argv says nothing about the browser, so look at the app id."""
        url = "http://127.0.0.1:8080/"
        for app_id in ("org.chromium.Chromium", "com.google.Chrome", "com.brave.Browser", "com.microsoft.Edge"):
            cmd = kiosk_command(["/usr/bin/flatpak", "run", app_id], url, width=1280, height=720)
            self.assertEqual(cmd[:3], ["/usr/bin/flatpak", "run", app_id])
            self.assertIn(f"--app={url}", cmd, app_id)
            self.assertIn("--window-size=1280,720", cmd, app_id)
            # The URL rides inside --app=, never as a positional argument.
            self.assertNotIn(url, cmd, app_id)
            self.assertNotIn("--width", cmd, app_id)

    def test_a_flatpak_firefox_keeps_the_firefox_flags(self):
        cmd = kiosk_command(["/usr/bin/flatpak", "run", "org.mozilla.firefox"], "http://127.0.0.1:8080/", width=1280, height=720)
        self.assertIn("http://127.0.0.1:8080/", cmd)
        self.assertIn("--width", cmd)
        self.assertIn("--height", cmd)
        self.assertFalse(any(arg.startswith("--app=") for arg in cmd))

    def test_open_ui_guest_uses_kiosk(self):
        calls = []

        def fake_which(name):
            return "/bin/chromium" if name == "chromium" else None

        def fake_popen(args, **kwargs):
            calls.append(args)
            return mock.Mock()

        result = open_ui(
            "http://127.0.0.1:1/?token=t",
            guest=True,
            popen=fake_popen,
            browser_open=lambda url: calls.append(["browse", url]),
            which=fake_which,
        )
        self.assertEqual(result["mode"], "kiosk")
        self.assertIn("deeplink=bigbox", result["url"])
        self.assertTrue(any("--app=" in str(part) for part in calls[0]))
        self.assertIn("pid", result)

    def test_open_ui_guest_falls_back_on_oserror(self):
        browsed = []

        def fake_popen(args, **kwargs):
            raise OSError("spawn failed")

        # The system opener must fail too, or Windows would stop here.
        with mock.patch.object(parity_gamescope, "open_path", side_effect=OSError("no shell")):
            result = open_ui(
                "http://127.0.0.1:1/?token=t",
                guest=True,
                popen=fake_popen,
                browser_open=lambda url: browsed.append(url),
                which=lambda name: "/bin/chromium" if "chrom" in name else None,
            )
        self.assertEqual(result["mode"], "webbrowser")
        self.assertIn("deeplink=bigbox", browsed[0])

    @unittest.skipIf(os.name == "nt", "Windows opens the default browser instead of xdg-open")
    def test_open_ui_desktop_uses_the_platform_opener_with_clean_env(self):
        calls = []

        def fake_popen(args, **kwargs):
            calls.append((args, kwargs.get("env")))
            return mock.Mock(pid=55)

        result = open_ui(
            "http://127.0.0.1:1/?token=t",
            guest=False,
            popen=fake_popen,
            browser_open=lambda url: self.fail("webbrowser should not run"),
            which=lambda name: "/usr/bin/xdg-open" if name == "xdg-open" else None,
            environ={
                "LD_LIBRARY_PATH": "/tmp/appimage/usr/lib",
                "PYTHONHOME": "/tmp/appimage/usr",
                "DISPLAY": ":0",
                "PATH": "/usr/bin",
            },
        )
        opener, mode = desktop_opener()
        self.assertEqual(result["mode"], mode)
        self.assertEqual(calls[0][0], opener + ["http://127.0.0.1:1/?token=t"])
        self.assertNotIn("LD_LIBRARY_PATH", calls[0][1])
        self.assertNotIn("PYTHONHOME", calls[0][1])

    def test_open_ui_desktop_falls_back_to_webbrowser(self):
        browsed = []
        # No system opener either: every platform must reach the same
        # webbrowser path.
        def failing_popen(*args, **kwargs):
            raise OSError("spawn failed")

        with mock.patch.object(parity_gamescope, "open_path", side_effect=OSError("no shell")):
            result = open_ui(
                "http://127.0.0.1:1/?token=t",
                guest=False,
                popen=failing_popen,
                browser_open=lambda url: browsed.append(url),
                which=lambda name: None,
            )
        self.assertEqual(result["mode"], "webbrowser")
        self.assertEqual(browsed, ["http://127.0.0.1:1/?token=t"])

    @unittest.skipUnless(os.name == "nt", "Windows opens the default browser, not xdg-open")
    def test_open_ui_desktop_uses_default_browser_on_windows(self):
        with mock.patch.object(parity_gamescope, "open_path") as opener:
            result = open_ui(
                "http://127.0.0.1:1/?token=t",
                guest=False,
                popen=lambda *a, **k: self.fail("popen should not run"),
                browser_open=lambda url: self.fail("webbrowser should not run"),
                which=lambda name: "/usr/bin/xdg-open" if name == "xdg-open" else None,
            )
        self.assertEqual(result["mode"], "default")
        self.assertEqual(result["browser"], "")
        opener.assert_called_once_with("http://127.0.0.1:1/?token=t")

    def test_open_ui_native_window_uses_app_mode(self):
        calls = []

        def fake_which(name):
            return "/bin/google-chrome" if name == "google-chrome" else None

        def fake_popen(args, **kwargs):
            calls.append(args)
            return mock.Mock(pid=77)

        with mock.patch.object(
            parity_gamescope, "browser_application_commands",
            return_value=["google-chrome", "chromium", "brave-browser", "firefox"],
        ):
            result = open_ui(
                "http://127.0.0.1:1/?token=t",
                guest=False,
                native_window=True,
                popen=fake_popen,
                browser_open=lambda url: self.fail("webbrowser should not run"),
                which=fake_which,
            )
        self.assertEqual(result["mode"], "app")
        self.assertNotIn("deeplink", result["url"])
        self.assertTrue(any("--app=http://127.0.0.1:1/?token=t" == str(part) for part in calls[0]))
        self.assertEqual(result["pid"], 77)

    @unittest.skipIf(os.name == "nt", "Windows opens the default browser instead of xdg-open")
    def test_open_ui_native_window_falls_back_to_the_platform_opener(self):
        calls = []

        def fake_which(name):
            return "/usr/bin/xdg-open" if name == "xdg-open" else None

        def fake_popen(args, **kwargs):
            calls.append(args)
            return mock.Mock(pid=1)

        with mock.patch.object(
            parity_gamescope, "browser_application_commands",
            return_value=["google-chrome", "chromium", "brave-browser", "firefox"],
        ):
            result = open_ui(
                "http://127.0.0.1:1/?token=t",
                guest=False,
                native_window=True,
                popen=fake_popen,
                browser_open=lambda url: self.fail("webbrowser should not run"),
                which=fake_which,
            )
        opener, mode = desktop_opener()
        self.assertEqual(result["mode"], mode)
        self.assertEqual(calls[0], opener + ["http://127.0.0.1:1/?token=t"])

    def test_open_ui_native_window_firefox_fallback(self):
        calls = []

        def fake_which(name):
            return "/usr/bin/firefox" if name == "firefox" else None

        def fake_popen(args, **kwargs):
            calls.append(args)
            return mock.Mock(pid=9)

        with mock.patch.object(
            parity_gamescope, "browser_application_commands",
            return_value=["google-chrome", "chromium", "brave-browser", "firefox"],
        ):
            result = open_ui(
                "http://127.0.0.1:1/?token=t",
                guest=False,
                native_window=True,
                popen=fake_popen,
                browser_open=lambda url: self.fail("webbrowser should not run"),
                which=fake_which,
            )
        self.assertEqual(result["mode"], "app")
        self.assertEqual(calls[0][0], "/usr/bin/firefox")
        self.assertIn("--new-window", calls[0])


class PropTests(unittest.TestCase):
    def test_steam_game_id_from_app_id(self):
        self.assertEqual(steam_game_id_for({"steam_app_id": "570"}), 570)

    def test_steam_game_id_synthetic_stable(self):
        game = {"name": "Local ROM", "path": "/games/a.nes"}
        self.assertEqual(steam_game_id_for(game), steam_game_id_for(game))
        self.assertNotEqual(steam_game_id_for(game), OPENBOX_STEAM_GAME_ID)

    def test_set_steam_game_prop_builds_argv(self):
        seen = {}

        def runner(cmd, **kwargs):
            seen["cmd"] = cmd
            return mock.Mock(returncode=0)

        ok = set_steam_game_prop(
            "0x123",
            OPENBOX_STEAM_GAME_ID,
            xprop="/usr/bin/xprop",
            display=":0",
            runner=runner,
        )
        self.assertTrue(ok)
        self.assertEqual(seen["cmd"][0], "/usr/bin/xprop")
        self.assertIn("STEAM_GAME", seen["cmd"])
        self.assertEqual(seen["cmd"][-1], str(OPENBOX_STEAM_GAME_ID))

    def test_set_steam_game_prop_noop_without_xprop(self):
        self.assertFalse(set_steam_game_prop("1", 2, xprop="", display=":0"))

    def test_set_steam_game_prop_noop_without_display(self):
        self.assertFalse(set_steam_game_prop("1", 2, xprop="/usr/bin/xprop", display=""))

    def test_mark_process_windows(self):
        runs = []

        def runner(cmd, **kwargs):
            runs.append(cmd)
            if cmd[0] == "/bin/xdotool":
                return mock.Mock(returncode=0, stdout="42\n")
            return mock.Mock(returncode=0)

        marked = mark_process_windows(
            99,
            570,
            attempts=2,
            delay=0,
            sleep=lambda _s: None,
            xdotool="/bin/xdotool",
            xprop="/bin/xprop",
            display=":0",
            runner=runner,
        )
        self.assertEqual(marked, ["42"])
        self.assertTrue(any(cmd[0] == "/bin/xprop" for cmd in runs))

    def test_mark_process_windows_by_name_fallback(self):
        runs = []

        def runner(cmd, **kwargs):
            runs.append(cmd)
            if len(cmd) >= 3 and cmd[1] == "search" and cmd[2] == "--pid":
                return mock.Mock(returncode=1, stdout="")
            if len(cmd) >= 3 and cmd[1] == "search" and cmd[2] == "--name":
                return mock.Mock(returncode=0, stdout="99\n")
            return mock.Mock(returncode=0)

        marked = mark_process_windows(
            123,
            OPENBOX_STEAM_GAME_ID,
            attempts=1,
            delay=0,
            sleep=lambda _s: None,
            window_name="OpenBox",
            xdotool="/bin/xdotool",
            xprop="/bin/xprop",
            display=":0",
            runner=runner,
        )
        self.assertEqual(marked, ["99"])
        self.assertTrue(any(len(cmd) >= 3 and cmd[2] == "--name" for cmd in runs))

    def test_is_steam_launch(self):
        self.assertTrue(is_steam_launch(["steam", "-applaunch", "570"]))
        self.assertTrue(is_steam_launch(["xdg-open", "steam://rungameid/570"]))
        self.assertTrue(is_steam_launch(["flatpak", "run", "com.valvesoftware.Steam", "-applaunch", "1"]))
        self.assertFalse(is_steam_launch(["retroarch", "-L", "core.so", "rom.nes"]))


if __name__ == "__main__":
    unittest.main()
