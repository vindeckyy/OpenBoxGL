#!/usr/bin/env python3
"""Fail unless a generated SBOM inventories the given artifact paths.

The macOS bundle SBOM is generated from the packager's inventory, and for two
releases that inventory was handed the ``Contents/Resources/openbox`` directory
instead of the ``.app``, so the two Mach-O binaries the archive actually ships
(``Contents/MacOS/OpenBox`` and ``Contents/MacOS/openbox-server``) were absent
from it. A test that only proves an SBOM was written cannot catch that, so the
packagers name the artifacts they expect here and this script fails closed when
one is missing or carries no SHA-256.

Usage:
  python3 scripts/verify_sbom_artifacts.py sbom.json \
      Contents/MacOS/OpenBox Contents/MacOS/openbox-server
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _sha256(component: dict) -> str:
    for entry in component.get("hashes") or []:
        if str(entry.get("alg", "")).upper() == "SHA-256":
            content = str(entry.get("content", "")).lower()
            if SHA256_RE.match(content):
                return content
    return ""


def inventory_problems(sbom: dict, required: list[str]) -> list[str]:
    """Problems with a CycloneDX document that lists ``required`` as artifacts."""
    components = {
        str(component.get("name", "")): component
        for component in sbom.get("components") or []
        if isinstance(component, dict)
    }
    problems = []
    for name in required:
        component = components.get(name)
        if component is None:
            problems.append(f"{name}: not in the SBOM inventory")
        elif component.get("type") != "file":
            problems.append(f"{name}: inventoried as {component.get('type')!r}, not a file")
        elif not _sha256(component):
            problems.append(f"{name}: inventoried without a SHA-256 hash")
    return problems


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2:
        print(
            "usage: verify_sbom_artifacts.py <sbom.json> <path> [<path> ...]",
            file=sys.stderr,
        )
        return 2
    sbom_path, required = Path(args[0]), args[1:]
    try:
        sbom = json.loads(sbom_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        print(f"{sbom_path}: {error}", file=sys.stderr)
        return 1
    if not isinstance(sbom, dict):
        print(f"{sbom_path}: not a CycloneDX object", file=sys.stderr)
        return 1
    problems = inventory_problems(sbom, required)
    if problems:
        for problem in problems:
            print(f"{sbom_path.name}: {problem}", file=sys.stderr)
        return 1
    print(f"{sbom_path.name}: inventories {len(required)} artifact(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
