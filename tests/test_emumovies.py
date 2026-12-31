#!/usr/bin/env python3
"""EmuMovies provider tests (P8.3)."""

import email.message
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pkg" / "parity"))


from urllib.error import HTTPError

from pkg.parity.parity_emumovies import (
    KIND_MAP,
    _COMPAT_ALIASES,
    destination_for,
    download,
    download_emumovies_media,
    extension_for,
    reset_rate_limit,
    search,
)

CREDENTIALS = {"username": "user", "password": "pass"}


class Response(io.BytesIO):
    def __init__(self, body=b"", status=200, content_type="image/png"):
        super().__init__(body)
        self.status = status
        self.headers = email.message.Message()
        self.headers["Content-Type"] = content_type

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class EmuMoviesTests(unittest.TestCase):
    def setUp(self):
        reset_rate_limit()

    def tearDown(self):
        reset_rate_limit()

    def test_kind_map(self):
        self.assertEqual(KIND_MAP["screenshots"], "snap")
        self.assertEqual(KIND_MAP["video_snap"], "video")
        self.assertEqual(KIND_MAP["video_theme"], "video")
        self.assertEqual(KIND_MAP["music"], "music")
        self.assertEqual(KIND_MAP["cart_front"], "cart")
        self.assertEqual(KIND_MAP["cart_back"], "cartback")
        self.assertEqual(KIND_MAP["disc"], "disc")
        self.assertEqual(KIND_MAP["clear_logo"], "logo")

    def test_candidate_carries_game_metadata(self):
        def opener(request, timeout=0):
            return Response(content_type="image/png")

        candidate = search(
            {
                "name": "Game", "platform": "SNES", "publisher": "Publisher",
                "developer": "Developer", "genre": "RPG", "max_players": 2,
                "year": "1994", "region": "USA",
            },
            "cart_front",
            CREDENTIALS,
            opener=opener,
            sleep=lambda _seconds: None,
            clock=lambda: 0.0,
        )
        self.assertEqual(candidate["endpoint_kind"], "cart")
        self.assertEqual(candidate["publisher"], "Publisher")
        self.assertEqual(candidate["developer"], "Developer")
        self.assertEqual(candidate["genre"], "RPG")
        self.assertEqual(candidate["players"], "2")
        self.assertEqual(candidate["release_year"], "1994")
        self.assertEqual(candidate["region"], "USA")

    def test_search_reads_no_body_on_success(self):
        """The media endpoint answers with the asset; headers must suffice."""
        reads = []

        class CountingResponse(Response):
            def read(self, *args, **kwargs):
                reads.append(args)
                return super().read(*args, **kwargs)

        candidate = search(
            {"name": "Game", "platform": "SNES"}, "cover", CREDENTIALS,
            opener=lambda request, timeout=0: CountingResponse(content_type="image/png"),
            sleep=lambda _seconds: None, clock=lambda: 0.0,
        )
        self.assertEqual(candidate["content_type"], "image/png")
        self.assertEqual(reads, [])

    def test_4xx_excerpt_read_is_bounded(self):
        reads = []

        class CountingResponse(Response):
            def read(self, *args, **kwargs):
                reads.append(args)
                return super().read(*args, **kwargs)

        with self.assertRaises(ValueError):
            search(
                {"name": "Game", "platform": "SNES"}, "cover", CREDENTIALS,
                opener=lambda request, timeout=0: CountingResponse(b"nope", status=404),
                sleep=lambda _seconds: None, clock=lambda: 0.0,
            )
        self.assertEqual(reads, [(300,)])

    def test_4xx_is_permanent_without_retry(self):
        calls = []

        def opener(request, timeout=0):
            calls.append(request.full_url)
            return Response(b"nope", status=404)

        sleeps = []
        with self.assertRaises(ValueError) as caught:
            search({"name": "Game", "platform": "SNES"}, "cover", CREDENTIALS,
                   opener=opener, sleep=sleeps.append, clock=lambda: 0.0)
        self.assertIn("404", str(caught.exception))
        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])

    def test_5xx_retries_twice_then_recovers(self):
        calls = []

        def opener(request, timeout=0):
            calls.append(request.full_url)
            if len(calls) < 3:
                return Response(status=503)
            return Response(content_type="image/png")

        sleeps = []
        candidate = search({"name": "Game", "platform": "SNES"}, "cover", CREDENTIALS,
                           opener=opener, sleep=sleeps.append, clock=lambda: 0.0)
        self.assertEqual(len(calls), 3)
        self.assertIn(2, sleeps)
        self.assertIn(8, sleeps)
        self.assertEqual(candidate["kind"], "cover")
        self.assertEqual(candidate["content_type"], "image/png")

    def test_5xx_exhausts_and_raises(self):
        calls = []

        def opener(request, timeout=0):
            calls.append(1)
            return Response(status=500)

        with self.assertRaises(ValueError):
            search({"name": "Game"}, "cover", CREDENTIALS,
                   opener=opener, sleep=lambda _seconds: None, clock=lambda: 0.0)
        self.assertEqual(len(calls), 3)

    def test_rate_limit_one_request_per_second(self):
        clock = [100.0]
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        def opener(request, timeout=0):
            return Response(content_type="image/png")

        search({"name": "One"}, "cover", CREDENTIALS, opener=opener, sleep=sleep, clock=lambda: clock[0])
        search({"name": "Two"}, "cover", CREDENTIALS, opener=opener, sleep=sleep, clock=lambda: clock[0])
        self.assertTrue(any(abs(value - 1.0) < 1e-6 for value in sleeps), sleeps)

    def test_extension_from_content_type(self):
        self.assertEqual(extension_for("image/png", "x", "cover"), ".png")
        self.assertEqual(extension_for("video/webm", "x", "video_snap"), ".webm")
        self.assertEqual(extension_for("audio/ogg", "x", "music"), ".ogg")
        self.assertEqual(extension_for("application/pdf", "x", "manual"), ".pdf")
        self.assertEqual(extension_for("", "https://x/a.mp4", "video_snap"), ".mp4")
        self.assertEqual(extension_for("", "", "cover"), ".jpg")

    def test_destination_is_contained_and_slugged(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            candidate = {
                "kind": "cover",
                "platform": "../../etc",
                "name": "../Game: Deluxe",
                "content_type": "image/png",
                "url": "https://api.emumovies.com/v1/media/box?x=1",
            }
            destination = destination_for(candidate, root)
            resolved_root = root.resolve()
            self.assertEqual(destination.resolve().parent.parent.parent, resolved_root / "emumovies")
            self.assertNotIn("..", destination.parts)
            self.assertTrue(str(destination).endswith("cover.png"))

    def test_download_uses_shared_downloader_and_extension(self):
        captured = {}

        def fake_download(url, destination, **kwargs):
            captured["url"] = url
            captured["destination"] = Path(destination)
            captured["kwargs"] = kwargs
            Path(destination).parent.mkdir(parents=True, exist_ok=True)
            Path(destination).write_bytes(b"data")
            return destination

        candidate = {
            "kind": "video_snap",
            "platform": "SNES",
            "name": "Game",
            "content_type": "video/mp4",
            "url": "https://api.emumovies.com/v1/media/video?x=1",
            "headers": {"Authorization": "Basic dXNlcjpwYXNz"},
        }
        with tempfile.TemporaryDirectory() as folder, \
             mock.patch("pkg.parity.parity_emumovies.download_file", side_effect=fake_download):
            result = download(candidate, folder)
            self.assertEqual(Path(result), captured["destination"])
            self.assertTrue(result.endswith("video_snap.mp4"))
            self.assertEqual(captured["kwargs"]["expected_types"], ("video/",))
            self.assertEqual(captured["kwargs"]["max_bytes"], 512 * 1024 * 1024)
            self.assertEqual(captured["kwargs"]["headers"]["Authorization"], "Basic dXNlcjpwYXNz")

    def test_download_rejects_http_urls(self):
        candidate = {
            "kind": "cover",
            "platform": "SNES",
            "name": "Game",
            "url": "http://api.emumovies.com/v1/media/box",
        }
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ValueError):
                download(candidate, folder)

    def test_compatibility_entry_accepts_route_media_types(self):
        candidate = {"kind": "screenshots", "url": "https://x/y.png", "content_type": "image/png"}
        with tempfile.TemporaryDirectory() as folder, \
             mock.patch("pkg.parity.parity_emumovies.search", return_value=candidate) as search_mock, \
             mock.patch("pkg.parity.parity_emumovies.download", return_value="/media/out.png") as download_mock:
            result = download_emumovies_media({"name": "Game"}, CREDENTIALS, folder, "snap")
        self.assertEqual(result, "/media/out.png")
        self.assertEqual(search_mock.call_args.args[1], "screenshots")
        download_mock.assert_called_once()

    def _resolved_kind(self, *media_type):
        """Return the canonical kind ``download_emumovies_media`` resolves."""
        candidate = {"kind": "cover", "url": "https://api.emumovies.com/v1/media/box"}
        with tempfile.TemporaryDirectory() as folder, \
             mock.patch("pkg.parity.parity_emumovies.search", return_value=candidate) as search_mock, \
             mock.patch("pkg.parity.parity_emumovies.download", return_value="/media/out.png"):
            download_emumovies_media({"name": "Game"}, CREDENTIALS, folder, *media_type)
        return search_mock.call_args.args[1]

    def test_default_media_type_is_box_and_resolves_to_cover(self):
        # ``handlers/media.py`` defaults the route to ``"box"``, so both the
        # default argument and the explicit spelling must resolve.
        self.assertEqual(_COMPAT_ALIASES["box"], "cover")
        self.assertEqual(self._resolved_kind(), "cover")
        self.assertEqual(self._resolved_kind("box"), "cover")

    def test_every_canonical_kind_resolves_to_itself(self):
        for kind in KIND_MAP:
            with self.subTest(kind=kind):
                self.assertEqual(self._resolved_kind(kind), kind)

    def test_compat_aliases_only_target_canonical_kinds(self):
        # The map is media type -> canonical kind, never canonical -> endpoint
        # slug: every target must be a ``KIND_MAP`` key.
        for alias, canonical in _COMPAT_ALIASES.items():
            with self.subTest(alias=alias):
                self.assertEqual(alias, alias.casefold())
                self.assertIn(canonical, KIND_MAP)
                self.assertEqual(self._resolved_kind(alias), canonical)

    def test_route_aliases_resolve_to_canonical_kinds(self):
        expected = {
            "box": "cover",
            "boxfront": "cover",
            "box_front": "box_front",
            "boxback": "box_back",
            "boxspine": "box_spine",
            "box3d": "box_3d",
            "snap": "screenshots",
            "screenshot": "screenshots",
            "title": "title_screen",
            "titlescreen": "title_screen",
            "marquee": "banner",
            "cart": "cart_front",
            "cartfront": "cart_front",
            "cartback": "cart_back",
            "logo": "clear_logo",
            "clearlogo": "clear_logo",
            "video": "video_snap",
            "snapvideo": "video_snap",
        }
        for media_type, canonical in expected.items():
            with self.subTest(media_type=media_type):
                self.assertEqual(self._resolved_kind(media_type), canonical)

    def test_case_and_whitespace_tolerated(self):
        self.assertEqual(self._resolved_kind("  BOX  "), "cover")
        self.assertEqual(self._resolved_kind("Screenshots"), "screenshots")

    def test_unsupported_media_type_rejected_before_search(self):
        with mock.patch("pkg.parity.parity_emumovies.search") as search_mock, \
             self.assertRaises(ValueError):
            download_emumovies_media({"name": "Game"}, CREDENTIALS, "/tmp", "hologram")
        search_mock.assert_not_called()

    def test_media_queue_worker_resolves_every_canonical_kind(self):
        """The queue worker passes canonical kinds straight through (PP-09)."""
        from pkg.parity import parity_media

        candidate = {"kind": "cover", "url": "https://api.emumovies.com/v1/media/box"}
        with tempfile.TemporaryDirectory() as folder, \
             mock.patch("pkg.parity.parity_emumovies.search", return_value=candidate) as search_mock, \
             mock.patch("pkg.parity.parity_emumovies.download", return_value="/media/out.png"), \
             mock.patch("pkg.parity.parity_integrations.load_emumovies_credentials", return_value=CREDENTIALS):
            for kind in KIND_MAP:
                with self.subTest(kind=kind):
                    parity_media.download_media_for_item(
                        {"game_id": "g1", "name": "Game", "platform": "SNES"},
                        kind,
                        {"source": "emumovies"},
                        {},
                        data_dir=Path(folder),
                    )
                    self.assertEqual(search_mock.call_args.args[1], kind)

    def test_route_type_fields_match_provider_kinds(self):
        """Every type the manual route accepts must be downloadable (PP-09)."""
        from handlers.media import EMUMOVIES_TYPE_FIELDS

        self.assertEqual(set(EMUMOVIES_TYPE_FIELDS), set(_COMPAT_ALIASES))
        for media_type, field in EMUMOVIES_TYPE_FIELDS.items():
            with self.subTest(media_type=media_type):
                canonical = _COMPAT_ALIASES[media_type]
                self.assertEqual(field, "cover" if canonical == "box_front" else canonical)


class ExtensionAndRetryTests(unittest.TestCase):
    """PP-180: the query string is not a file extension, and 429 is retryable."""

    def test_extension_ignores_the_query_string(self):
        from pkg.parity.parity_emumovies import extension_for

        url = "https://api.emumovies.com/v1/media/box?system=PC&search=F.E.A.R"
        self.assertEqual(extension_for("application/octet-stream", url, "cover"), ".jpg")
        self.assertEqual(extension_for("", url, "video_snap"), ".mp4")
        self.assertEqual(
            extension_for("", "https://api.emumovies.com/v1/media/box.png?x=1", "cover"),
            ".png",
        )

    def test_rate_limit_is_retried(self):
        from pkg.parity.parity_emumovies import search

        calls = []

        def opener(request, timeout=None):
            calls.append(request)
            if len(calls) == 1:
                headers = email.message.Message()
                headers["Retry-After"] = "3"
                raise HTTPError(request.full_url, 429, "Too Many Requests", headers, None)
            return Response(b"", status=200)

        slept = []
        result = search(
            {"name": "Game", "platform": "SNES",
             "publisher": "", "developer": "", "genre": "", "players": "", "release_year": "", "region": ""},
            "cover",
            CREDENTIALS,
            opener=opener,
            sleep=slept.append,
            clock=lambda: 0.0,
            timeout=5,
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(slept, [3.0])
        self.assertEqual(result["kind"], "cover")


if __name__ == "__main__":
    unittest.main()
