"""Tests for parity integration helpers."""

import os
import time
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from pkg.parity.parity_integrations import (
    auto_attach_obs_recording,
    capture_screenshot,
    download_bezel,
    download_emumovies_media,
    export_highscores,
    find_latest_recording,
    import_highscores,
    inject_retroachievements,
    load_emumovies_credentials,
    obs_recording_status,
    save_emumovies_credentials,
)


class IntegrationTests(unittest.TestCase):
    def test_find_latest_recording(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            older = root / "old.mp4"
            newer = root / "new.mp4"
            older.write_bytes(b"a")
            newer.write_bytes(b"b")
            now = time.time()
            os.utime(older, (now - 120, now - 120))
            os.utime(newer, (now - 60, now - 60))
            since = datetime.now() - timedelta(minutes=5)
            self.assertEqual(find_latest_recording(root, since=since), str(newer))

    def test_auto_attach_obs_recording(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            recording = root / "session.mp4"
            recording.write_bytes(b"video")
            game = {"name": "Demo", "video": ""}
            started = datetime.now() - timedelta(minutes=1)
            path = auto_attach_obs_recording(
                game,
                started,
                settings={"obs_auto_attach": True, "obs_recording_path": str(root)},
            )
            self.assertEqual(path, str(recording))
            self.assertEqual(game["video_recording"], str(recording))

    def test_obs_recording_requires_recent_output(self):
        # OBS running with no recent recording must report recording=False.
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch("pkg.parity.parity_integrations.obs_recording_directory", return_value=root), \
                 mock.patch("pkg.parity.parity_integrations._pgrep", return_value=True), \
                 mock.patch("pkg.parity.parity_integrations.shutil.which", return_value="/usr/bin/obs"):
                status = obs_recording_status()
            self.assertTrue(status["running"])
            self.assertFalse(status["recording"])
        # A fresh recording marks OBS as actively recording.
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "session.mp4").write_bytes(b"video")
            with mock.patch("pkg.parity.parity_integrations.obs_recording_directory", return_value=root), \
                 mock.patch("pkg.parity.parity_integrations._pgrep", return_value=True), \
                 mock.patch("pkg.parity.parity_integrations.shutil.which", return_value="/usr/bin/obs"):
                status = obs_recording_status()
            self.assertTrue(status["recording"])

    def test_capture_screenshot_window_hint_is_used(self):
        with TemporaryDirectory() as directory:
            dest = Path(directory) / "shot.png"
            commands = []
            def fake_run(command, **kwargs):
                commands.append(command)
                dest.write_bytes(b"png")
                return mock.Mock(returncode=0)
            with mock.patch("pkg.parity.parity_integrations.shutil.which", return_value="/fake/tool"), \
                 mock.patch("pkg.parity.parity_integrations.subprocess.run", side_effect=fake_run):
                result = capture_screenshot(str(dest), window_hint="Game Window")
            self.assertEqual(result, str(dest))
            self.assertTrue(commands, "a screenshot tool must be attempted")
            if sys.platform == "darwin":
                # screencapture has no window mode, so the capture is the
                # whole screen.
                self.assertEqual(commands[0], ["/usr/sbin/screencapture", "-x", str(dest)])
            else:
                self.assertEqual(commands[0], ["gnome-screenshot", "-w", "-f", str(dest)])

    def test_highscore_export_and_import(self):
        with TemporaryDirectory() as directory:
            home = Path(directory)
            hi = home / ".mame/hi"
            hi.mkdir(parents=True)
            (hi / "pacman.hi").write_bytes(b"score")
            game = {"name": "Pac-Man", "path": "/roms/pacman.zip", "rom_name": "pacman"}
            export_dir = home / "export"
            result = export_highscores(game, export_dir, home=home)
            self.assertTrue(Path(result["manifest"]).is_file())
            (hi / "pacman.hi").unlink()
            restored = import_highscores(game, export_dir, home=home)
            self.assertTrue(restored)
            self.assertTrue((hi / "pacman.hi").is_file())

    def test_highscore_import_refuses_a_blank_path_and_foreign_files(self):
        """An omitted path used to resolve to the server CWD (`.`) and copy every file."""
        game = {"name": "Pac-Man", "path": "/roms/pacman.zip", "rom_name": "pacman"}
        with TemporaryDirectory() as directory:
            home = Path(directory)
            for blank in ("", "   ", None):
                with self.assertRaises(ValueError):
                    import_highscores(game, blank, home=home)
            with self.assertRaises(ValueError):
                import_highscores(game, "relative/highscores", home=home)
            with self.assertRaises(ValueError):
                import_highscores(game, str(home / "missing"), home=home)

            bundle = home / "bundle"
            bundle.mkdir()
            (bundle / "pacman.hi").write_bytes(b"score")
            (bundle / "notes.txt").write_text("not a high score", encoding="utf-8")
            (bundle / "id_rsa").write_text("private", encoding="utf-8")
            restored = import_highscores(game, str(bundle), home=home)
            self.assertEqual(len(restored), 1)
            self.assertTrue((home / ".mame/hi/pacman.hi").is_file())
            # No manifest: only `.hi` files are eligible, never every regular file.
            copied = sorted(path.name for path in (home / ".mame/hi").iterdir())
            self.assertEqual(copied, ["pacman.hi"])

    def test_emumovies_compatibility_delegates_to_provider(self):
        game = {"name": "Rock & Roll Racing: Deluxe", "platform": "SNES"}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch(
                "pkg.parity.parity_emumovies.download_emumovies_media",
                return_value=str(root / "cover.jpg"),
            ) as provider:
                result = download_emumovies_media(game, {"username": "u", "password": "p"}, root, "snap")
        self.assertEqual(result, str(root / "cover.jpg"))
        provider.assert_called_once_with(
            game, {"username": "u", "password": "p"}, root, "snap",
        )

    def test_download_bezel_preserves_existing_on_bad_archive(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            # A valid first download.
            good_zip = root / "NES-bezels.zip"
            with zipfile.ZipFile(good_zip, "w") as package:
                package.writestr("bezels/bezel.png", b"good")
            def good_opener(request, timeout=0):
                return open(good_zip, "rb")
            first = download_bezel("NES", root, opener=good_opener)
            self.assertTrue(Path(first, "bezels", "bezel.png").is_file())
            # A corrupt second download must not destroy the existing bezels.
            with mock.patch("pkg.parity.parity_integrations.safe_zip_extract", side_effect=ValueError("corrupt zip")):
                with self.assertRaises(ValueError):
                    download_bezel("NES", root, opener=good_opener)
            self.assertTrue(Path(first, "bezels", "bezel.png").is_file())


class RetroAchievementsInjectionTests(unittest.TestCase):
    def test_pcsx2_injection_is_scoped_to_the_achievements_section(self):
        with TemporaryDirectory() as directory:
            home = Path(directory)
            ini = home / ".config/PCSX2/inis/PCSX2.ini"
            ini.parent.mkdir(parents=True)
            ini.write_text(
                "[EmuCore]\nEnabled = false\nFastBoot = true\n\n"
                "[Achievements]\nEnabled = false\nUsername =\nToken =\n\n"
                "[USB1]\nEnabled = false\n",
                encoding="utf-8",
            )
            result = inject_retroachievements(
                {"username": "player1", "api_key": "secret"}, home=home,
            )
            self.assertEqual(result["updated"], [str(ini)])
            self.assertEqual(
                ini.read_text(encoding="utf-8"),
                "[EmuCore]\nEnabled = false\nFastBoot = true\n\n"
                "[Achievements]\nEnabled = true\nUsername = player1\nToken = secret\n\n"
                "[USB1]\nEnabled = false\n",
            )

    def test_dolphin_writes_retroachievements_ini_not_dolphin_ini(self):
        with TemporaryDirectory() as directory:
            home = Path(directory)
            dolphin_dir = home / ".config/dolphin-emu"
            dolphin_dir.mkdir(parents=True)
            dolphin_ini = dolphin_dir / "Dolphin.ini"
            dolphin_body = (
                "[Analytics]\nEnabled = False\n"
                "[BluetoothPassthrough]\nEnabled = False\n"
                "[General]\nISOPaths = 0\n"
            )
            dolphin_ini.write_text(dolphin_body, encoding="utf-8")
            retro_ini = dolphin_dir / "RetroAchievements.ini"
            retro_ini.write_text(
                "[Achievements]\nEnabled = False\n\n[RichPresence]\nEnabled = False\n",
                encoding="utf-8",
            )
            result = inject_retroachievements(
                {"username": "player1", "api_key": "secret"}, home=home,
            )
            self.assertEqual(result["updated"], [str(retro_ini)])
            # Dolphin.ini keeps every unrelated Enabled key untouched.
            self.assertEqual(dolphin_ini.read_text(encoding="utf-8"), dolphin_body)
            self.assertEqual(
                retro_ini.read_text(encoding="utf-8"),
                "[Achievements]\nEnabled = True\nUsername = player1\nApiToken = secret\n\n"
                "[RichPresence]\nEnabled = False\n",
            )

    def test_injection_creates_nothing_for_uninstalled_emulators(self):
        with TemporaryDirectory() as directory:
            home = Path(directory)
            result = inject_retroachievements(
                {"username": "player1", "api_key": "secret"}, home=home,
            )
            self.assertEqual(result["updated"], [])
            self.assertTrue(result["skipped"])
            # No stub configs, and no config directories either.
            self.assertEqual(list(home.rglob("*")), [])

    def test_injection_is_idempotent(self):
        with TemporaryDirectory() as directory:
            home = Path(directory)
            ini = home / ".config/PCSX2/inis/PCSX2.ini"
            ini.parent.mkdir(parents=True)
            ini.write_text("[EmuCore]\nEnabled = false\n", encoding="utf-8")
            credentials = {"username": "player1", "api_key": "secret"}
            inject_retroachievements(credentials, home=home)
            first = ini.read_text(encoding="utf-8")
            inject_retroachievements(credentials, home=home)
            self.assertEqual(ini.read_text(encoding="utf-8"), first)
            self.assertEqual(
                first,
                "[EmuCore]\nEnabled = false\n\n"
                "[Achievements]\nEnabled = true\nUsername = player1\nToken = secret\n",
            )

    def test_injection_rejects_line_breaks_and_quotes(self):
        with TemporaryDirectory() as directory:
            home = Path(directory)
            ini = home / ".config/PCSX2/inis/PCSX2.ini"
            ini.parent.mkdir(parents=True)
            ini.write_text("[Achievements]\nEnabled = false\n", encoding="utf-8")
            for credentials in (
                {"username": "player\n1", "api_key": "secret"},
                {"username": "player1", "api_key": "sec\rret"},
                {"username": 'play"er', "api_key": "secret"},
                {"username": "player1", "api_key": 'sec"ret'},
            ):
                with self.assertRaises(ValueError):
                    inject_retroachievements(credentials, home=home)
            self.assertEqual(ini.read_text(encoding="utf-8"), "[Achievements]\nEnabled = false\n")

    def test_retroarch_cfg_updates_flat_keys(self):
        with TemporaryDirectory() as directory:
            home = Path(directory)
            cfg = home / ".config/retroarch/retroarch.cfg"
            cfg.parent.mkdir(parents=True)
            cfg.write_text('video_driver = "gl"\ncheevos_enable = "false"\n', encoding="utf-8")
            result = inject_retroachievements(
                {"username": "player1", "api_key": "secret"}, home=home, hardcore=True,
            )
            self.assertEqual(result["updated"], [str(cfg)])
            self.assertEqual(
                cfg.read_text(encoding="utf-8"),
                'video_driver = "gl"\ncheevos_enable = true\ncheevos_username = "player1"\n'
                'cheevos_password = "secret"\ncheevos_token = "secret"\n'
                "cheevos_hardcore_enabled = true\n",
            )
            # The Flatpak copy of an emulator that is not installed stays absent.
            self.assertFalse(
                (home / ".var/app/org.libretro.RetroArch/config/retroarch/retroarch.cfg").exists()
            )


class EmuMoviesCredentialTests(unittest.TestCase):
    """PP-171: a corrupt file must not crash `/api/state`, and a blank password keeps the saved one."""

    def test_corrupt_or_partial_file_is_ignored(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            empty_environment = {"EMUMOVIES_USERNAME": "", "EMUMOVIES_PASSWORD": ""}
            with mock.patch.dict(os.environ, empty_environment):
                # `UnicodeDecodeError` is a ValueError, but only JSONDecodeError
                # was caught, so this raised out of `/api/state`.
                (root / "emumovies.json").write_bytes(b"\xff\xfe not utf-8")
                self.assertEqual(load_emumovies_credentials(root), {})
                # A username without a password is not a usable pair.
                (root / "emumovies.json").write_text('{"username": "u"}', encoding="utf-8")
                self.assertEqual(load_emumovies_credentials(root), {})
                (root / "emumovies.json").write_text('"just a string"', encoding="utf-8")
                self.assertEqual(load_emumovies_credentials(root), {})

    def test_blank_password_keeps_the_saved_one(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            save_emumovies_credentials(root, "user", "secret")
            save_emumovies_credentials(root, "user", "")
            self.assertEqual(
                load_emumovies_credentials(root),
                {"username": "user", "password": "secret"},
            )
            save_emumovies_credentials(root, "user", "new-secret")
            self.assertEqual(
                load_emumovies_credentials(root),
                {"username": "user", "password": "new-secret"},
            )


class ScreenshotCommandTests(unittest.TestCase):
    """PP-172: Spectacle needs `-b` in every capture mode or it opens its GUI."""

    def test_spectacle_always_runs_in_the_background(self):
        with TemporaryDirectory() as directory:
            dest = Path(directory) / "shot.png"
            commands = []
            def fake_run(command, **kwargs):
                commands.append(command)
                dest.write_bytes(b"png")
                return mock.Mock(returncode=0)
            def only_spectacle(name):
                return "/usr/bin/spectacle" if name == "spectacle" else None
            with mock.patch("pkg.parity.parity_integrations.macos_screenshot_command", return_value=None), \
                 mock.patch("pkg.parity.parity_integrations.shutil.which", side_effect=only_spectacle), \
                 mock.patch("pkg.parity.parity_integrations.subprocess.run", side_effect=fake_run):
                capture_screenshot(str(dest), window_hint="RetroArch")
            self.assertEqual(
                commands[0],
                ["spectacle", "-b", "-a", "-n", "-o", str(dest)],
            )
            commands.clear()
            dest.unlink()
            with mock.patch("pkg.parity.parity_integrations.macos_screenshot_command", return_value=None), \
                 mock.patch("pkg.parity.parity_integrations.shutil.which", side_effect=only_spectacle), \
                 mock.patch("pkg.parity.parity_integrations.subprocess.run", side_effect=fake_run):
                capture_screenshot(str(dest))
            self.assertEqual(
                commands[0],
                ["spectacle", "-b", "-f", "-n", "-o", str(dest)],
            )


class BezelStagingTests(unittest.TestCase):
    """PP-173: a unique staging directory and no destructive pre-move delete."""

    def _zip(self, root, name="bezel.zip"):
        import io
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as package:
            package.writestr("bezels/bezel.png", b"good")
        buffer.seek(0)
        return buffer

    def test_staging_directories_are_unique_and_removed(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            seen = []
            real = __import__("archives").safe_zip_extract
            def spy(archive, target):
                seen.append(Path(target))
                return real(archive, target)
            with mock.patch("pkg.parity.parity_integrations.safe_zip_extract", side_effect=spy):
                first = download_bezel("NES", root, opener=lambda request, timeout=0: self._zip(root))
                second = download_bezel("SNES", root, opener=lambda request, timeout=0: self._zip(root))
            self.assertNotEqual(seen[0], seen[1])
            for target in seen:
                self.assertFalse(target.exists(), "staging dirs must be cleaned up")
            self.assertTrue(Path(first, "bezels", "bezel.png").is_file())
            self.assertTrue(Path(second, "bezels", "bezel.png").is_file())
            self.assertEqual(
                sorted(item.name for item in root.iterdir() if item.name.startswith(".")),
                [],
            )

    def test_extraction_destination_must_be_a_directory(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "NES").write_text("not a directory", encoding="utf-8")
            with self.assertRaises(ValueError):
                download_bezel("NES", root, opener=lambda request, timeout=0: self._zip(root))
            self.assertEqual((root / "NES").read_text(encoding="utf-8"), "not a directory")


if __name__ == "__main__":
    unittest.main()
