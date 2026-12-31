#!/usr/bin/env python3
"""Metadata database verification tests (P8.5)."""

import hashlib
import io
import sys
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import metadata


@contextmanager
def _temp_dir():
    """TemporaryDirectory that drops cached SQLite handles before cleanup."""
    with TemporaryDirectory() as folder:
        try:
            yield Path(folder)
        finally:
            metadata.close_db_connections()


def _package_bytes(title="Verified Game"):
    xml = f"""<LaunchBox>
      <Game><DatabaseID>7</DatabaseID><Name>{title}</Name><Platform>NES</Platform></Game>
    </LaunchBox>"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("Metadata.xml", xml)
    return buffer.getvalue()


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class SyncVerificationTests(unittest.TestCase):
    def test_pinned_checksum_accepts_and_reports_phases(self):
        payload = _package_bytes()
        digest = hashlib.sha256(payload).hexdigest()

        def opener(request, timeout=0):
            return Response(payload)

        with _temp_dir() as folder, \
             mock.patch.object(metadata, "DATABASE_SHA256", digest):
            destination = Path(folder) / "metadata.db"
            phases = []
            metadata.sync_database(destination, opener=opener, progress=phases.append)
            self.assertTrue(destination.is_file())
            self.assertEqual(metadata.search_games(destination, "Verified Game", "NES")[0]["database_id"], 7)
            names = [event["phase"] for event in phases]
            self.assertIn("download", names)
            self.assertIn("verify", names)
            self.assertIn("build", names)
            self.assertTrue(any(event["bytes"] > 0 for event in phases if event["phase"] == "download"))
            self.assertTrue(any(event["phase"] == "verify" and event["total"] > 0 for event in phases))

    def test_mismatch_retries_and_raises_without_leaking_temp(self):
        payload = _package_bytes()
        calls = []
        sleeps = []

        def opener(request, timeout=0):
            calls.append(request.full_url)
            return Response(payload)

        with _temp_dir() as folder, \
             mock.patch.object(metadata, "DATABASE_SHA256", "0" * 64):
            destination = Path(folder) / "metadata.db"
            with self.assertRaises(ValueError) as caught:
                metadata.sync_database(destination, opener=opener, sleep=sleeps.append)
            self.assertIn("checksum mismatch", str(caught.exception))
            self.assertEqual(len(calls), 3)
            self.assertEqual(sleeps, [2, 8])
            self.assertFalse(destination.exists())
            self.assertEqual(list(Path(folder).glob("*.zip")), [])

    def test_recorded_digest_is_informational_and_tracks_the_feed(self):
        """RH-163: the recorded digest records the last sync, it does not pin it.

        ``DATABASE_URL`` is a rolling archive rebuilt upstream daily, so
        enforcing a trust-on-first-use digest failed every later sync forever.
        Only an explicit ``DATABASE_SHA256`` pin may gate a build.
        """
        payload = _package_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        rebuilt = _package_bytes("Rebuilt Game")

        def good_opener(request, timeout=0):
            return Response(payload)

        with _temp_dir() as folder, \
             mock.patch.object(metadata, "DATABASE_SHA256", ""):
            destination = Path(folder) / "metadata.db"
            checksum = Path(folder) / metadata.METADATA_SHA_FILE
            metadata.sync_database(destination, opener=good_opener, checksum_path=checksum)
            self.assertEqual(checksum.read_text(encoding="utf-8").strip(), digest)

            def rebuilt_opener(request, timeout=0):
                return Response(rebuilt)

            # A rebuilt upstream archive must sync, not fail on the old digest.
            metadata.sync_database(
                destination, opener=rebuilt_opener, sleep=lambda _seconds: None, checksum_path=checksum,
            )
            self.assertTrue(destination.is_file())
            self.assertEqual(
                checksum.read_text(encoding="utf-8").strip(),
                hashlib.sha256(rebuilt).hexdigest(),
            )
            self.assertEqual(
                metadata.search_games(destination, "Rebuilt Game", "NES")[0]["database_id"], 7,
            )

    def test_offline_error_is_clean(self):
        from urllib.error import URLError

        def opener(request, timeout=0):
            raise URLError("Name or service not known")

        with _temp_dir() as folder:
            with self.assertRaises(ValueError) as caught:
                metadata.sync_database(Path(folder) / "metadata.db", opener=opener)
            self.assertIn("connection", str(caught.exception).casefold())

    def test_progress_callback_failure_is_ignored(self):
        payload = _package_bytes()

        def opener(request, timeout=0):
            return Response(payload)

        def broken(_event):
            raise RuntimeError("ui gone")

        with _temp_dir() as folder, \
             mock.patch.object(metadata, "DATABASE_SHA256", hashlib.sha256(payload).hexdigest()):
            destination = Path(folder) / "metadata.db"
            metadata.sync_database(destination, opener=opener, progress=broken)
            self.assertTrue(destination.is_file())


class SyncGuardAndResetTests(unittest.TestCase):
    """PC-61: the hashing opener still goes through the SSRF guard, and a
    stale trust-on-first-use digest has a recovery path."""

    def test_the_default_opener_is_still_guarded(self):
        # Wrapping urlopen for hashing made download_file skip its guard
        # (use_guard is `opener is urlopen`), so the database fetch could be
        # redirected anywhere.
        payload = _package_bytes()
        calls = []

        def guarded(request, timeout=0, **kwargs):
            calls.append((request.full_url, kwargs))
            return Response(payload)

        with _temp_dir() as folder, \
             mock.patch.object(metadata, "DATABASE_SHA256", hashlib.sha256(payload).hexdigest()), \
             mock.patch.object(metadata, "guarded_urlopen", side_effect=guarded) as guard:
            destination = Path(folder) / "metadata.db"
            metadata.sync_database(destination)  # default opener == urlopen
            self.assertTrue(destination.is_file())
        self.assertTrue(guard.called, "the default opener must go through guarded_urlopen")
        self.assertEqual(calls[0][0], metadata.DATABASE_URL)
        self.assertIs(calls[0][1].get("https_only"), True)

    def test_a_recorded_digest_can_be_forgotten(self):
        payload = _package_bytes()
        rebuilt = _package_bytes("Rebuilt Game")
        recorded = hashlib.sha256(payload).hexdigest()

        def opener(request, timeout=0):
            return Response(rebuilt)

        with _temp_dir() as folder, mock.patch.object(metadata, "DATABASE_SHA256", ""):
            destination = Path(folder) / "metadata.db"
            checksum = Path(folder) / metadata.METADATA_SHA_FILE
            checksum.write_text(recorded + "\n", encoding="utf-8")
            # A stale recorded digest no longer blocks the sync (RH-163); it is
            # simply replaced with the digest of what was actually downloaded.
            metadata.sync_database(destination, opener=opener, sleep=lambda _seconds: None, checksum_path=checksum)
            self.assertTrue(destination.is_file())
            self.assertEqual(
                checksum.read_text(encoding="utf-8").strip(),
                hashlib.sha256(rebuilt).hexdigest(),
            )
            # The explicit reset still clears the bookkeeping.
            self.assertTrue(metadata.reset_metadata_checksum(destination, checksum_path=checksum))
            self.assertFalse(checksum.exists())

    def test_a_pinned_digest_is_never_forgotten(self):
        with _temp_dir() as folder, mock.patch.object(metadata, "DATABASE_SHA256", "1" * 64):
            destination = Path(folder) / "metadata.db"
            checksum = Path(folder) / metadata.METADATA_SHA_FILE
            checksum.write_text("2" * 64 + "\n", encoding="utf-8")
            self.assertFalse(metadata.reset_metadata_checksum(destination, checksum_path=checksum))
            self.assertTrue(checksum.is_file(), "a build-pinned digest must survive a reset request")
            self.assertFalse(metadata.reset_metadata_checksum(destination, checksum_path=Path(folder) / "missing"))

    def test_reset_requires_a_destination_or_a_checksum_path(self):
        with self.assertRaises(ValueError):
            metadata.reset_metadata_checksum()


if __name__ == "__main__":
    unittest.main()
