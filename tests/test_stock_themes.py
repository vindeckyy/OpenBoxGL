#!/usr/bin/env python3
"""Stock theme packaging, offline, contrast, and install tests."""

import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
if not (ROOT / "themes").is_dir() and (ROOT.parent / "themes").is_dir():
    ROOT = ROOT.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

from stock_themes import ensure_stock_themes, is_stock_theme, stock_theme_sources  # noqa: E402

APP_CSS = ROOT / "static" / "app.css"
ROOT_BLOCK_RE = re.compile(r":root\s*\{[^}]*\}", re.DOTALL)
VAR_DEF_RE = re.compile(r"--([\w-]+)\s*:\s*([^;]+);")
HEX_RE = re.compile(r"#(?:[0-9a-fA-F]{3}){1,2}\b")


# Motion tokens are structural (ADR 0063): themes must not redeclare them, or a theme
# stylesheet loaded after app.css would defeat the single reduced-motion override.
STRUCTURAL = ("dur-", "ease-", "stagger", "mood-transition")


def _is_structural(name: str) -> bool:
    return name.startswith(STRUCTURAL)


def _parse_root_vars(css_text: str):
    match = ROOT_BLOCK_RE.search(css_text)
    if not match:
        return {}
    return {name: value.strip() for name, value in VAR_DEF_RE.findall(match.group(0))}


def _hex_to_rgb(value: str):
    value = value.strip().lower()
    if not value.startswith("#"):
        return None
    if len(value) == 4:
        value = "#" + "".join(ch * 2 for ch in value[1:])
    if len(value) != 7:
        return None
    return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))


def _relative_luminance(rgb):
    channels = []
    for channel in rgb:
        scaled = channel / 255
        channels.append(scaled / 12.92 if scaled <= 0.03928 else ((scaled + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    fg = _relative_luminance(_hex_to_rgb(fg_hex))
    bg = _relative_luminance(_hex_to_rgb(bg_hex))
    lighter = max(fg, bg)
    darker = min(fg, bg)
    return (lighter + 0.05) / (darker + 0.05)


def _resolve_color(token_map, name):
    value = token_map.get(name, "").strip()
    if value.startswith("var(--"):
        ref = value[6:value.index(")")].strip()
        return _resolve_color(token_map, ref)
    if value.startswith("#"):
        return value
    return None


class StockThemesTests(unittest.TestCase):
    def test_bundled_sources_exist(self):
        sources = stock_theme_sources(ROOT)
        names = {path.stem for path in sources}
        self.assertGreaterEqual(len(sources), 6)
        for expected in (
            "Midnight Circuit",
            "Phosphor Terminal",
            "Harbor Light",
            "Cinema Marquee",
            "Nordic Mist",
            "High Contrast",
        ):
            self.assertIn(expected, names)
            self.assertTrue(is_stock_theme(ROOT / "themes" / f"{expected}.css"))

    def test_ensure_installs_and_preserves_user_themes(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "themes"
            installed = ensure_stock_themes(destination, ROOT)
            # One entry per bundled stock theme; High Contrast (ADR 0060) is the
            # sixth. Derived from the sources so adding a theme never requires
            # editing this assertion.
            self.assertEqual(len(installed), len(stock_theme_sources(ROOT)))
            self.assertIn("High Contrast", installed)
            custom = destination / "My Custom.css"
            custom.write_text("body { background: pink; }\n", encoding="utf-8")
            stock = destination / "Midnight Circuit.css"
            stock.write_text("/* OpenBox Stock Theme: Midnight Circuit */\nbody{}\n", encoding="utf-8")
            ensure_stock_themes(destination, ROOT)
            self.assertEqual(custom.read_text(encoding="utf-8"), "body { background: pink; }\n")
            self.assertTrue(is_stock_theme(stock))
            self.assertIn("Midnight Circuit", stock.read_text(encoding="utf-8"))

    def test_ensure_preserves_user_edits_to_stock_theme(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "themes"
            ensure_stock_themes(destination, ROOT)
            edited = destination / "Midnight Circuit.css"
            original = edited.read_bytes()
            edited.write_bytes(original + b"\n/* user tweak */\n")
            # Re-running must not revert the user's tweak.
            ensure_stock_themes(destination, ROOT)
            self.assertTrue(edited.read_bytes().endswith(b"/* user tweak */\n"))

    def test_ensure_refreshes_stale_stock_theme(self):
        """A stock theme from an older build keeps its edit-preserving
        guarantee only for the current version; stale stock must be replaced
        so shipped CSS fixes reach existing installs."""
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "themes"
            destination.mkdir()
            stale = destination / "Cinema Marquee.css"
            stale.write_text(
                "/* OpenBox Stock Theme: Cinema Marquee */\n"
                ".topbar { backdrop-filter: blur(8px); }\n",
                encoding="utf-8",
            )
            installed = ensure_stock_themes(destination, ROOT)
            self.assertIn("Cinema Marquee", installed)
            refreshed = stale.read_text(encoding="utf-8")
            self.assertIn("v5", refreshed)
            self.assertNotIn("backdrop-filter: blur(8px)", refreshed)
            # A second run with the current version is a no-op.
            self.assertEqual(ensure_stock_themes(destination, ROOT), [])

    def test_ensure_survives_a_target_that_becomes_unreadable(self):
        # _stock_version returns None for an unreadable file. It used to reach
        # the "target >= source" comparison as None and abort startup with
        # TypeError: '>=' not supported between instances of 'NoneType' and 'int'.
        import stock_themes

        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "themes"
            destination.mkdir()
            target = destination / "Midnight Circuit.css"
            target.write_text("/* OpenBox Stock Theme v1: Midnight Circuit */\nbody{}\n", encoding="utf-8")
            real = stock_themes._stock_version

            def unreadable_target(path):
                if Path(path) == target:
                    return None
                return real(Path(path))

            with mock.patch.object(stock_themes, "_stock_version", side_effect=unreadable_target):
                installed = ensure_stock_themes(destination, ROOT)
            self.assertIn("Midnight Circuit", installed, "an unreadable target must be refreshed")
            self.assertIn("v", target.read_text(encoding="utf-8"))

    def test_ensure_skips_a_source_it_cannot_version(self):
        import stock_themes

        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "themes"
            destination.mkdir()
            target = destination / "Midnight Circuit.css"
            target.write_text("/* OpenBox Stock Theme v1: Midnight Circuit */\nbody{}\n", encoding="utf-8")
            with mock.patch.object(stock_themes, "_stock_version", return_value=None):
                installed = ensure_stock_themes(destination, ROOT)
            self.assertNotIn("Midnight Circuit", installed, "an unreadable source cannot be copied")
            self.assertIn("v1", target.read_text(encoding="utf-8"))

    def test_ensure_keeps_starting_when_a_theme_cannot_be_written(self):
        import stock_themes

        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "themes"
            destination.mkdir()
            with mock.patch.object(stock_themes.shutil, "copy2", side_effect=OSError("read-only")):
                self.assertEqual(ensure_stock_themes(destination, ROOT), [])

    def test_stock_themes_keep_tools_menu_usable(self):
        """The Tools menu is position:fixed inside the topbar; a theme must not
        turn .topbar into its containing block (backdrop-filter) or push the
        fixed overlays into normal flow (position:relative), or the menu stops
        opening after a theme is applied."""
        for path in stock_theme_sources(ROOT):
            css = path.read_text(encoding="utf-8")
            for block in _css_blocks(css):
                selector, body = block
                if ".topbar" in selector.split("::")[0].replace(" ", ""):
                    self.assertNotIn(
                        "backdrop-filter", body,
                        f"{path.name}: backdrop-filter on .topbar clips the fixed Tools menu",
                    )
                if "position: relative" in body or "position:relative" in body:
                    for overlay in (".lifecycle", ".bigbox", ".toast", ".tool-menu", "dialog"):
                        if overlay in selector:
                            self.fail(
                                f"{path.name}: {overlay} must not be forced to position:relative"
                            )

    def test_stock_themes_are_offline_and_token_only(self):
        app_tokens = {n for n in _parse_root_vars(APP_CSS.read_text(encoding="utf-8")) if not _is_structural(n)}
        for path in stock_theme_sources(ROOT):
            css = path.read_text(encoding="utf-8")
            self.assertNotIn("http", css.lower(), f"{path.name} must not request remote assets")
            self.assertNotIn("@import", css, f"{path.name} must not import remote fonts")
            outside = ROOT_BLOCK_RE.sub("", css)
            self.assertEqual(len(HEX_RE.findall(outside)), 0, f"{path.name} must be token-only outside :root")
            theme_tokens = set(_parse_root_vars(css).keys())
            redeclared = sorted(n for n in theme_tokens if _is_structural(n))
            self.assertFalse(redeclared, f"{path.name} must not redeclare structural motion tokens: {redeclared}")
            missing = sorted(app_tokens - theme_tokens)
            self.assertFalse(missing, f"{path.name} missing :root tokens: {missing[:8]}")

    def test_stock_themes_meet_wcag_aa_contrast(self):
        for path in stock_theme_sources(ROOT):
            tokens = _parse_root_vars(path.read_text(encoding="utf-8"))
            text = _resolve_color(tokens, "text")
            bg = _resolve_color(tokens, "bg")
            muted = _resolve_color(tokens, "muted")
            self.assertIsNotNone(text, f"{path.name} needs resolvable --text")
            self.assertIsNotNone(bg, f"{path.name} needs resolvable --bg")
            self.assertGreaterEqual(_contrast_ratio(text, bg), 4.5, f"{path.name} text/bg contrast")
            if muted:
                self.assertGreaterEqual(_contrast_ratio(muted, bg), 4.5, f"{path.name} muted/bg contrast")


# Contrast matrix (ADR 0063): every stock theme, every foreground/background pair a component
# actually pairs. A single list so a new theme or token cannot dodge it. (fg, bg, minimum, label)
CONTRAST_PAIRS = [
    ("text", "bg", 4.5, "body text"),
    ("muted", "bg", 4.5, "muted text"),
    ("ink-strong", "surface-card", 4.5, "card title"),
    ("ink-strong", "surface-field", 4.5, "input text"),
    ("ink-strong", "surface-hover", 4.5, "hovered nav item"),
    ("ink-strong", "rating-badge-bg", 4.5, "rating badge"),
    ("text", "surface-insight-card", 4.5, "insight card"),
    ("on-active", "active", 4.5, "text on the active colour"),
    ("on-active", "accent", 4.5, "text on the accent colour"),
    ("on-danger", "danger", 4.5, "text on danger"),
    ("activity-count-fg", "activity-count-bg", 4.5, "activity count badge"),
    ("dna-toggle-active-fg", "dna-toggle-active-bg", 4.5, "active DNA search mode"),
    ("toast-success-fg", "surface-card", 4.5, "success toast"),
    ("toast-info-fg", "surface-card", 4.5, "info toast"),
    ("toast-warning-fg", "surface-card", 4.5, "warning toast"),
    ("toast-error-fg", "surface-card", 4.5, "error toast"),
    ("text-health-ok", "surface-health-ok", 4.5, "health ok"),
    ("text-health-warn", "surface-health-warn", 4.5, "health warn"),
    ("text-health-fail", "surface-health-fail", 4.5, "health fail"),
    ("border-input", "surface-field", 3.0, "input boundary (WCAG 1.4.11)"),
    # FE-99: the static fallbacks the themes carry.
    ("mood-ink", "mood-primary", 4.5, "mood fallback ink (FE-99)"),
    ("badge-danger-fg", "badge-pending-bg", 4.5, "danger badge (FE-99)"),
    ("border-control", "panel", 3.0, "control boundary on the panel (FE-99, WCAG 1.4.11)"),
    ("border-control", "surface-card", 3.0, "control boundary on a card (FE-99, WCAG 1.4.11)"),
    ("focus", "surface-card", 3.0, "focus ring"),
    ("badge-danger-fg", "surface-card", 4.5, "danger text"),
    # FE-123: `--danger` is a fill (measured against `--on-danger`); danger *text*
    # goes through `--danger-fg`, which has to clear AA on the page and the card.
    ("danger-fg", "bg", 4.5, "danger text on the page (FE-123)"),
    ("danger-fg", "surface-card", 4.5, "danger text on a card (FE-123)"),
    ("danger-fg", "surface-field", 4.5, "danger text in a field (FE-123)"),
    ("section-muted", "surface-deep", 4.5, "ratio count"),
    ("badge-progress-fg", "lifecycle-bg", 4.5, "progress badge"),
    ("gold", "surface-deep", 4.5, "achievement text"),
    ("bigbox-copy", "bigbox-bg", 4.5, "Big Box copy"),
    ("bigbox-head-muted", "bigbox-bg", 4.5, "Big Box header"),
    ("lifecycle-kicker", "lifecycle-bg", 4.5, "lifecycle kicker"),
]


# Tokens a theme inherits from app.css instead of redeclaring. The browser resolves
# their var() references against the *merged* cascade, so the per-file matrix above
# cannot see them: a theme that only overrides --bigbox-bg still has to keep the
# status text readable on it.
INHERITED_CONTRAST_PAIRS = [
    ("bigbox-status-fg", "bigbox-bg", 4.5, "Big Box status hint (FE-99)"),
    ("bigbox-status-strong", "bigbox-bg", 4.5, "Big Box status strong (FE-99)"),
    ("mood-ink", "mood-primary", 4.5, "mood fallback ink (FE-99)"),
]


class ContrastMatrixTests(unittest.TestCase):
    def test_inherited_tokens_hold_their_contrast_in_every_stock_theme(self):
        base = _parse_root_vars(APP_CSS.read_text(encoding="utf-8"))
        for path in stock_theme_sources(ROOT):
            tokens = {**base, **_parse_root_vars(path.read_text(encoding="utf-8"))}
            for fg, bg, minimum, label in INHERITED_CONTRAST_PAIRS:
                a, b = _resolve_color(tokens, fg), _resolve_color(tokens, bg)
                self.assertIsNotNone(a, f"{path.name}: --{fg} must resolve to a colour")
                self.assertIsNotNone(b, f"{path.name}: --{bg} must resolve to a colour")
                self.assertGreaterEqual(_contrast_ratio(a, b), minimum,
                                        f"{path.name}: {label} (--{fg} on --{bg}) is {_contrast_ratio(a, b):.2f}:1")

    def test_locked_trophies_keep_their_text_readable(self):
        """FE-99: `opacity:.72` on the card dimmed its labels to 2.99:1; the lock cue
        is on the icon now and the text keeps its full contrast."""
        css = APP_CSS.read_text(encoding="utf-8")
        self.assertNotIn(".trophy-card.is-locked { opacity:", css)
        self.assertIn(".trophy-card.is-locked .trophy-card-icon {", css)

    def test_every_stock_theme_meets_the_matrix(self):
        for path in [APP_CSS, *stock_theme_sources(ROOT)]:
            tokens = _parse_root_vars(path.read_text(encoding="utf-8"))
            for fg, bg, minimum, label in CONTRAST_PAIRS:
                a, b = _resolve_color(tokens, fg), _resolve_color(tokens, bg)
                self.assertIsNotNone(a, f"{path.name}: --{fg} must resolve to a colour")
                self.assertIsNotNone(b, f"{path.name}: --{bg} must resolve to a colour")
                self.assertGreaterEqual(_contrast_ratio(a, b), minimum,
                                        f"{path.name}: {label} (--{fg} on --{bg}) is {_contrast_ratio(a, b):.2f}:1")

    def test_error_banner_text_uses_on_danger(self):
        """The error banner paints --danger; its text must be --on-danger, since stock
        themes pick a bright --danger where --text drops to about 2.5:1."""
        css = APP_CSS.read_text(encoding="utf-8")
        body = next(body for selector, body in _css_blocks(css) if selector.endswith(".error-banner"))
        self.assertIn("background:var(--danger)", body)
        self.assertIn("color:var(--on-danger)", body)


def _css_blocks(css):
    """Yield (selector, body) pairs for each top-level {...} block."""
    depth = 0
    start = None
    for index, char in enumerate(css):
        if char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0 and start is not None:
                selector = css[:start].rsplit("}", 1)[-1].strip()
                yield selector, css[start + 1:index]
                start = None


if __name__ == "__main__":
    unittest.main()
