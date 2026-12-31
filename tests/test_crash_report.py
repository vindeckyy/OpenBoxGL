"""Crash report packager tests."""

import json
import os
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))

import openbox_logging
from crash_report import (
    build_preview,
    build_report,
    disk_space_facts,
    install_channel,
    package_integrity_facts,
    recent_request_ids_from_log,
    system_facts,
    tokenize_home_paths,
)


class CrashReportTests(unittest.TestCase):
    def test_report_is_valid_json_with_sections(self):
        with tempfile.TemporaryDirectory() as directory:
            report = build_report(directory, include_log=False)
            payload = json.loads(report)
            self.assertEqual(payload["report"], "openbox-diagnostic")
            self.assertIn("system", payload)
            self.assertIn("version", payload)
            self.assertEqual(payload["diagnostic_log"], "")

    def test_preview_has_required_fields_without_home_paths(self):
        home = os.path.expanduser("~")
        with tempfile.TemporaryDirectory(dir=home) as directory:
            library = os.path.join(directory, "library.json")
            with open(library, "w", encoding="utf-8") as handle:
                json.dump({"schema_version": 6, "games": [{"name": "A"}, {"name": "B"}]}, handle)
            preview = build_preview(directory, recent_job_ids=["job-abc"], recent_request_ids=["req-123"])
            self.assertEqual(preview["report"], "openbox-diagnostic")
            for key in (
                "version",
                "install_channel",
                "architecture",
                "distro",
                "desktop_session",
                "native_host",
                "renderer_flags",
                "library_count",
                "schema_version",
                "disk_space",
                "package_integrity",
                "recent_job_ids",
                "recent_request_ids",
            ):
                self.assertIn(key, preview, msg=key)
            encoded = json.dumps(preview)
            self.assertNotIn(home, encoded)
            self.assertNotIn("/home/", encoded)

    def test_tokenize_home_paths_replaces_username_segments(self):
        home = os.path.expanduser("~")
        tokenized = tokenize_home_paths({"path": f"{home}/games/rom.iso"})
        self.assertNotIn("/home/", tokenized["path"])
        self.assertIn("~/", tokenized["path"])

    def test_build_preview_makes_no_network_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch("urllib.request.urlopen") as urlopen:
                build_preview(directory)
            urlopen.assert_not_called()

    def test_install_channel_and_package_integrity_branches(self):
        with mock.patch.dict(os.environ, {"FLATPAK_ID": "io.openbox.GameLauncher"}, clear=False):
            self.assertEqual(install_channel(), "flatpak")
        with mock.patch("crash_report.IS_MACOS", True), mock.patch("crash_report.os.name", "posix"):
            self.assertEqual(install_channel(), "macos")
        with tempfile.TemporaryDirectory() as directory:
            appimage = os.path.join(directory, "OpenBox.AppImage")
            with open(appimage, "w", encoding="utf-8") as handle:
                handle.write("appimage")
            with mock.patch.dict(os.environ, {"APPIMAGE": appimage}, clear=False):
                self.assertEqual(install_channel(), "appimage")
                self.assertEqual(package_integrity_facts()["reason"], "manifest_missing")
                manifest = os.path.join(directory, "sbom-manifest.json")
                with open(manifest, "w", encoding="utf-8") as handle:
                    handle.write("{not-json")
                self.assertEqual(package_integrity_facts()["status"], "failed")
                with open(manifest, "w", encoding="utf-8") as handle:
                    json.dump({"file_count": 3}, handle)
                self.assertEqual(package_integrity_facts()["file_count"], 3)

    def test_a_non_object_manifest_is_unreadable_not_a_crash(self):
        """PC-113: ``payload.get`` raised AttributeError when the JSON was a list."""
        with tempfile.TemporaryDirectory() as directory:
            appimage = os.path.join(directory, "OpenBox.AppImage")
            with open(appimage, "w", encoding="utf-8") as handle:
                handle.write("appimage")
            manifest = os.path.join(directory, "sbom-manifest.json")
            with mock.patch.dict(os.environ, {"APPIMAGE": appimage}, clear=False):
                for body in ("[1, 2, 3]", "\"manifest\"", "null"):
                    with self.subTest(body=body):
                        with open(manifest, "w", encoding="utf-8") as handle:
                            handle.write(body)
                        self.assertEqual(package_integrity_facts(), {"status": "failed", "reason": "manifest_unreadable"})

    def test_a_non_object_library_json_still_reports_its_bytes(self):
        """PC-113: a library.json holding a list raised AttributeError out of build_preview."""
        with tempfile.TemporaryDirectory() as directory:
            library = os.path.join(directory, "library.json")
            with open(library, "w", encoding="utf-8") as handle:
                handle.write("[{\"game_id\": \"g1\"}]")
            preview = build_preview(directory)
            self.assertEqual(preview["library_count"], 0)
            self.assertEqual(preview["schema_version"], 0)
            self.assertGreater(preview["system"]["library_bytes"], 0)
        with tempfile.TemporaryDirectory() as directory:
            with open(os.path.join(directory, "library.json"), "w", encoding="utf-8") as handle:
                json.dump({"games": "not-a-list", "schema_version": None}, handle)
            preview = build_preview(directory)
            self.assertEqual(preview["library_count"], 0)
            self.assertEqual(preview["schema_version"], 0)

    def test_disk_space_handles_os_error(self):
        with mock.patch("crash_report.shutil.disk_usage", side_effect=OSError("denied")):
            self.assertEqual(disk_space_facts("/tmp"), {"total_bytes": 0, "free_bytes": 0})

    def test_recent_request_ids_from_log(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = openbox_logging.diagnostic_log_path(directory)
            log_path.write_text(
                "HTTP GET /api/library started [aabbccdd]\nHTTP GET /api/jobs started [11223344]\n",
                encoding="utf-8",
            )
            self.assertEqual(recent_request_ids_from_log(directory), ["aabbccdd", "11223344"])

    def test_recent_request_ids_from_log_respects_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            lines = [f"HTTP GET /api/library started [{index:08x}]\n" for index in range(12)]
            openbox_logging.diagnostic_log_path(directory).write_text("".join(lines), encoding="utf-8")
            self.assertEqual(len(recent_request_ids_from_log(directory, limit=10)), 10)

    def test_log_section_is_redacted(self):
        with tempfile.TemporaryDirectory() as directory:
            logger = openbox_logging.configure_logging(directory)
            logger.warning("Credentials token=supersecret-value were rejected")
            report = build_report(directory, include_log=True)
            self.assertNotIn("supersecret-value", report)
            # Windows keeps the log handle open; close it so the temp
            # directory can be removed at the end of the test.
            for handler in list(logger.handlers):
                if getattr(handler, "_openbox_diagnostic", False):
                    handler.close()
                    logger.removeHandler(handler)

    def test_redact_covers_prefixed_keys_spaced_values_and_ra_query_keys(self):
        cases = {
            '{"gameyfin_password": "hunter2 secret"}': "hunter2",
            '{"obs_websocket_password": "pw with spaces"}': "with spaces",
            '{"ra_key": "abc123"}': "abc123",
            "ra_key=abc123": "abc123",
            "'password': 'two words'": "two words",
            "password = \"quoted secret\"": "quoted secret",
            "Authorization: Bearer abc.def": "abc.def",
            "https://retroachievements.org/API/API_GetUserProfile.php?u=me&y=SECRETKEY&z=1": "SECRETKEY",
        }
        for raw, secret in cases.items():
            cleaned = openbox_logging.redact(raw)
            self.assertNotIn(secret, cleaned, msg=raw)
            self.assertIn("<redacted>", cleaned, msg=raw)
        # A JSON body stays parseable after redaction.
        self.assertEqual(
            json.loads(openbox_logging.redact('{"ra_key": "abc123", "name": "kit"}')),
            {"ra_key": "<redacted>", "name": "kit"},
        )

    def test_log_file_is_owner_only(self):
        if os.name == "nt":
            self.skipTest("Windows has no POSIX mode bits to inspect")
        with tempfile.TemporaryDirectory() as directory:
            logger = openbox_logging.configure_logging(directory)
            try:
                logger.warning("Diagnostic logging permission check")
                path = openbox_logging.diagnostic_log_path(directory)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            finally:
                for handler in list(logger.handlers):
                    if getattr(handler, "_openbox_diagnostic", False):
                        handler.close()
                        logger.removeHandler(handler)

    def test_hand_written_log_lines_are_redacted_on_read(self):
        # Lines written before configure_logging ran (or by another producer)
        # never passed the redacting formatter; the reader must redact anyway.
        with tempfile.TemporaryDirectory() as directory:
            openbox_logging.diagnostic_log_path(directory).write_text(
                "boom token=plaintext-secret ra_key=ra-secret\n", encoding="utf-8"
            )
            report = build_report(directory, include_log=True)
            self.assertNotIn("plaintext-secret", report)
            self.assertNotIn("ra-secret", report)

    def test_retroachievements_errors_do_not_carry_the_api_key(self):
        import io
        from urllib.error import HTTPError

        import retroachievements

        def failing(request, timeout=0):
            raise HTTPError(
                "https://retroachievements.org/API/API_GetUserProfile.php?y=RAKEY",
                500,
                "boom",
                {},
                io.BytesIO(b""),
            )

        with self.assertRaises(ValueError) as caught:
            retroachievements.api_get("API_GetUserProfile.php", {}, {"api_key": "RAKEY"}, opener=failing)
        self.assertNotIn("RAKEY", str(caught.exception))
        # 401/403 still reads as a credential rejection.
        def rejected(request, timeout=0):
            raise HTTPError(
                "https://retroachievements.org/API/x?y=RAKEY", 401, "no", {}, io.BytesIO(b"")
            )

        with self.assertRaises(ValueError) as caught:
            retroachievements.api_get("x", {}, {"api_key": "RAKEY"}, opener=rejected)
        self.assertIn("rejected those credentials", str(caught.exception))

    def test_missing_library_is_not_fatal(self):
        with tempfile.TemporaryDirectory() as directory:
            payload = json.loads(build_report(directory, include_log=False))
            self.assertEqual(payload["system"]["library_bytes"], 0)

    def test_tokenize_home_paths_covers_escaped_windows_and_macos_paths(self):
        cases = {
            "C:\\Users\\bob\\rom.iso": "bob",
            "'C:\\\\Users\\\\carol\\\\rom.iso'": "carol",
            "WindowsPath('C:/Users/dave/rom.iso')": "dave",
            "/Users/erin/Library/rom.iso": "erin",
        }
        for raw, name in cases.items():
            self.assertNotIn(name, tokenize_home_paths(raw), msg=raw)

    def test_tokenize_home_paths_keeps_segment_boundaries(self):
        with mock.patch("crash_report.os.path.expanduser", return_value="/home/al"):
            self.assertEqual(tokenize_home_paths("/home/al/x and /home/alice/y"), "~/x and ~/y")
        with mock.patch("crash_report.os.path.expanduser", return_value="/"):
            self.assertEqual(tokenize_home_paths("/usr/lib/x"), "/usr/lib/x")

    def test_system_facts_shape(self):
        facts = system_facts()
        for key in ("python", "platform", "machine", "version"):
            self.assertIn(key, facts)


if __name__ == "__main__":
    unittest.main()
