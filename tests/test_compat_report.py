#!/usr/bin/env python3
"""Compatibility report (plan W6-02): each section names its items with a disposition, deterministically.

The report is read-only. Two runs over the same data are equal, because it carries no timestamps.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from pkg.parity import parity_compat as compat  # noqa: E402


def write_archive(path: Path, declared_format):
    manifest = {} if declared_format is None else {"format": declared_format}
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("manifest.json", json.dumps(manifest))
        package.writestr("library.json", "{}")


class CompatReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = Path(self.tmp.name) / "app"
        (self.app / "static").mkdir(parents=True)
        (self.app / "static" / "app.css").write_text(":root { --brand: #000; --focus: #111; }", encoding="utf-8")
        self.data = Path(self.tmp.name) / "data"
        (self.data / "themes").mkdir(parents=True)
        (self.data / "backups").mkdir(parents=True)
        (self.data / "themes" / "custom.css").write_text(":root { --brand: #222; }", encoding="utf-8")
        state = {
            "schema_version": 7,
            "path_mode": "portable",
            "library_root": "/games",
            "settings": {"theme": "dark", "cloud_folder": "", "bogus_key": 1},
        }
        (self.data / "library.json").write_text(json.dumps(state), encoding="utf-8")

    def test_each_section_names_its_items_with_a_disposition(self):
        write_archive(self.data / "backups" / "v2.zip", 2)
        write_archive(self.data / "backups" / "v1.zip", None)
        report = compat.build_report(self.data, root=self.app)
        self.assertEqual(report["library"]["schema_version"], 7)
        self.assertEqual(report["library"]["path_mode"], "portable")
        self.assertEqual(report["themes"][0]["name"], "custom")
        self.assertEqual(report["themes"][0]["missing"], ["--focus"])
        dispositions = {row["name"]: row["disposition"] for row in report["backups"]}
        self.assertEqual(dispositions["v2.zip"], "2.0-only")
        self.assertEqual(dispositions["v1.zip"], "both")
        self.assertEqual(report["settings"]["unknown_keys"], ["bogus_key"])

    def test_two_runs_over_the_same_data_are_equal(self):
        write_archive(self.data / "backups" / "v2.zip", 2)
        self.assertEqual(compat.build_report(self.data, root=self.app), compat.build_report(self.data, root=self.app))

    def test_the_retired_api_surfaces_are_reported_the_same_way(self):
        for environment in ({"OPENBOX_ENABLE_V1_API": "1"}, {}):
            with mock.patch.dict(os.environ, environment, clear=True):
                report = compat.build_report(self.data, root=self.app)
                self.assertEqual(report["api"]["public_prefix"], "/api/v2")
                self.assertEqual(report["api"]["host_channel"], "/api/host")
                self.assertIn("/api/v1", report["api"]["retired"])

    def test_a_configured_sync_folder_is_reported_as_found_when_it_exists(self):
        state = json.loads((self.data / "library.json").read_text(encoding="utf-8"))
        state["settings"]["cloud_folder"] = str(self.data)
        (self.data / "library.json").write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(compat.build_report(self.data, root=self.app)["sync"], {"configured": True, "found": True})


class PluginSectionTests(CompatReportTests):
    def test_the_report_names_each_plugin_with_its_api_version_and_disposition(self):
        plugins = self.data / "plugins"
        plugins.mkdir()
        shutil.copytree(ROOT / "plugins" / "openbox.sample-v2", plugins / "openbox.sample-v2")
        report = compat.build_report(self.data, root=self.app)
        rows = {row["id"]: row for row in report["plugins"]}
        self.assertIn("openbox.sample-v2", rows)
        self.assertEqual(rows["openbox.sample-v2"]["api_version"], 2)
        self.assertEqual(rows["openbox.sample-v2"]["disposition"], "compatible")
        self.assertTrue(rows["openbox.sample-v2"]["valid"])


class HardeningTests(CompatReportTests):
    """PP-186: format shapes, refused archives, `~` expansion, missing stylesheet."""

    def test_a_boolean_format_is_not_a_valid_backup(self):
        with zipfile.ZipFile(self.data / "backups" / "bool.zip", "w") as package:
            package.writestr("manifest.json", json.dumps({"format": True}))
        report = compat.build_report(self.data, root=self.app)
        row = {item["name"]: item for item in report["backups"]}["bool.zip"]
        # `True == 1` in Python, so this used to be reported as restorable.
        self.assertEqual(row["disposition"], "refused")

    def test_readiness_flags_a_refused_format(self):
        write_archive(self.data / "backups" / "future.zip", 99)
        write_archive(self.data / "backups" / "v1.zip", 1)
        report = compat.build_report(self.data, root=self.app)
        items = compat.readiness_checks(self.data, root=self.app, report=report)
        backup_ids = {item["id"] for item in items if item["kind"] == "backup"}
        self.assertEqual(backup_ids, {"backup:future.zip"})

    def test_an_oversized_manifest_is_unreadable_not_fatal(self):
        big = json.dumps({"format": 1, "padding": "x" * (2 * 1024 * 1024)})
        with zipfile.ZipFile(self.data / "backups" / "bomb.zip", "w") as package:
            package.writestr("manifest.json", big)
        report = compat.build_report(self.data, root=self.app)
        row = {item["name"]: item for item in report["backups"]}["bomb.zip"]
        self.assertEqual(row["disposition"], "unreadable")

    def test_a_home_relative_sync_folder_is_expanded(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.data)}):
            state = json.loads((self.data / "library.json").read_text(encoding="utf-8"))
            state["settings"]["cloud_folder"] = "~"
            (self.data / "library.json").write_text(json.dumps(state), encoding="utf-8")
            self.assertEqual(
                compat.build_report(self.data, root=self.app)["sync"],
                {"configured": True, "found": True},
            )

    def test_a_missing_stylesheet_does_not_raise(self):
        (self.app / "static" / "app.css").unlink()
        report = compat.build_report(self.data, root=self.app)
        self.assertEqual(report["themes"][0]["missing"], [])


if __name__ == "__main__":
    unittest.main()
