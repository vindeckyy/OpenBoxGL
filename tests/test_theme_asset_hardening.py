#!/usr/bin/env python3
"""RH-155: a theme's stylesheet and audio sidecar cannot reach outside the theme.

Two mirrored guards live in ``handlers/extensions.py`` (the Python parity twin of
``openbox-integrations/src/themes.rs``):

* ``_theme_relative_audio`` must reject a traversal *before* it normalizes the
  separators. On POSIX ``..\\..\\secret.ogg`` is a single path component, so the
  ``..`` test used to pass and the value was rewritten into ``../../secret.ogg``.
* ``_theme_css_remote_reference`` must not be fooled by a protocol-relative
  import, a CSS escape (``@\\69 mport``), or a remote ``url(...)`` sitting in any
  other declaration. The old test was ``"@import" in css and "http" in css``.

Standalone (``python3 -B tests/test_theme_asset_hardening.py``): isolated
OPENBOX_DATA_DIR, no network, dependency-free.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

os.environ.setdefault("OPENBOX_DATA_DIR", tempfile.mkdtemp(prefix="openbox-theme-assets-"))

import handlers.extensions as extensions_mod  # noqa: E402


class ThemeAudioPathTests(unittest.TestCase):
    def test_backslash_traversal_is_rejected_not_rewritten(self):
        for bad in (
            "..\\..\\secret.ogg",
            "..\\secret.ogg",
            "sub\\..\\..\\secret.ogg",
            "/etc/secret.ogg",
            "C:\\Windows\\secret.ogg",
            "..\\..\\secret.MP3",
            "../../secret.ogg",
            "notes.txt",
            "",
        ):
            with self.subTest(bad=bad):
                self.assertEqual(extensions_mod._theme_relative_audio(bad), "")

    def test_theme_relative_paths_are_kept_with_forward_slashes(self):
        self.assertEqual(extensions_mod._theme_relative_audio("theme.ogg"), "theme.ogg")
        self.assertEqual(extensions_mod._theme_relative_audio("sub\\theme.ogg"), "sub/theme.ogg")
        self.assertEqual(extensions_mod._theme_relative_audio("  sub/theme.WAV  "), "sub/theme.WAV")

    def test_overlong_value_is_rejected(self):
        # The 300-character cap counts the extension too.
        self.assertEqual(extensions_mod._theme_relative_audio("a" * 297 + ".ogg"), "")
        self.assertEqual(extensions_mod._theme_relative_audio("a" * 296 + ".ogg"), "a" * 296 + ".ogg")


class ThemeCssRemoteReferenceTests(unittest.TestCase):
    def test_remote_references_are_refused(self):
        for css in (
            '@import url("https://evil.example/a.css");',
            '@import url("//evil.example/a.css");',
            "@import 'local.css';",
            r"@\69 mport url('//evil.example/a.css');",
            "body { background: url(https://evil.example/a.png); }",
            '.x { background: url("//evil.example/a.png"); }',
            "@font-face { src: url(http://evil.example/f.woff2); }",
            "body { background: url(data:image/png;base64,AAAA); }",
        ):
            with self.subTest(css=css):
                self.assertNotEqual(extensions_mod._theme_css_remote_reference(css), "")

    def test_local_references_are_accepted(self):
        for css in (
            "body { background: url(theme/backdrop.png); }",
            "@media (prefers-color-scheme: dark) { body { color: #fff; } }",
            ":root { --accent: #ff8800; }",
            "",
        ):
            with self.subTest(css=css):
                self.assertEqual(extensions_mod._theme_css_remote_reference(css), "")

    def test_css_escapes_are_decoded(self):
        self.assertEqual(extensions_mod._decode_css_escapes(r"@\69 mport"), "@import")
        self.assertEqual(extensions_mod._decode_css_escapes(r"a\/b"), "a/b")


if __name__ == "__main__":
    unittest.main(verbosity=2)
