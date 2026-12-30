#!/usr/bin/env python3
"""FE-20: `GET /api/v2/bigbox/music` streams the library background track.

Big Box used to assign `settings.library_music` -- a path on the *server's*
filesystem -- straight to `Audio.src`, so the page requested e.g.
`/home/me/theme.mp3` from its own origin and every playback was a 404. The route
serves the approved file instead, with the same approval and extension rules as
the startup video.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

import webapp_state  # noqa: E402
from api_errors import MediaNotFound  # noqa: E402
from handlers.data import AUDIO_SUFFIXES, DataHandlers  # noqa: E402


class BigBoxMusicRouteTests(unittest.TestCase):
    def setUp(self):
        webapp_state.bump_media_epoch()
        self.tempdir = tempfile.TemporaryDirectory()
        self.data_path = Path(self.tempdir.name) / "library.json"
        self.data_patch = mock.patch.object(webapp_state, "DATA", self.data_path)
        self.data_patch.start()
        self.env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self.env_patch.start()
        os.environ.pop("OPENBOX_MEDIA_ROOTS", None)
        self.media = self.data_path.parent / "media"
        self.media.mkdir(parents=True, exist_ok=True)
        self.handler = object.__new__(DataHandlers)
        self.handler.send_file = mock.Mock()

    def tearDown(self):
        self.env_patch.stop()
        self.data_patch.stop()
        self.tempdir.cleanup()
        webapp_state.bump_media_epoch()

    def _serve(self, settings):
        with mock.patch("handlers.data.load_state_view", return_value={"settings": settings}):
            self.handler._api_get_api_bigbox_music(None)

    def test_route_is_registered(self):
        from routes import GET_TABLE

        self.assertEqual(GET_TABLE.get("/api/bigbox/music"), "_api_get_api_bigbox_music")

    def test_serves_the_approved_track(self):
        track = self.media / "theme.mp3"
        track.write_bytes(b"ID3")
        self._serve({"library_music": str(track)})
        self.handler.send_file.assert_called_once()
        args, kwargs = self.handler.send_file.call_args
        self.assertEqual(args[0], 200)
        self.assertEqual(Path(args[1]), track.resolve())
        self.assertTrue(kwargs["content_type"].startswith("audio/"))

    def test_missing_or_unset_track_is_a_not_found(self):
        for settings in ({}, {"library_music": ""}, {"library_music": str(self.media / "gone.mp3")}):
            self.handler.send_file.reset_mock()
            with self.assertRaises(MediaNotFound):
                self._serve(settings)
            self.handler.send_file.assert_not_called()

    def test_unapproved_root_is_refused(self):
        outside = Path(self.tempdir.name) / "outside.mp3"
        outside.write_bytes(b"ID3")
        with self.assertRaises(MediaNotFound):
            self._serve({"library_music": str(outside)})
        self.handler.send_file.assert_not_called()

    def test_non_audio_suffix_is_refused(self):
        not_audio = self.media / "theme.mp4"
        not_audio.write_bytes(b"video")
        with self.assertRaises(MediaNotFound):
            self._serve({"library_music": str(not_audio)})
        self.handler.send_file.assert_not_called()

    def test_audio_allowlist_matches_the_frontend_token(self):
        source = (ROOT / "static" / "bigbox.js").read_text(encoding="utf-8")
        self.assertIn("/api/v2/bigbox/music?token=", source)
        self.assertIn(".mp3", AUDIO_SUFFIXES)
        self.assertIn(".ogg", AUDIO_SUFFIXES)


if __name__ == "__main__":
    unittest.main()
