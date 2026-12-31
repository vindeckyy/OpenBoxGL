#!/usr/bin/env python3
"""Metadata provider registry tests (P8.4)."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pkg" / "parity"))


from pkg.parity.parity_metadata_providers import (
    APPLY_FIELDS,
    BUILTIN_PROVIDER_ORDER,
    BUILTIN_PROVIDERS,
    apply_candidate,
    clean_media_url,
    download_candidate_media,
    match_rank,
    normalize_candidate,
    normalize_title,
    platform_equivalent,
    provider_kind_hint,
    provider_priority,
    rank_candidates,
    search_all,
)


class PriorityTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch(
            "pkg.parity.parity_metadata_providers._enabled_plugin_provider_ids", return_value=[]
        )
        self.addCleanup(patcher.stop)
        patcher.start()

    def test_default_priority(self):
        self.assertEqual(provider_priority({"settings": {}}), list(BUILTIN_PROVIDER_ORDER))

    def test_custom_priority_keeps_plugins_and_appends_missing(self):
        priority = provider_priority({
            "settings": {"metadata_provider_priority": ["igdb", "plugin:foo", "bogus", "igdb"]}
        })
        self.assertEqual(priority[:2], ["igdb", "plugin:foo"])
        for name in BUILTIN_PROVIDER_ORDER:
            self.assertIn(name, priority)
        self.assertNotIn("bogus", priority)

    def test_enabled_plugin_providers_append_after_builtins(self):
        with mock.patch(
            "pkg.parity.parity_metadata_providers._enabled_plugin_provider_ids",
            return_value=["plugin:extra"],
        ):
            priority = provider_priority({"settings": {}})
        self.assertEqual(priority[-1], "plugin:extra")
        self.assertEqual(priority[0], BUILTIN_PROVIDER_ORDER[0])

    def test_plugin_priority_moves_plugins_first(self):
        with mock.patch(
            "pkg.parity.parity_metadata_providers._enabled_plugin_provider_ids",
            return_value=["plugin:extra"],
        ):
            priority = provider_priority({"settings": {"plugin_metadata_priority": True}})
        self.assertEqual(priority[:2], ["plugin:extra", BUILTIN_PROVIDER_ORDER[0]])

    def test_priority_capped(self):
        raw = [f"plugin:{index}" for index in range(30)]
        priority = provider_priority({"settings": {"metadata_provider_priority": raw}})
        self.assertLessEqual(len(priority), 20 + len(BUILTIN_PROVIDER_ORDER))


class NormalizationTests(unittest.TestCase):
    def test_title_articles_and_punctuation(self):
        self.assertEqual(normalize_title("The Legend of Zelda"), normalize_title("Legend of Zelda, The"))
        self.assertEqual(normalize_title("Rock & Roll Racing"), "rock and roll racing")
        self.assertEqual(normalize_title("Sonic: The Hedgehog!"), "sonic the hedgehog")

    def test_title_query_variants(self):
        from pkg.parity.parity_metadata_providers import title_query_variants

        variants = title_query_variants("Legend of Zelda, The")
        self.assertIn("The Legend of Zelda", variants)
        self.assertIn("Legend of Zelda", variants)
        self.assertIn("Legend of Zelda", title_query_variants("The Legend of Zelda"))

    def test_launchbox_adapter_matches_article_shifted_title(self):
        import zipfile

        import metadata as metadata_module
        from pkg.parity.parity_metadata_providers import LaunchBoxProvider

        xml = (
            "<LaunchBox><Game><DatabaseID>9</DatabaseID><Name>The Legend of Zelda</Name>"
            "<Platform>Nintendo Entertainment System</Platform><ReleaseDate>1986-01-01</ReleaseDate>"
            "<Developer>Nintendo</Developer></Game>"
            "<GameImage><DatabaseID>9</DatabaseID><FileName>cover.png</FileName>"
            "<Type>Box - Front</Type><Region>North America</Region></GameImage></LaunchBox>"
        )
        with tempfile.TemporaryDirectory() as folder:
            package = Path(folder) / "Metadata.zip"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("Metadata.xml", xml)
            database = Path(folder) / "metadata.db"
            metadata_module.build_database(package, database)
            try:
                with mock.patch.object(LaunchBoxProvider, "database_path", return_value=database):
                    results = search_all(
                        {}, {"name": "Legend of Zelda, The", "platform": "NES"}, providers=["launchbox"],
                    )
            finally:
                metadata_module.close_db_connections()
        self.assertEqual(results[0]["id"], "9")
        self.assertIn("https://images.launchbox-app.com/cover.png", results[0]["media"]["cover"])

    def test_platform_alias(self):
        self.assertTrue(platform_equivalent("NES", "Nintendo Entertainment System"))
        self.assertFalse(platform_equivalent("NES", "SNES"))

    def test_rank_exact_before_substring(self):
        candidates = [
            {"id": "2", "name": "Zelda II: The Adventure of Link", "platform": "NES", "fields": {}},
            {"id": "1", "name": "Legend of Zelda, The", "platform": "NES", "fields": {}},
        ]
        ranked = rank_candidates(candidates, "The Legend of Zelda", "NES")
        self.assertEqual([item["id"] for item in ranked], ["1", "2"])
        self.assertEqual(match_rank("The Legend of Zelda", "Legend of Zelda, The"), 0)
        self.assertEqual(match_rank("Zelda", "The Legend of Zelda"), 2)

    def test_normalize_candidate_caps_media_and_urls(self):
        raw = {
            "id": 5,
            "name": "Game",
            "platform": "SNES",
            "fields": {"name": "Game", "path": "/etc/passwd"},
            "media": {
                "cover": [f"https://img.example/{index}.png" for index in range(20)],
                "background": ["http://insecure.example/a.png"],
            },
        }
        candidate = normalize_candidate(raw, "launchbox")
        self.assertEqual(len(candidate["media"]["cover"]), 10)
        self.assertNotIn("background", candidate["media"])
        self.assertEqual(candidate["fields"]["name"], "Game")
        self.assertNotIn("path", candidate["fields"])
        self.assertEqual(candidate["source"], "launchbox")


class ApplyTests(unittest.TestCase):
    def test_preserves_existing_fields_unless_overwrite(self):
        game = {"name": "Old", "description": "", "cover": "/media/old.jpg"}
        candidate = {
            "id": "1",
            "source": "launchbox",
            "name": "New",
            "fields": {"name": "New", "description": "Fresh", "cover": "/remote/cover.jpg"},
            "media": {"cover": ["https://x.example/c.jpg"]},
        }
        apply_candidate(game, candidate)
        self.assertEqual(game["name"], "Old")
        self.assertEqual(game["description"], "Fresh")
        self.assertEqual(game["cover"], "/media/old.jpg")
        apply_candidate(game, candidate, overwrite=True)
        self.assertEqual(game["name"], "New")

    def test_local_media_only_for_known_kinds_and_never_urls(self):
        game = {"screenshots": ["/media/a.png"]}
        candidate = {"fields": {}, "media": {"cover": ["https://x.example/c.png"]}}
        apply_candidate(game, candidate, local_media={
            "cover": "/media/local.png",
            "screenshots": "/media/b.png",
            "bogus": "/media/nope.png",
            "video_recording": "/media/skip.mp4",
        })
        self.assertEqual(game["cover"], "/media/local.png")
        self.assertEqual(game["screenshots"], ["/media/a.png", "/media/b.png"])
        self.assertNotIn("bogus", game)
        self.assertNotIn("video_recording", game)
        self.assertNotIn("https://x.example/c.png", str(game))

    def test_records_provider_for_bulk_media(self):
        game = {}
        apply_candidate(game, {"source": "igdb", "fields": {}})
        self.assertEqual(game["metadata_provider"], "igdb")
        apply_candidate(game, {"source": "bogus", "fields": {}})
        self.assertEqual(game["metadata_provider"], "igdb")

    def test_unknown_fields_ignored(self):
        game = {"path": "/roms/a.zip", "name": ""}
        apply_candidate(game, {"fields": {"path": "/evil", "launch": "evil", "name": "New"}})
        self.assertEqual(game["path"], "/roms/a.zip")
        self.assertNotIn("launch", game)
        self.assertEqual(game["name"], "New")
        self.assertTrue(set(APPLY_FIELDS) >= {"name", "description"})

    def test_provider_kind_hint(self):
        self.assertEqual(provider_kind_hint("launchbox", "poster"), ("Box - Front",))
        self.assertEqual(provider_kind_hint("steamgriddb", "square"), ("512x512",))
        self.assertEqual(provider_kind_hint("igdb", "poster"), ())


class UrlTests(unittest.TestCase):
    def test_rejects_insecure_and_private_urls(self):
        for url in (
            "http://example.com/a.png",
            "https://user:pass@example.com/a.png",
            "https://localhost/a.png",
            "https://127.0.0.1/a.png",
            "https://10.1.2.3/a.png",
            "https://169.254.1.1/a.png",
            "https://[::1]/a.png",
            "",
        ):
            self.assertEqual(clean_media_url(url, resolver=False), "", url)

    def test_accepts_public_https(self):
        self.assertEqual(clean_media_url("https://example.com/a.png", resolver=False), "https://example.com/a.png")

    def test_resolver_rejects_private_answers(self):
        def private(host, _port):
            return [(2, 1, 6, "", ("10.0.0.9", 0))]

        def public(host, _port):
            return [(2, 1, 6, "", ("93.184.216.34", 0))]

        self.assertEqual(clean_media_url("https://example.com/a.png", resolver=private), "")
        self.assertEqual(clean_media_url("https://example.com/a.png", resolver=public), "https://example.com/a.png")

    def test_download_candidate_media_uses_download_file(self):
        captured = {}

        def fake_download(url, destination, **kwargs):
            captured.update({"url": url, "destination": Path(destination), "kwargs": kwargs})
            Path(destination).parent.mkdir(parents=True, exist_ok=True)
            Path(destination).write_bytes(b"data")
            return destination

        with tempfile.TemporaryDirectory() as folder, \
             mock.patch("pkg.parity.parity_metadata_providers.download_file", side_effect=fake_download):
            result = download_candidate_media(
                "https://example.com/art.png", "poster", folder, filename="../../escape.png", resolver=False,
            )
            self.assertEqual(Path(result), Path(folder) / "escape.png")
            self.assertEqual(captured["kwargs"]["expected_types"], ("image/",))
            self.assertEqual(captured["kwargs"]["max_bytes"], 64 * 1024 * 1024)

    def test_download_rejects_http(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ValueError):
                download_candidate_media("http://example.com/art.png", "cover", folder, resolver=False)


class SearchAllTests(unittest.TestCase):
    def test_ranked_search_uses_provider_order_and_skips_failures(self):
        class FakeProvider:
            id = "launchbox"

            def search(self, game, limit, state=None):
                return [
                    {"id": 2, "name": "Zelda II", "platform": "NES", "fields": {"name": "Zelda II"}},
                    {"id": 1, "name": "The Legend of Zelda", "platform": "NES",
                     "fields": {"name": "The Legend of Zelda"}},
                ]

        class BrokenProvider:
            id = "igdb"

            def search(self, game, limit, state=None):
                raise ValueError("offline")

        with mock.patch.dict(BUILTIN_PROVIDERS, {"launchbox": FakeProvider(), "igdb": BrokenProvider()}):
            results = search_all(
                {"settings": {"metadata_provider_priority": ["launchbox", "igdb"]}},
                {"name": "Legend of Zelda, The", "platform": "NES"},
                providers=["launchbox", "igdb"],
            )
        self.assertEqual([item["id"] for item in results], ["1", "2"])

    def test_unknown_provider_is_ignored(self):
        self.assertEqual(search_all({"settings": {}}, {"name": "x"}, providers=["nope"]), [])


from pkg.parity import parity_metadata_providers as providers  # noqa: E402


class PlatformSymmetryTests(unittest.TestCase):
    """RH-168: `platform_equivalent` must be symmetric."""

    def test_alias_table_applies_to_both_sides(self):
        pairs = [
            ("SNES", "Super Nintendo Entertainment System"),
            ("Genesis", "Sega Genesis"),
            ("N64", "Nintendo 64"),
            ("PSX", "PlayStation"),
        ]
        for left, right in pairs:
            self.assertEqual(
                providers.platform_equivalent(left, right),
                providers.platform_equivalent(right, left),
                f"{left!r} vs {right!r} must compare the same both ways",
            )

    def test_unrelated_platforms_still_differ(self):
        self.assertFalse(providers.platform_equivalent("SNES", "Sega Genesis"))
        self.assertFalse(providers.platform_equivalent("", "SNES"))
        self.assertTrue(providers.platform_equivalent("SNES", "snes"))

    def test_alias_lookup_ignores_case(self):
        """PP-176: the table is keyed by exact spelling, so "snes" used to miss it."""
        for spelling in ("snes", "Snes", "SNES"):
            self.assertTrue(
                providers.platform_equivalent(spelling, "Super Nintendo Entertainment System"),
                spelling,
            )
            self.assertTrue(
                providers.platform_equivalent("Super Nintendo Entertainment System", spelling),
                spelling,
            )
        self.assertTrue(providers.platform_equivalent("genesis", "Sega Genesis"))

    def test_exact_match_is_not_penalised_by_rank(self):
        candidates = [
            {"id": "1", "name": "Game", "platform": "Super Nintendo Entertainment System"},
            {"id": "2", "name": "Game", "platform": "Sega Genesis"},
        ]
        ranked = providers.rank_candidates(candidates, "Game", "snes")
        self.assertEqual(ranked[0]["id"], "1")


class LaunchBoxMediaTests(unittest.TestCase):
    """PP-175: "Box - Front" feeds `cover` *and* `poster`, "Icon" `icon` and `square`."""

    def test_reverse_map_keeps_every_media_kind(self):
        import metadata as metadata_module

        class FakeDatabase:
            pass

        rows = [{"database_id": 7, "name": "Game", "platform": "SNES"}]
        images = [
            {"type": "Box - Front", "filename": "box.png"},
            {"type": "Icon", "filename": "icon.png"},
        ]
        fake_metadata = mock.Mock(
            IMAGE_URL="https://images.example/",
            MEDIA_TYPE_MAP=metadata_module.MEDIA_TYPE_MAP,
            _load_media_images=mock.Mock(return_value=images),
            _year_from_record=mock.Mock(return_value="1994"),
            search_games=mock.Mock(return_value=rows),
            get_db_connection=mock.Mock(return_value=FakeDatabase()),
        )
        provider = providers.LaunchBoxProvider()
        with mock.patch.dict(sys.modules, {"metadata": fake_metadata}), \
             mock.patch.object(
                 providers.LaunchBoxProvider,
                 "database_path",
                 staticmethod(lambda state: Path("/nonexistent/launchbox.db")),
             ), \
             mock.patch("pathlib.Path.is_file", return_value=True):
            found = provider.search({"name": "Game", "platform": "SNES"}, 1, state={})
        self.assertEqual(len(found), 1)
        media = found[0]["media"]
        self.assertEqual(media["cover"], ["https://images.example/box.png"])
        self.assertEqual(media["poster"], ["https://images.example/box.png"])
        self.assertEqual(media["icon"], ["https://images.example/icon.png"])
        # `MEDIA_TYPES_BY_SOURCE["launchbox"]["square"]` names both types on purpose.
        self.assertEqual(
            media["square"],
            ["https://images.example/box.png", "https://images.example/icon.png"],
        )


class MediaUrlHardeningTests(unittest.TestCase):
    """PP-177: CRLF, bad ports, empty userinfo, malformed candidate shapes."""

    def test_control_characters_and_bad_ports_are_rejected(self):
        for url in (
            "https://example.com/a\r\nX-Injected: 1",
            "https://example.com/a\nb.png",
            "https://example.com/a b.png",
            "https://example.com:bad/a.png",
            "https://@example.com/a.png",
        ):
            self.assertEqual(clean_media_url(url, resolver=False), "", repr(url))

    def test_normalize_candidate_tolerates_wrong_types(self):
        self.assertIsNone(normalize_candidate("not a dict", "launchbox"))
        # A non-object `fields` / `media` used to raise ValueError/AttributeError;
        # the top-level keys still feed the field map.
        candidate = normalize_candidate(
            {"id": "1", "name": "X", "fields": "bad", "media": ["bad"]}, "launchbox"
        )
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate["fields"], {"name": "X"})
        self.assertEqual(candidate["media"], {})

    def test_search_all_survives_one_malformed_row(self):
        class FakeProvider:
            id = "launchbox"

            def search(self, game, limit, state=None):
                return [
                    {"id": "1", "name": "Good"},
                    {"id": "2", "name": "Bad"},
                ]

        real_normalize = providers.normalize_candidate

        def normalize(row, source):
            if row.get("name") == "Bad":
                raise ValueError("malformed row")
            return real_normalize(row, source)

        with mock.patch.dict(BUILTIN_PROVIDERS, {"launchbox": FakeProvider()}), \
             mock.patch.object(providers, "normalize_candidate", side_effect=normalize):
            results = search_all(
                {"settings": {"metadata_provider_priority": ["launchbox"]}},
                {"name": "Good"},
                providers=["launchbox"],
            )
        self.assertEqual([item["id"] for item in results], ["1"])

    def test_download_candidate_media_replaces_a_dot_filename(self):
        captured = {}

        def fake_download(url, destination, **kwargs):
            captured["destination"] = Path(destination)
            Path(destination).parent.mkdir(parents=True, exist_ok=True)
            Path(destination).write_bytes(b"data")
            return destination

        for filename in ("..", ".", ""):
            with tempfile.TemporaryDirectory() as folder, \
                 mock.patch("pkg.parity.parity_metadata_providers.download_file", side_effect=fake_download):
                result = download_candidate_media(
                    "https://example.com/a.png",
                    "cover",
                    folder,
                    filename=filename,
                    resolver=False,
                )
                # `Path("..").name` is ".." and `root / ".."` is the *parent* of the
                # media root, so the name falls back to the kind's default.
                self.assertEqual(Path(result), Path(folder) / "cover.bin")
                self.assertNotEqual(captured["destination"].resolve(), Path(folder).resolve())


if __name__ == "__main__":
    unittest.main()
