#!/usr/bin/env python3
"""Plugin catalog pin gate: the online pin must describe the bundled catalog.

The catalog is fetched from a commit-pinned URL and verified against
``REMOTE_CATALOG_SHA256``. When that digest and the bundled
``plugins/catalog.json`` disagree, an online user and an offline user see
different plugin sets -- which is exactly how the pin spent several releases on
commit 566f57e2, whose catalog still listed only the legacy
``openbox.library-stats`` entry while the bundled file carried all three.

Both backends pin the same pair, so both files are checked here:

  * ``app/plugin_catalog.py``           (Python backend)
  * ``crates/openbox-plugins/src/catalog.rs``  (Rust backend)

The commit SHA itself cannot be verified offline; the digest can, and it is the
part that decides which catalog a user actually gets.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CATALOG = ROOT / "plugins" / "catalog.json"
SOURCES = {
    "app/plugin_catalog.py": re.compile(
        r'^REMOTE_CATALOG_SHA256 = "([0-9a-f]{64})"$', re.MULTILINE
    ),
    "crates/openbox-plugins/src/catalog.rs": re.compile(
        r'REMOTE_CATALOG_SHA256: &str =\s*\n\s*"([0-9a-f]{64})";'
    ),
}
URL_SOURCES = {
    "app/plugin_catalog.py": re.compile(r'^REMOTE_CATALOG = "([^"]+)"$', re.MULTILINE),
    "crates/openbox-plugins/src/catalog.rs": re.compile(r'pub const REMOTE_CATALOG: &str = "([^"]+)";'),
}
PINNED_COMMIT = re.compile(r"/OpenBoxGL/([0-9a-f]{40})/plugins/catalog\.json$")


def catalog_digest() -> str:
    return hashlib.sha256(CATALOG.read_bytes()).hexdigest()


def problems() -> list[str]:
    found: list[str] = []
    if not CATALOG.is_file():
        return [f"{CATALOG.relative_to(ROOT)}: missing"]
    digest = catalog_digest()
    for name, pattern in SOURCES.items():
        path = ROOT / name
        if not path.is_file():
            found.append(f"{name}: missing")
            continue
        text = path.read_text(encoding="utf-8")
        match = pattern.search(text)
        if not match:
            found.append(f"{name}: no REMOTE_CATALOG_SHA256 pin")
            continue
        if match.group(1) != digest:
            found.append(
                f"{name}: REMOTE_CATALOG_SHA256 is {match.group(1)} but "
                f"sha256(plugins/catalog.json) is {digest}"
            )
        url = URL_SOURCES[name].search(text)
        if not url:
            found.append(f"{name}: no REMOTE_CATALOG url")
        elif not PINNED_COMMIT.search(url.group(1)):
            found.append(
                f"{name}: REMOTE_CATALOG must pin a 40-hex commit, got {url.group(1)}"
            )
        elif "/master/" in url.group(1):
            found.append(f"{name}: REMOTE_CATALOG must not track a moving branch")
    return found


def main() -> int:
    found = problems()
    if found:
        print("FAIL: the plugin catalog pin does not match the bundled catalog")
        for problem in found:
            print("  " + problem)
        print(
            "  Re-pin both files to the commit whose plugins/catalog.json is "
            "byte-identical to the bundled one, then update REMOTE_CATALOG_SHA256."
        )
        return 1
    print(f"plugin catalog pin OK: {catalog_digest()} ({len(found)} problems)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
