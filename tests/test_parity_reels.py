"""Tests for deterministic reel manifests and optional ffmpeg rendering."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from pkg.parity import parity_reels as reels  # noqa: E402


class ReelTests(unittest.TestCase):
    def _media(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        cover = root / "cover.jpg"
        clip_a = root / "a.mp4"
        clip_b = root / "b.mp4"
        moment = root / "moment.png"
        for path in (cover, clip_a, clip_b, moment):
            path.write_bytes(path.name.encode())
        return root, cover, clip_a, clip_b, moment

    def test_manifest_is_deterministic_and_sorted(self):
        _root, cover, clip_a, clip_b, moment = self._media()
        first = reels.build_reel_manifest(
            {"game_id": "zelda/1", "name": "Zelda"},
            clips=[{"path": str(clip_b), "created_at": "2026-02-02"},
                   {"path": str(clip_a), "created_at": "2026-01-02"},
                   {"path": "/missing.mp4"}],
            moments=[{"screenshot": str(moment), "created_at": "2026-03-01", "note": "boss"}],
            cover=str(cover),
        )
        second = reels.build_reel_manifest(
            {"game_id": "zelda/1", "name": "Zelda"},
            clips=[{"path": str(clip_a), "created_at": "2026-01-02"},
                   {"path": str(clip_b), "created_at": "2026-02-02"}],
            moments=[{"screenshot": str(moment), "created_at": "2026-03-01", "note": "boss"}],
            cover=str(cover),
        )
        self.assertEqual(first, second)
        self.assertEqual([item["kind"] for item in first["inputs"]], ["cover", "clip", "clip", "moment"])
        self.assertEqual([Path(item["path"]).name for item in first["inputs"]], [
            "cover.jpg", "a.mp4", "b.mp4", "moment.png",
        ])
        self.assertEqual(json.loads(reels.manifest_json(first)), first)

    def test_write_manifest_is_stable_and_reel_path_is_safe(self):
        root, cover, _clip_a, _clip_b, _moment = self._media()
        manifest = reels.build_manifest([], [], str(cover), game_id="A game/1")
        destination = root / "reels" / "entry.manifest.json"
        self.assertEqual(reels.write_manifest(manifest, destination), str(destination))
        self.assertEqual(json.loads(destination.read_text(encoding="utf-8")), manifest)
        self.assertEqual(reels.reel_path(root, game_id="A game/1"), root / "reels" / "A-game-1.mp4")
        self.assertEqual(reels.reel_path(root, year=2026), root / "reels" / "2026.mp4")

    def test_ffmpeg_present_uses_mp4_output_path(self):
        root, cover, clip_a, _clip_b, _moment = self._media()
        manifest = reels.build_reel_manifest(game_id="demo", clips=[str(clip_a)], cover=str(cover))

        def fake_run(command, **kwargs):
            Path(command[-1]).write_bytes(b"fake mp4")
            self.assertTrue(kwargs["check"])
            self.assertIn("-filter_complex", command)
            return mock.Mock(returncode=0)

        with mock.patch.object(reels.shutil, "which", return_value="/usr/bin/ffmpeg"), \
             mock.patch.object(reels.subprocess, "run", side_effect=fake_run) as run:
            result = reels.render_reel(manifest, root, timeout=4)
        self.assertEqual(result["format"], "mp4")
        self.assertFalse(result["fallback"])
        self.assertEqual(Path(result["path"]), root / "reels" / "demo.mp4")
        self.assertTrue(Path(result["path"]).is_file())
        run.assert_called_once()

    def test_ffmpeg_absent_writes_scrollable_html_fallback(self):
        root, cover, _clip_a, _clip_b, moment = self._media()
        manifest = reels.build_reel_manifest(
            game={"game_id": "demo", "name": "Demo"},
            moments=[{"path": str(moment), "title": "A <moment>"}],
            cover=str(cover),
        )
        with mock.patch.object(reels.shutil, "which", return_value=None), \
             mock.patch.object(reels.subprocess, "run") as run:
            result = reels.render_reel(manifest, root)
        self.assertEqual(result["format"], "html")
        self.assertTrue(result["fallback"])
        self.assertEqual(Path(result["path"]), root / "reels" / "demo.html")
        html = Path(result["path"]).read_text(encoding="utf-8")
        self.assertIn("<img", html)
        self.assertIn("A &lt;moment&gt;", html)
        self.assertIn("main", html)
        run.assert_not_called()

    def test_ffmpeg_failure_falls_back_to_html(self):
        root, cover, _clip_a, _clip_b, _moment = self._media()
        manifest = reels.build_reel_manifest(game_id="broken", cover=str(cover))
        error = subprocess.CalledProcessError(1, ["ffmpeg"])
        with mock.patch.object(reels.shutil, "which", return_value="/usr/bin/ffmpeg"), \
             mock.patch.object(reels.subprocess, "run", side_effect=error):
            result = reels.render_reel(manifest, root)
        self.assertEqual(result["format"], "html")
        self.assertTrue(result["fallback"])
        self.assertEqual(result["error"], "CalledProcessError")
        self.assertTrue(Path(result["path"]).is_file())


class GifCommandTests(unittest.TestCase):
    """PP-225: ffmpeg's gif demuxer rejects `-loop` (exit 8)."""

    def test_gif_inputs_use_ignore_loop(self):
        manifest = {"inputs": [
            {"path": "/x/anim.gif", "kind": "image"},
            {"path": "/x/cover.png", "kind": "cover"},
            {"path": "/x/clip.mp4", "kind": "clip"},
        ]}
        command = reels._ffmpeg_command(manifest, "/x/reel.mp4", "ffmpeg")
        joined = " ".join(command)
        self.assertIn("-ignore_loop 0 -t", joined)
        gif_index = command.index("/x/anim.gif")
        self.assertEqual(command[gif_index - 5], "-ignore_loop")
        # The still image keeps the image2 demuxer's `-loop 1`.
        png_index = command.index("/x/cover.png")
        self.assertEqual(command[png_index - 5], "-loop")
        self.assertEqual(command.count("-ignore_loop"), 1)
        self.assertEqual(command.count("-loop"), 1)

    def test_uppercase_gif_extension_is_recognised(self):
        manifest = {"inputs": [{"path": "/x/ANIM.GIF", "kind": "image"}]}
        command = reels._ffmpeg_command(manifest, "/x/reel.mp4", "ffmpeg")
        self.assertIn("-ignore_loop", command)


class MissingKindTests(unittest.TestCase):
    """PP-275: `kind` is optional in a manifest entry.

    `_is_image` indexed `entry["kind"]` directly, so a manifest written without
    it (or by an older version) raised `KeyError` out of the reel renderer while
    every caller used `entry.get("kind")`.
    """

    def test_entry_without_kind_falls_back_to_the_extension(self):
        self.assertTrue(reels._is_image({"path": "/x/cover.png"}))
        self.assertFalse(reels._is_image({"path": "/x/clip.mp4"}))
        self.assertFalse(reels._is_image({"path": "/x/noext"}))
        self.assertFalse(reels._is_image({}))
        # A declared image kind wins over the extension; a null or non-image kind
        # falls through to it, exactly like Rust's `is_image_entry`.
        self.assertTrue(reels._is_image({"path": "/x/clip.mp4", "kind": "cover"}))
        self.assertTrue(reels._is_image({"path": "/x/cover.png", "kind": None}))
        self.assertTrue(reels._is_image({"path": "/x/cover.png", "kind": "clip"}))
        self.assertFalse(reels._is_image({"path": "/x/clip.mp4", "kind": "clip"}))

    def test_ffmpeg_command_and_html_accept_a_manifest_without_kind(self):
        manifest = {"inputs": [
            {"path": "/x/cover.png"},
            {"path": "/x/clip.mp4"},
        ]}
        command = reels._ffmpeg_command(manifest, "/x/reel.mp4", "ffmpeg")
        # The still image keeps the image2 demuxer's `-loop 1`; the clip does not.
        png_index = command.index("/x/cover.png")
        self.assertEqual(command[png_index - 5], "-loop")
        self.assertEqual(command.count("-loop"), 1)
        with tempfile.TemporaryDirectory() as directory:
            page = Path(directory) / "reel.html"
            reels.render_html_reel(manifest, page)
            html = page.read_text(encoding="utf-8")
        self.assertIn("<img", html)
        self.assertIn("<video", html)


if __name__ == "__main__":
    unittest.main()
