"""Backup restore safety: symlink targets, expansion caps, and normalized paths.

PP-30, PP-31, and PP-32 all live in the restore path: a symlink inside the restore
root redirected a write, a crafted archive could expand without a cap because the
ZIP central directory lies about sizes, and ``plugins/./plugins-state.json`` walked
past the JSON check and the secret-preservation merge.
"""

import hashlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from pkg.parity import parity_backup as backup  # noqa: E402


def _write_archive(path, members, items=("media",), manifest_extra=None):
    """Write a format-1 archive (no hashes) holding ``members``."""
    manifest = {"items": list(items), "created": "2024-01-01T00:00:00+00:00"}
    manifest.update(manifest_extra or {})
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("manifest.json", json.dumps(manifest))
        for name, data in members.items():
            package.writestr(name, data)
    return path


class RestoreSymlinkTargetTests(unittest.TestCase):
    """PP-30: ``resolve()`` dereferences links, so the check never fired."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "data"
        self.root.mkdir()
        self.addCleanup(self._tmp.cleanup)

    def test_a_file_symlink_does_not_redirect_a_restore(self):
        media = self.root / "media"
        media.mkdir()
        important = media / "important.png"
        important.write_bytes(b"keep me")
        (media / "cover.png").symlink_to(important)

        archive = _write_archive(self.base / "backup.zip", {"media/cover.png": b"replacement"})

        with self.assertRaises(ValueError) as ctx:
            backup.restore_backup(archive, self.root, force=True)
        self.assertIn("symlink", str(ctx.exception))
        self.assertEqual(b"keep me", important.read_bytes(), "the link target was clobbered")

    def test_a_directory_symlink_does_not_redirect_a_restore(self):
        media = self.root / "media"
        (media / "other").mkdir(parents=True)
        (media / "sub").symlink_to(media / "other")

        archive = _write_archive(self.base / "backup.zip", {"media/sub/game.png": b"payload"})

        with self.assertRaises(ValueError) as ctx:
            backup.restore_backup(archive, self.root, force=True)
        self.assertIn("symlink", str(ctx.exception))
        self.assertFalse((media / "other" / "game.png").exists(), "the write followed the link")

    def test_a_plain_path_still_restores(self):
        archive = _write_archive(self.base / "backup.zip", {"media/covers/cover.png": b"bytes"})
        backup.restore_backup(archive, self.root, force=True)
        self.assertEqual(b"bytes", (self.root / "media" / "covers" / "cover.png").read_bytes())

    def test_the_target_walk_checks_components_as_spelled(self):
        target = backup._restore_target(self.root, "media/sub/game.png")
        self.assertEqual(self.root / "media" / "sub" / "game.png", target)


class ArchiveExpansionTests(unittest.TestCase):
    """PP-31: caps must count bytes actually decompressed, not declared sizes."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "data"
        self.root.mkdir()
        self.addCleanup(self._tmp.cleanup)

    def test_a_member_larger_than_its_json_cap_is_refused(self):
        # Valid JSON, far larger than any manifest needs: the old read() loaded
        # the whole thing into memory before parsing it.
        oversized = json.dumps({"items": ["media"], "pad": "a" * (backup.MAX_BACKUP_JSON_BYTES + 1)})
        archive = self.base / "big.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as package:
            package.writestr("manifest.json", oversized)

        with self.assertRaises(ValueError) as ctx:
            backup.restore_backup(archive, self.root, force=True)
        self.assertIn("larger than the allowed size", str(ctx.exception))
        self.assertFalse((self.root / "media").exists())

    def test_the_limited_reader_stops_at_the_cap(self):
        archive = self.base / "member.zip"
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("library.json", b"x" * 4096)
        with zipfile.ZipFile(archive) as package:
            with self.assertRaises(ValueError):
                backup._read_zip_limited(package, "library.json", 1024)
            self.assertEqual(4096, len(backup._read_zip_limited(package, "library.json", 4096)))

    def test_verification_counts_the_stream_not_the_header(self):
        class _LyingPackage:
            """A package whose central directory understates a member's size."""

            def __init__(self, name, payload, declared):
                self._name = name
                self._payload = payload
                self._declared = declared
                self._info = type("Info", (), {"file_size": declared})()

            def namelist(self):
                return ["manifest.json", self._name]

            def getinfo(self, name):
                return self._info

            def open(self, name):
                return io.BytesIO(self._payload)

        payload = b"y" * 20
        manifest = {
            "format": 2,
            "files": [{"name": "library.json", "size": 10, "sha256": hashlib.sha256(payload).hexdigest()}],
        }
        with self.assertRaises(ValueError) as ctx:
            backup._verify_manifest_files(_LyingPackage("library.json", payload, 10), manifest)
        self.assertIn("size check", str(ctx.exception))

    def test_the_diff_validates_entries_before_reading(self):
        # A member with a "." component is refused instead of being parsed.
        archive = _write_archive(self.base / "backup.zip", {"./library.json": json.dumps({"games": []})})
        with self.assertRaises(ValueError) as ctx:
            backup.diff_manifests({"games": []}, archive)
        self.assertIn("unsafe path", str(ctx.exception))


class ArchiveEntryNameTests(unittest.TestCase):
    """PP-32: names that normalize to a different path must never be restored."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "data"
        self.root.mkdir()
        self.addCleanup(self._tmp.cleanup)

    def test_a_dot_component_is_refused(self):
        archive = _write_archive(
            self.base / "backup.zip",
            {"plugins/./plugins-state.json": json.dumps({"password": "archive-value"})},
            items=("plugins",),
        )
        with self.assertRaises(ValueError) as ctx:
            backup.restore_backup(archive, self.root, force=True)
        self.assertIn("unsafe path", str(ctx.exception))
        self.assertFalse((self.root / "plugins" / "plugins-state.json").exists())

    def test_a_backslash_member_is_refused(self):
        # Verify the guard directly on every platform (CPython's ZipFile
        # normalizes `os.sep` to `/` on Windows when reading zip headers).
        info = zipfile.ZipInfo("media/cover.png")
        info.filename = "media\\cover.png"

        class _FakeZip:
            def infolist(self):
                return [info]

        with self.assertRaises(ValueError) as ctx:
            backup._validate_backup_entries(_FakeZip())
        self.assertIn("unsafe path", str(ctx.exception))
        if sys.platform != "win32":
            archive = _write_archive(self.base / "backup.zip", {"media\\cover.png": b"bytes"})
            with self.assertRaises(ValueError) as ctx:
                backup.restore_backup(archive, self.root, force=True)
            self.assertIn("unsafe path", str(ctx.exception))

    def test_a_drive_relative_member_is_refused(self):
        archive = _write_archive(self.base / "backup.zip", {"C:evil.yaml": b"bytes"}, items=("settings",))
        with self.assertRaises(ValueError) as ctx:
            backup.restore_backup(archive, self.root, force=True)
        self.assertIn("unsafe path", str(ctx.exception))

    def test_the_plugin_state_path_is_compared_normalized(self):
        target_root = self.root / "plugins"
        target_root.mkdir()
        target = backup._restore_target(target_root, "./plugins-state.json")
        self.assertEqual("plugins-state.json", backup._archive_relative(target_root, target))

    def test_the_plugin_state_is_still_validated_as_json(self):
        # The merge/validation branch runs for the plain name: invalid JSON is
        # refused instead of being copied over the local plugin state.
        plugins = self.root / "plugins"
        plugins.mkdir()
        (plugins / "plugins-state.json").write_text(json.dumps({"settings": {}}), encoding="utf-8")
        archive = _write_archive(
            self.base / "backup.zip",
            {"plugins/plugins-state.json": "not json"},
            items=("plugins",),
        )

        with self.assertRaises(ValueError) as ctx:
            backup.restore_backup(archive, self.root, force=True)
        self.assertIn("plugin state is invalid", str(ctx.exception))
        self.assertEqual({"settings": {}}, json.loads((plugins / "plugins-state.json").read_text(encoding="utf-8")))


class RestoreMergeAndStampTests(unittest.TestCase):
    """PP-140: the merge was discarded, an unreadable member escaped as OSError,
    and the manifest's `created` stamp was naive local time."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "data"
        self.root.mkdir()
        (self.root / "library.json").write_text(
            json.dumps({"games": [], "settings": {"locale": "en"}}), encoding="utf-8"
        )
        self.addCleanup(self._tmp.cleanup)

    def test_a_non_redacted_restore_keeps_the_archived_settings_merge(self):
        archive = _write_archive(
            self.base / "backup.zip",
            {
                "library.json": json.dumps({"games": [], "settings": {"locale": "en"}}),
                "settings.json": json.dumps({"locale": "fr"}),
            },
            items=("library", "settings"),
            manifest_extra={"redacted_secrets": False},
        )
        backup.restore_backup(archive, self.root, force=True)
        restored = json.loads((self.root / "library.json").read_text(encoding="utf-8"))
        # The raw member would have carried `en`: the settings.json merge was
        # computed and then thrown away by copying the member instead.
        self.assertEqual(restored["settings"]["locale"], "fr")

    def test_a_non_redacted_restore_keeps_the_state_defaults(self):
        archive = _write_archive(
            self.base / "backup.zip",
            {"library.json": json.dumps({"games": []})},
            items=("library",),
            manifest_extra={"redacted_secrets": False},
        )
        backup.restore_backup(archive, self.root, force=True)
        restored = json.loads((self.root / "library.json").read_text(encoding="utf-8"))
        self.assertEqual(set(restored), set(backup.default_state()))

    def test_an_undecodable_settings_member_is_a_bad_request_not_a_crash(self):
        archive = self.base / "backup.zip"
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr(
                "manifest.json",
                json.dumps({"items": ["settings"], "created": "2024-01-01T00:00:00+00:00"}),
            )
            package.writestr("settings.json", b"\xff\xfe{}")
        with self.assertRaises(ValueError) as ctx:
            backup.restore_backup(archive, self.root, force=True)
        self.assertIn("settings are invalid", str(ctx.exception))

    def test_the_created_stamp_is_utc_with_an_offset(self):
        archive = backup.create_backup(self.root, {"games": []}, ["library"], keep=0)
        manifest = backup._load_backup_manifest(zipfile.ZipFile(archive))
        created = manifest["created"]
        self.assertRegex(created, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$")
        # A naive stamp made the age check compare local against UTC.
        self.assertIsNotNone(backup.datetime.fromisoformat(created).tzinfo)


if __name__ == "__main__":
    unittest.main()
