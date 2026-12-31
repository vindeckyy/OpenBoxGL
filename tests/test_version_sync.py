#!/usr/bin/env python3
"""Tests for scripts/check_version_sync.py (IN-35, IN-37)."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from scripts import check_version_sync as cvs  # noqa: E402


class LocaleHardcodedVersionTests(unittest.TestCase):
    """IN-35: the locale guard only recognised `OpenBox 1.<n>`."""

    def test_current_and_unknown_versions_are_flagged(self):
        # The regression the audit found: a translator hardcodes the live
        # version (or any future one) instead of the {version} template.
        self.assertEqual(
            cvs.hardcoded_locale_versions('{"whatsNew.title": "What is new in OpenBox 3.2"}'),
            ["3.2"],
        )
        self.assertEqual(
            cvs.hardcoded_locale_versions('{"about.version": "OpenBox 4.0"}'),
            ["4.0"],
        )
        self.assertEqual(
            cvs.hardcoded_locale_versions('{"banner": "OpenBox 1.11 is here"}'),
            ["1.11"],
        )

    def test_every_offending_version_is_reported_once(self):
        content = '{"a": "OpenBox 3.2", "b": "OpenBox 3.2", "c": "OpenBox 5.1"}'
        self.assertEqual(cvs.hardcoded_locale_versions(content), ["3.2", "5.1"])

    def test_the_template_and_historical_prose_pass(self):
        self.assertEqual(cvs.hardcoded_locale_versions('{"title": "What is new in OpenBox {version}"}'), [])
        # Migration prose names older releases on purpose ("OpenBox 2.1 serves
        # /api/v2 only"); a live-version claim is what the guard hunts.
        for historical in sorted(cvs.LOCALE_HISTORICAL_VERSIONS):
            with self.subTest(version=historical):
                self.assertEqual(
                    cvs.hardcoded_locale_versions(f'{{"note": "OpenBox {historical} did this"}}'),
                    [],
                )

    def test_the_shipped_locales_carry_no_hardcoded_release_number(self):
        locales = sorted((ROOT / "locales").glob("*.json"))
        self.assertTrue(locales, "no locale files found")
        for locale_path in locales:
            with self.subTest(locale=locale_path.name):
                self.assertEqual(
                    cvs.hardcoded_locale_versions(locale_path.read_text(encoding="utf-8")), [],
                    f"{locale_path.name} hardcodes a release number instead of using {{version}}",
                )


class NativeHostVersionTests(unittest.TestCase):
    """IN-37: both hosts shipped `NATIVE_HOST_VERSION "1.13.1"` at 3.2.x."""

    def test_every_native_host_tracks_the_declared_version(self):
        declared = cvs.runtime_version()
        self.assertTrue(declared, "app/updates.py has no VERSION literal")
        for name in cvs.NATIVE_HOSTS:
            with self.subTest(host=name):
                self.assertEqual(cvs.native_host_version(name), declared)

    def test_the_stale_1_13_1_literal_is_gone(self):
        for name in cvs.NATIVE_HOSTS:
            with self.subTest(host=name):
                source = (ROOT / name).read_text(encoding="utf-8")
                self.assertNotIn('NATIVE_HOST_VERSION "1.13.1"', source)

    def test_a_missing_host_or_literal_reports_none(self):
        self.assertIsNone(cvs.native_host_version("native/does_not_exist.m"))


class VersionSyncGateTests(unittest.TestCase):
    def test_the_gate_passes_on_the_shipped_tree(self):
        self.assertEqual(cvs.main(), 0)


if __name__ == "__main__":
    unittest.main()
