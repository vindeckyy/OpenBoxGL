"""Bundled stock CSS themes for the OpenBox Web UI."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

STOCK_MARKER = "/* OpenBox Stock Theme"
_VERSION_PATTERN = re.compile(r"^/\* OpenBox Stock Theme v(\d+):")


def stock_theme_sources(root=None):
    if root is None:
        # Handle both flat (test at root) and packaged (test in tests/) layouts
        candidate = Path(__file__).resolve().parent
        if (candidate / "themes").is_dir():
            root = candidate
        else:
            root = candidate.parent
    else:
        root = Path(root)
        # If caller passed tests/ as root, fall back to parent
        if not (root / "themes").is_dir() and (root.parent / "themes").is_dir():
            root = root.parent
    themes_dir = root / "themes"
    if not themes_dir.is_dir():
        return []
    return sorted(path for path in themes_dir.glob("*.css") if path.is_file())


def is_stock_theme(path):
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            head = handle.read(120)
    except OSError:
        return False
    return head.lstrip().startswith(STOCK_MARKER)


def _stock_version(path):
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            head = handle.read(120)
    except OSError:
        return None
    match = _VERSION_PATTERN.match(head.lstrip())
    return int(match.group(1)) if match else 0


def ensure_stock_themes(destination, root=None):
    """Install or refresh bundled stock themes; user imports (no stock marker) are left untouched."""
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    installed = []
    for source in stock_theme_sources(root):
        target = destination / source.name
        if target.exists() and not is_stock_theme(target):
            continue
        if target.exists():
            # Both versions can be None: `_stock_version` returns it when the
            # file cannot be read at all, and an unreadable target used to
            # reach the comparison below as None, aborting startup with
            # `TypeError: '>=' not supported between 'NoneType' and 'int'`.
            # An unreadable *target* is refreshed; an unreadable *source*
            # cannot be copied, so it is left alone.
            source_version = _stock_version(source)
            if source_version is None:
                continue
            target_version = _stock_version(target)
            if target_version is not None and target_version >= source_version:
                continue
        try:
            shutil.copy2(source, target)
            sidecar = source.with_suffix(".json")
            if sidecar.is_file():
                shutil.copy2(sidecar, target.with_suffix(".json"))
        except OSError:
            # A theme the user cannot overwrite (read-only install, permission
            # denied) is a cosmetic miss, not a reason to abort startup.
            continue
        installed.append(target.stem)
    return installed
