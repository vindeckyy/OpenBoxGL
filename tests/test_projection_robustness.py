"""``_project_game`` survives hostile persisted field values.

A library written by an older build, a plugin, or a hand-edited JSON file can
hold a count where a list belongs, a list where a scalar belongs, or a string
where an integer belongs. The projection is the single funnel every library
request goes through, so any of those used to raise and take the whole request
down with it -- including the cache-key build that runs before the projection
body, which is what made the "already guarded" list handling moot.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

import openbox  # noqa: E402
import webapp_state  # noqa: E402  # installs the parity finder and dep registry
from pkg.state import _deps  # noqa: E402
from pkg.state.cache import _project_game  # noqa: E402
from state_store import JsonStateStore  # noqa: E402


class ProjectionRobustnessTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name).resolve()
        self.data_path = self.root / "library.json"
        self.store = JsonStateStore(self.data_path)
        self.previous_openbox = (openbox.DATA, openbox.STATE_STORE)
        self.previous_webapp = (webapp_state.DATA, webapp_state.STATE_STORE)
        self.previous_deps = {name: _deps.get(name) for name in ("DATA", "STATE_STORE")}
        openbox.DATA = self.data_path
        openbox.STATE_STORE = self.store
        webapp_state.DATA = self.data_path
        webapp_state.STATE_STORE = self.store
        _deps.register("DATA", self.data_path)
        _deps.register("STATE_STORE", self.store)
        self.media_dir = self.root / "media"
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.shot = self.media_dir / "shot.png"
        self.shot.write_bytes(b"png")

    def tearDown(self):
        openbox.DATA, openbox.STATE_STORE = self.previous_openbox
        webapp_state.DATA, webapp_state.STATE_STORE = self.previous_webapp
        for name, value in self.previous_deps.items():
            if value is not None:
                _deps.register(name, value)
        self.tempdir.cleanup()

    def project(self, game, index=0):
        return _project_game(game, index, set(), set(), [], {}, 0)

    def test_non_list_collections_project_as_empty(self):
        """``len()`` on a non-list used to raise before the body's guards ran."""
        game = {
            "game_id": "bad-collections",
            "name": "Bad Collections",
            "path": "",
            "memories": 3,
            "moments": {"first_boot": True},
            "clips": "clip.mp4",
        }
        projected = self.project(game)
        self.assertEqual(projected["memories"], [])
        self.assertFalse(projected["has_memories"])
        self.assertEqual(projected["moments_count"], 0)
        self.assertFalse(projected["has_moments"])
        self.assertEqual(projected["clips"], [])
        self.assertFalse(projected["has_clips"])

    def test_unhashable_launch_env_value_still_projects(self):
        """A dict/list inside ``launch_env`` made the projection cache key unhashable."""
        game = {
            "game_id": "bad-env",
            "name": "Bad Env",
            "path": "",
            "launch_env": {"A": ["x"], "B": {"y": 1}},
        }
        projected = self.project(game)
        self.assertEqual(projected["launch_env"], {"A": "['x']", "B": "{'y': 1}"})
        # And it must be repeatable: the second call takes the cache path.
        self.assertEqual(self.project(dict(game))["launch_env"], {"A": "['x']", "B": "{'y': 1}"})

    def test_unhashable_scalar_field_skips_the_cache_instead_of_raising(self):
        game = {
            "game_id": "bad-favorite",
            "name": "Bad Favorite",
            "path": "",
            "favorite": ["yes"],
        }
        projected = self.project(game)
        self.assertEqual(projected["name"], "Bad Favorite")

    def test_memory_bytes_falls_back_for_non_numeric_values(self):
        game = {
            "game_id": "bad-memory",
            "name": "Bad Memory",
            "path": "",
            "memories": [
                {"path": str(self.shot), "bytes": "twelve"},
                {"path": str(self.shot), "bytes": None},
                {"path": str(self.shot), "bytes": 1024},
            ],
        }
        projected = self.project(game)
        self.assertEqual([memory["bytes"] for memory in projected["memories"]], [0, 0, 1024])

    def test_clean_game_still_caches(self):
        game = {"game_id": "clean", "name": "Clean", "path": "", "launch_env": {"A": "1"}}
        first = self.project(game)
        second = self.project(game)
        self.assertIs(first, second, "a clean game must still hit the projection cache")


if __name__ == "__main__":
    unittest.main()
