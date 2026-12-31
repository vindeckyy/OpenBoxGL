#!/usr/bin/env python3
"""Verify the version string in updates.py matches every published spot.

The version is declared once, in updates.py. README badge, metainfo latest
release, PARITY.md lead paragraph, support/security policy, Flathub checklist,
and the bug report template must all agree or the release would ship with
stale version claims. CI runs this on every push and release.

Run directly: python3 scripts/check_version_sync.py
"""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 1.15 (ADR 0060): the What's New title hardcoded the version in every
# locale and kept advertising 1.11 through two releases because this script did
# not read the locale files. The string is now a template; these guard it.
# The pattern matches any hardcoded release number, not only 1.x: a translated
# "OpenBox 3.2" used to sail past the old 1\.\d+ guard.
LOCALE_HARDCODED_VERSION_RE = re.compile(r"OpenBox\s+(\d+\.\d+)")
# Release numbers a locale may name on purpose: migration prose that describes
# what an *older* OpenBox did ("OpenBox 2.1 serves /api/v2 only", "OpenBox 3.0
# ... OpenBox 2.1"). These are history, not a claim about the shipped version,
# so they are enumerated here instead of being rewritten into templates. Any
# other hardcoded number, including the current release, fails the gate.
LOCALE_HISTORICAL_VERSIONS = frozenset({"2.1", "3.0"})

# 3.2.1 (IN-37): the macOS and Windows hosts each carried their own
# NATIVE_HOST_VERSION literal, which sat at 1.13.1 while the app shipped 3.2.x
# and printed that stale number into openbox-native.log. The literal is the
# compile-time value a hand build reports, so it has to track the one declared
# version like every other surface below.
NATIVE_HOSTS = ("native/native_host_mac.m", "native/native_host_win.c")
NATIVE_HOST_VERSION_RE = re.compile(
    r'^#define NATIVE_HOST_VERSION\s+"([^"]*)"', re.MULTILINE
)


def hardcoded_locale_versions(content: str) -> list[str]:
    """Release numbers a locale hardcodes that are not historical prose."""
    return sorted({
        match.group(1)
        for match in LOCALE_HARDCODED_VERSION_RE.finditer(content)
        if match.group(1) not in LOCALE_HISTORICAL_VERSIONS
    })


def native_host_version(name: str) -> str | None:
    """The NATIVE_HOST_VERSION literal in one native host, or None."""
    path = ROOT / name
    if not path.is_file():
        return None
    found = NATIVE_HOST_VERSION_RE.search(path.read_text(encoding="utf-8"))
    return found.group(1) if found else None


def _doc_path(name: str) -> Path:
    # Support both flat (docs at root) and docs/ layout after reorg
    direct = ROOT / name
    if direct.is_file():
        return direct
    docs_path = ROOT / "docs" / name
    if docs_path.is_file():
        return docs_path
    return direct


def runtime_version():
    # Importing updates.py drags in no heavyweight dependencies; parse
    # the literal instead so this script works without importing the app.
    source = (ROOT / "app/updates.py").read_text(encoding="utf-8")
    match = re.search(r'^VERSION\s*=\s*"([^"]+)"', source, re.MULTILINE)
    if not match:
        print("updates.py: VERSION literal not found")
        return None
    return match.group(1)


def main() -> int:
    version = runtime_version()
    if not version:
        return 1
    print(f"declared version: {version}")
    failures = []

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    badge = re.search(r"img\.shields\.io/badge/Release-v([0-9.]+)", readme)
    if not badge or badge.group(1) != version:
        print(f"README.md: release badge is {badge.group(1) if badge else 'missing'}, expected {version}")
        failures.append("README badge")

    if f"Latest stable: v{version}" not in readme:
        print(f"README.md: latest stable link does not mention v{version}")
        failures.append("README latest stable")

    readme_version = re.search(r"^VERSION=([0-9.]+)", readme, re.MULTILINE)
    if not readme_version or readme_version.group(1) != version:
        print(f"README.md: installer VERSION is {readme_version.group(1) if readme_version else 'missing'}, expected {version}")
        failures.append("README installer VERSION")

    metainfo = (ROOT / "packaging/openbox.metainfo.xml").read_text(encoding="utf-8")
    latest = re.search(r'<release version="([0-9.]+)"', metainfo)
    if not latest or latest.group(1) != version:
        print(f"openbox.metainfo.xml: latest release is {latest.group(1) if latest else 'missing'}, expected {version}")
        failures.append("metainfo latest release")

    parity = _doc_path("PARITY.md").read_text(encoding="utf-8")
    parity_line = parity.splitlines()[2] if len(parity.splitlines()) > 2 else ""
    if f"**v{version}**" not in parity_line:
        print(f"PARITY.md: lead paragraph does not mention v{version}")
        failures.append("PARITY lead")

    bug_template = (ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml").read_text(encoding="utf-8")
    # The template used to carry v1.16.0 in its "current release is" sentence
    # while the placeholder below said v1.18.0, and the substring check below
    # was satisfied by the placeholder. The advertised release is now parsed
    # out of the sentence itself, so a stale claim fails the gate.
    advertised = re.search(r"current release is \[v([0-9.]+)\]", bug_template)
    if not advertised:
        print("bug_report.yml: no 'current release is [vX.Y.Z]' statement to verify")
        failures.append("bug report template")
    elif advertised.group(1) != version:
        print(f"bug_report.yml: advertises v{advertised.group(1)}, expected v{version}")
        failures.append("bug report template")
    if f"v{version}" not in bug_template:
        print(f"bug_report.yml: does not mention v{version}")
        failures.append("bug report template")

    version_surfaces = (
        ("SUPPORT.md", f"OpenBox {version}"),
        ("SECURITY.md", f"{'.'.join(version.split('.')[:2])}.x"),
        ("flathub-checklist.md", f"OpenBox {version}"),
    )
    for name, marker in version_surfaces:
        path = _doc_path(name)
        content = path.read_text(encoding="utf-8") if path.is_file() else ""
        if marker not in content:
            print(f"{name}: does not mention {marker}")
            failures.append(name)

    changelog = _doc_path("CHANGELOG.md").read_text(encoding="utf-8")
    if version not in changelog:
        print(f"CHANGELOG.md: no entry mentions {version}")
        failures.append("CHANGELOG")
    elif not re.search(rf"^## \[{re.escape(version)}\]", changelog, re.MULTILINE):
        print(f"CHANGELOG.md: no dated ## [{version}] section (entries may be stranded in [Unreleased])")
        failures.append("CHANGELOG section")

    docs_index = ROOT / "docs" / "README.md"
    if docs_index.is_file():
        docs_index_text = docs_index.read_text(encoding="utf-8")
        shipped = re.search(r"current shipped release is \*\*v([0-9.]+)\*\*", docs_index_text)
        if not shipped or shipped.group(1) != version:
            print(f"docs/README.md: current shipped release is {shipped.group(1) if shipped else 'missing'}, expected {version}")
            failures.append("docs README shipped release")


    release_notes_path = _doc_path("RELEASE_NOTES.md")
    if release_notes_path.is_file():
        release_notes = release_notes_path.read_text(encoding="utf-8")
        first_line = release_notes.splitlines()[0] if release_notes.splitlines() else ""
        expected_prefix = f"# OpenBox {version}"
        if not (
            first_line == expected_prefix
            or first_line.startswith(f"{expected_prefix}: ")
            or first_line.startswith(f"{expected_prefix} - ")
        ):
            print(f"RELEASE_NOTES.md: first line is {first_line!r}, expected '{expected_prefix}' (or '{expected_prefix}: <title>')")
            failures.append("RELEASE_NOTES heading")
        if f"...v{version}" not in release_notes and f"v{version}" not in release_notes:
            print(f"RELEASE_NOTES.md: compare link does not mention v{version}")
            failures.append("RELEASE_NOTES")

    sbom_script_path = ROOT / "scripts" / "gen_sbom.py"
    if sbom_script_path.is_file():
        sbom_script = sbom_script_path.read_text(encoding="utf-8")
        sbom_default = re.search(r'DEFAULT_VERSION\s*=\s*"([0-9.]+)"', sbom_script)
        if not sbom_default or sbom_default.group(1) != version:
            print(f"gen_sbom.py: fallback DEFAULT_VERSION is {sbom_default.group(1) if sbom_default else 'missing'}, expected {version}")
            failures.append("gen_sbom DEFAULT_VERSION")
    # 1.15 (ADR 0060): the What's New title used to hardcode the version in
    # every locale, so it kept advertising 1.11 through two releases while this
    # script never looked at the locale files. The string is now a template and
    # the client substitutes the live version; this guard stops it regressing.
    locales_dir = ROOT / "locales"
    for locale_path in sorted(locales_dir.glob("*.json")) if locales_dir.is_dir() else []:
        hardcoded = hardcoded_locale_versions(locale_path.read_text(encoding="utf-8"))
        if hardcoded:
            print(
                f"{locale_path.name}: contains a hardcoded OpenBox "
                f"{', '.join(hardcoded)} version string; "
                f"read the live version from the server payload instead"
            )
            failures.append(f"{locale_path.name} hardcoded version")

    for name in NATIVE_HOSTS:
        declared = native_host_version(name)
        if declared is None:
            print(f"{name}: no NATIVE_HOST_VERSION literal to verify")
            failures.append(f"{name} NATIVE_HOST_VERSION")
        elif declared != version:
            print(f"{name}: NATIVE_HOST_VERSION is {declared}, expected {version}")
            failures.append(f"{name} NATIVE_HOST_VERSION")

    # 2.0 (plan 16.3): the generated documents carry the version as well. They
    # are derived from the declared version, so a stale file means the release
    # was generated before the bump.
    generated = (
        ("docs/openapi.json", ("info", "version")),
        ("api_contracts.json", ("app_version",)),
        ("scripts/contracts/state.json", ("app_version",)),
    )
    for name, pointer in generated:
        path = ROOT / name
        if not path.is_file():
            print(f"{name}: missing")
            failures.append(name)
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            print(f"{name}: not valid JSON ({error})")
            failures.append(name)
            continue
        value = payload
        for key in pointer:
            value = value.get(key) if isinstance(value, dict) else None
        if value != version:
            print(f"{name}: version is {value}, expected {version}")
            failures.append(name)

    if failures:
        print(f"version sync failed: {', '.join(failures)}")
        return 1
    print("version sync ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
