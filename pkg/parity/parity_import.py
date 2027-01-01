"""Import helpers for M3U, multi-platform folders, emulator recommendations, and ROM ranking."""

from __future__ import annotations

import collections
import configparser
import os
import re
import struct
import threading
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path, PurePosixPath
from backend_io import atomic_write_text
from pkg.platform_compat import IS_MACOS, display_name_for_file, join_command


EXTENSIONS_EXTRA = {
    ".m3u", ".cue", ".chd", ".wbfs", ".rvz", ".n64", ".z64", ".v64", ".nds",
    ".3ds", ".cia", ".pbp", ".vpk", ".xci", ".nsp", ".wad", ".ciso", ".gcm",
    ".gcz", ".wia", ".dol", ".elf", ".xex", ".iso",
}

PLATFORM_BY_EXTENSION_EXTRA = {
    ".nes": "NES", ".sfc": "SNES", ".smc": "SNES", ".gba": "Game Boy Advance",
    ".gb": "Game Boy", ".gbc": "Game Boy Color", ".n64": "Nintendo 64",
    ".z64": "Nintendo 64", ".v64": "Nintendo 64", ".nds": "Nintendo DS",
    ".3ds": "Nintendo 3DS", ".cia": "Nintendo 3DS", ".wbfs": "Wii",
    ".rvz": "GameCube", ".gcm": "GameCube", ".gcz": "GameCube", ".wia": "Wii",
    ".wad": "WiiWare", ".pbp": "PSP", ".vpk": "PlayStation Vita",
    ".xci": "Nintendo Switch", ".nsp": "Nintendo Switch", ".chd": "Disc image",
    ".cue": "Disc image", ".ciso": "Disc image", ".xex": "Xbox 360",
    ".iso": "Disc image", ".m3u": "Disc image",
}

from pkg.parity.parity_emulator_defs import PLATFORM_EMULATORS as _PLATFORM_EMULATORS  # noqa: E402
from pkg.parity.parity_emulator_defs import _parse_yaml  # noqa: E402
from pkg.parity.parity_emulator_defs import match_extension  # noqa: E402
from pkg.parity import parity_rom_detect as _rom_detect  # noqa: E402

PLATFORM_EMULATORS = _PLATFORM_EMULATORS


def _get_bios_hints(home=None):
    """Return BIOS hints for *home* (defaults to ``Path.home()``) with live paths.

    *home* is a parameter rather than a ``Path.home()`` call inside the body so a
    caller with its own home (a fake root in a test, or the ``home`` a route was
    handed) gets hints that already point there. The module-level ``BIOS_HINTS``
    still exists for importers that want the defaults, but it is a snapshot: the
    home it was built from is remembered in ``_BIOS_HINTS_HOME`` and used to
    rebase it, never re-read from the environment.
    """
    home = Path.home() if home is None else Path(home)
    if IS_MACOS:
        # Only folders upstream documents for macOS (ADR 0085). PCSX2 has no verified macOS folder, so it has no hint.
        library = home / "Library" / "Application Support"
        return {
            # github.com/stenzek/duckstation README: macOS user directory ~/Library/Application Support/DuckStation.
            "DuckStation": [("PSX BIOS (scph1001.bin)", library / "DuckStation" / "bios")],
            # rpcs3.net/faq: macOS RPCS3 data lives in ~/Library/Application Support/rpcs3; dev_flash sits beside dev_hdd0.
            "RPCS3": [("PS3 firmware (dev_flash)", library / "rpcs3" / "dev_flash")],
            # github.com/libretro/RetroArch/issues/14561: RetroArch keeps its files under ~/Documents/RetroArch.
            "RetroArch": [("System/BIOS directory", home / "Documents" / "RetroArch" / "system")],
        }
    return {
        "DuckStation": [
            ("PSX BIOS (scph1001.bin)", home / ".local/share/duckstation/bios"),
            ("PSX BIOS (scph1001.bin)", home / ".var/app/org.duckstation.DuckStation/data/duckstation/bios"),
        ],
        "PCSX2": [
            ("PS2 BIOS folder", home / ".config/PCSX2/bios"),
            ("PS2 BIOS folder", home / ".var/app/net.pcsx2.PCSX2/config/PCSX2/bios"),
        ],
        "RPCS3": [
            ("PS3 firmware (dev_flash)", home / ".config/rpcs3/dev_flash"),
            ("PS3 firmware (dev_flash)", home / ".var/app/net.rpcs3.RPCS3/config/rpcs3/dev_flash"),
        ],
        "RetroArch": [
            ("System/BIOS directory", home / ".config/retroarch/system"),
            ("System/BIOS directory", home / ".var/app/org.libretro.RetroArch/config/retroarch/system"),
        ],
    }


_BIOS_HINTS_HOME = Path.home()
BIOS_HINTS = _get_bios_hints(_BIOS_HINTS_HOME)


def _rebase_bios_hint(path, home):
    """Move one frozen hint path onto *home*, or return it unchanged.

    The old substitution was ``str(path).replace(str(Path.home()), str(home))``,
    which corrupted every hint when ``Path.home()`` was ``"/"`` (root and
    container environments): the separator matched everywhere inside the path
    and produced things like ``/tmp/fakehomehome/tmp/fakehome/...``. Rebasing on
    path components cannot do that, and a hint that is not under the snapshot
    home is simply left alone instead of being rewritten by substring.
    """
    path = Path(path)
    try:
        relative = path.relative_to(_BIOS_HINTS_HOME)
    except ValueError:
        return path
    return Path(home) / relative


# Underscore is a word character, so \b does not split Shenmue_CD1. A letter
# boundary still refuses the "side" inside Hillside.
DISC_RE = re.compile(
    r"[\s._-]*(?:\(|\[)?(?<![A-Za-z0-9])(?:disc|disk|cd|dvd|side)\s*([0-9a-d]+)"
    r"(?:\s+of\s+\d+)?(?:\)|\])?\s*$",
    re.I,
)
_DISC_WORD_RE = re.compile(r"(?<![A-Za-z0-9])(?:disc|disk|cd|dvd|side)(?![A-Za-z])", re.I)


def recommend_emulators(platform: str):
    items = PLATFORM_EMULATORS.get(platform, [])
    return [{"app_id": app_id, "name": name, "platform": platform} for app_id, name in items]


def generated_m3u_dir() -> Path:
    from openbox import APP_DIR

    return APP_DIR / "generated"


def generate_m3u(disc_paths, output_path):
    output = Path(output_path)
    lines = []
    for path in disc_paths:
        path = Path(path)
        try:
            lines.append(str(path.relative_to(output.parent)))
        except ValueError:
            lines.append(str(path))
    atomic_write_text(output, "\n".join(lines) + "\n")
    return output


def _playlist_covers(path: Path, group) -> bool:
    """Does the playlist already list exactly these discs?

    Both sides go through ``_resolved_key``, so relative entries, absolute
    entries, and Windows-style separators compare equal to the scanned paths
    (RH-192).
    """
    listed = parse_m3u(path)
    if len(listed) != len(group):
        return False
    expected = {_resolved_key(item) for item in group}
    return all(_resolved_key(entry) in expected for entry in listed)


def _write_m3u_playlist(group, base, m3u_dir):
    """Write a multi-disc playlist, degrading gracefully on unwritable targets.

    Order: the requested directory (or the ROM dir beside the discs) first,
    then the generated playlist dir.  Returns the written ``Path`` or ``None``
    when every target rejects the write — callers then keep the first disc.

    An existing ``.m3u`` is never overwritten, and its presence stops the write
    entirely rather than falling through to the next directory.  The file may be
    hand-made, or stale from an earlier import, but either way it is the user's
    file and destroying it is unrecoverable.  Writing the same name somewhere
    else is worse than not writing: the scan only reads the ROM folder, so a
    playlist in the generated directory is never re-read, and the row would
    point at a file the user never asked for while the original is a second
    row of the same game.  Returning ``None`` makes the caller keep the group's
    first disc as the row's path, and the user's playlist is still scanned, so
    the ROM it references still imports.

    The generated directory is the one exception: a playlist there was written
    by us because the ROM folder is read-only, and the next scan finds the same
    discs again.  When it already covers the group it is reused, so the row's
    path stays stable instead of falling back to Disc 1 and importing the game
    a second time (RH-192).
    """
    targets = [Path(m3u_dir)] if m3u_dir is not None else [group[0].parent]
    generated = generated_m3u_dir()
    if generated not in targets:
        targets.append(generated)
    for directory in targets:
        candidate = directory / f"{base}.m3u"
        if candidate.exists():
            if directory == generated and _playlist_covers(candidate, group):
                return candidate
            return None
        try:
            directory.mkdir(parents=True, exist_ok=True)
            return generate_m3u(group, candidate)
        except OSError:
            continue
    return None


def _resolved_key(path: Path | str) -> str:
    """Normalized identity of a scanned/referenced path, never raising.

    ``resolve`` can fail on a broken symlink loop or an unreadable parent; an
    import must treat that path as "unresolved" rather than abort the scan.
    """
    target = path if isinstance(path, Path) else Path(path)
    try:
        return str(Path(os.path.normpath(target.resolve() if target.exists() else target)))
    except (OSError, RuntimeError, ValueError):
        return str(Path(os.path.normpath(target)))


def _sheet_reference(parent: Path, text: str) -> Path | None:
    """Resolve one M3U/CUE reference against the sheet's folder, or ``None``.

    Relative *and* absolute references are resolved. An absolute one used to be
    handed back verbatim, while the scan compares resolved paths: on macOS
    (``/var`` -> ``/private/var``) or a symlinked ROM folder the sheet's target
    therefore never matched the scanned file, and every disc the sheet named
    imported a second time.

    A sheet authored on Windows names its targets with ``\\``, which POSIX keeps
    as a literal character rather than a separator. The translated spelling is
    used when the literal one names nothing, so a file that really contains a
    backslash still wins.
    """
    raw = text.strip()
    if not raw:
        return None
    candidate = Path(raw)
    if os.sep == "/" and "\\" in raw:
        literal = parent / candidate
        try:
            exists = literal.exists()
        except (OSError, ValueError):
            exists = False
        if not exists:
            candidate = Path(raw.replace("\\", "/"))
    try:
        # ``parent / absolute`` is ``absolute`` in pathlib, so one expression
        # covers both shapes and both end up resolved.
        return (parent / candidate).resolve()
    except (OSError, RuntimeError, ValueError):
        return parent / candidate


def write_unique_m3u(discs, base, directory):
    """Write ``<base>.m3u`` into *directory* under a name no other file uses.

    The Setup Center commits multi-disc playlists straight into the generated
    directory, so a playlist the user already has -- or a second game in the same
    commit with the same base name -- must not be overwritten: ``Game (2).m3u`` is
    used instead. Returns the written path.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r'[\\/:*?"<>|]+', " ", str(base or "")).strip(" .") or "playlist"
    for index in range(1, 1000):
        name = f"{stem}.m3u" if index == 1 else f"{stem} ({index}).m3u"
        candidate = directory / name
        if candidate.exists():
            continue
        return generate_m3u(discs, candidate)
    raise OSError(f"Could not find a free playlist name in {directory}")


def parse_m3u(m3u_path: Path | str) -> list[Path]:
    """Safely parse an M3U file, returning referenced paths resolved relative to the M3U."""
    path = Path(m3u_path)
    if not path.is_file():
        return []
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    entries = []
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        target = _sheet_reference(path.parent, line)
        if target is not None:
            entries.append(target)
    return entries


def parse_cue(cue_path: Path | str) -> list[Path]:
    """Safely parse a CUE sheet, returning referenced FILE target paths."""
    path = Path(cue_path)
    if not path.is_file():
        return []
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    entries = []
    # The file type token after the name is BINARY in most sheets, but
    # MOTOROLA, WAVE and AIFF are all valid and appear in mixed-mode and
    # legacy tooling. Matching only BINARY let those sheets' data files
    # through as a second import of the same game.
    for match in re.finditer(r'FILE\s+["\']?([^"\']+)["\']?\s+(\w+)', content, re.I):
        target = _sheet_reference(path.parent, match.group(1))
        if target is not None:
            entries.append(target)
    return entries


def _disc_base(path: Path | str) -> str:
    p = path if isinstance(path, Path) else Path(path)
    stem = p.stem
    cleaned = DISC_RE.sub("", stem).strip(" ._-\t")
    return display_name_for_file(cleaned or stem)


DISC_TOKENS = ("disc", "disk", "cd", "dvd", "side")


def _natural_name_key(name: str) -> list[tuple[int, object]]:
    """Sort key ordering ``Disk 2`` before ``Disk 10``.

    A plain casefold sort put ``Disk 10.adf`` first, so every 10+ disc set
    generated an ``.m3u`` whose disc order was wrong (PP-240).
    """
    return [
        (0, int(token)) if token.isdigit() else (1, token)
        for token in re.split(r"(\d+)", str(name).casefold())
    ]


def group_multi_disc(paths: Iterable[Path | str]) -> list[list[Path]]:
    groups: dict[tuple[Path, str, str], list[Path]] = {}
    singles: list[Path] = []
    for p in paths:
        path = p if isinstance(p, Path) else Path(p)
        name = path.name
        idx = name.rfind(".")
        if idx != -1:
            stem = name[:idx]
            suffix = name[idx:].casefold()
        else:
            stem = name
            suffix = ""
        stem_lower = stem.casefold()
        if _DISC_WORD_RE.search(stem_lower) is None:
            singles.append(path)
            continue
        match = DISC_RE.search(stem)
        if not match:
            singles.append(path)
            continue
        base = stem[:match.start()].strip(" ._-\t").casefold() or stem_lower
        key = (path.parent, base, suffix)
        groups.setdefault(key, []).append(path)
    result: list[list[Path]] = []
    for paths_group in groups.values():
        if len(paths_group) > 1:
            result.append(sorted(paths_group, key=lambda p: _natural_name_key(p.name)))
        else:
            singles.extend(paths_group)
    result.extend([[path] for path in singles])
    return result



def _parallel_scandir(
    folder: Path | str,
    extensions_set: Iterable[str],
    max_workers: int | None = None,
    progress_callback: Callable | None = None,
    *,
    recursive: bool = True,
) -> list[Path]:
    """Parallel multi-core directory crawler using os.scandir and worker pool.

    ``recursive=False`` reads only the top level: the Setup Center asks
    "Scan subfolders recursively? Yes / Top level only" and sends the answer, so
    the scanner has to be able to stay put.
    """
    root = Path(folder).expanduser()
    if not root.is_dir():
        raise ValueError(f"Folder does not exist: {folder}")

    ext_set = {
        ext.casefold() if ext.startswith(".") else f".{ext.casefold()}"
        for ext in extensions_set
    }

    found_paths: list[Path] = []
    found_lock = threading.Lock()

    seen_dirs: set[str] = set()
    try:
        seen_dirs.add(os.path.realpath(str(root)))
    except OSError:
        seen_dirs.add(str(root))

    dirs_queue: collections.deque[str] = collections.deque([str(root)])
    queue_lock = threading.Lock()
    cv = threading.Condition(queue_lock)
    active_workers = 0
    done = False

    workers_count = max_workers or min(16, max(2, (os.cpu_count() or 2) * 2))

    def worker_loop():
        nonlocal active_workers, done
        while True:
            with cv:
                while not dirs_queue and not done:
                    if active_workers == 0:
                        done = True
                        cv.notify_all()
                        break
                    cv.wait(timeout=0.05)
                if done and not dirs_queue:
                    break
                if not dirs_queue:
                    continue
                current_dir = dirs_queue.popleft()
                active_workers += 1

            child_dirs: list[str] = []
            child_files: list[Path] = []
            try:
                with os.scandir(current_dir) as it:
                    for entry in it:
                        try:
                            # Follow symlinked subdirectories: a
                            # `roms/snes -> /mnt/nas/snes` link was skipped while
                            # symlinked *files* were followed. `seen_dirs` already
                            # holds realpaths, so following it is loop-safe
                            # (RH-192).
                            if entry.is_dir(follow_symlinks=True):
                                try:
                                    real_path = os.path.realpath(entry.path)
                                except OSError:
                                    real_path = entry.path
                                with queue_lock:
                                    if real_path not in seen_dirs:
                                        seen_dirs.add(real_path)
                                        child_dirs.append(entry.path)
                            elif entry.is_file(follow_symlinks=True):
                                # The longest declared suffix wins, so an
                                # exported PICO-8 cartridge matches ".p8.png"
                                # while a cover image does not match ".png".
                                if match_extension(entry.name, ext_set):
                                    child_files.append(Path(entry.path))
                        except OSError:
                            continue
            except OSError:
                pass

            with cv:
                if child_dirs and recursive:
                    dirs_queue.extend(child_dirs)
                    cv.notify_all()
                active_workers -= 1
                if active_workers == 0 and not dirs_queue:
                    done = True
                    cv.notify_all()

            if child_files:
                with found_lock:
                    found_paths.extend(child_files)
                    if progress_callback:
                        try:
                            progress_callback(found_count=len(found_paths))
                        except Exception:
                            pass

    threads = [threading.Thread(target=worker_loop, daemon=True) for _ in range(workers_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    return sorted(found_paths, key=lambda p: (str(p.parent), p.name.casefold()))


def _sheet_platform(
    sheet: Path,
    platform_map: dict[str, str],
    fallback: str,
    targets: list[Path] | None = None,
) -> str:
    """Resolve the platform a disc sheet's row should carry.

    A sheet only describes its targets, and the useful platform is whatever
    maps to a real emulator. Redump-style sets chain a playlist to cue sheets
    to disc images, so a playlist's targets are followed through the sheets
    they name. A sheet whose targets map to nothing keeps the fallback.
    ``targets`` lets the caller hand over the parse it already did, since the
    exclusion pass reads every sheet anyway.
    """
    pending = [(sheet, targets)]
    seen: set[Path] = set()
    # Header, folder and filename detection first (issue #101): a cue naming a
    # .bin used to inherit whatever the alphabetically first definition
    # claimed for .bin, so every PS2/Saturn/Sega CD cue landed on PlayStation.
    try:
        detected = _rom_detect.detect_rom_platform(sheet, platform_map, inspect_archives=False)["platform"]
    except (OSError, ValueError):
        detected = ""
    if detected:
        return detected
    while pending:
        current, current_targets = pending.pop(0)
        if current in seen:
            continue
        seen.add(current)
        # Only sheets are ever queued: the seed is one, and a target is
        # appended below only when its own suffix is a sheet.
        if current_targets is None:
            current_targets = (
                parse_cue(current) if current.suffix.casefold() == ".cue" else parse_m3u(current)
            )
        for target in current_targets:
            matched = match_extension(target.name, platform_map)
            mapped = platform_map.get(matched) if matched else None
            if mapped and target.suffix.casefold() not in (".cue", ".m3u"):
                return mapped
            if target.suffix.casefold() in (".cue", ".m3u"):
                pending.append((target, None))
    return fallback


def _emit_progress(progress_callback: Callable | None, **event) -> None:
    if not progress_callback:
        return
    try:
        progress_callback(**event)
    except Exception:
        pass


def detect_import_platform(
    path: Path,
    platform_map: dict[str, str],
    fallback: str,
    *,
    inspect_archives: bool = True,
) -> tuple[str, dict]:
    """``(platform, archive_fields)`` for one scanned file (issue #101).

    Only a shared disc extension or an archive is detected; every other file
    keeps *fallback*, its extension's platform. An unresolved disc keeps the
    fallback too ("Disc image", or the map's own guess). A console ROM found
    inside an archive reports ``archive_member`` + ``extract_archive``.
    """
    name = path.name
    if not (_rom_detect.is_ambiguous_suffix(name) or _rom_detect.is_archive_suffix(name)):
        return fallback, {}
    try:
        found = _rom_detect.detect_rom_platform(path, platform_map, inspect_archives=inspect_archives)
    except (OSError, ValueError):
        return fallback, {}
    platform = found.get("platform") or ""
    member = found.get("archive_member") or ""
    fields = {}
    if found.get("extract_archive") and member:
        fields = {"archive_member": member, "extract_archive": True}
        if not platform:
            matched = match_extension(PurePosixPath(member).name, platform_map)
            platform = platform_map.get(matched or "", "") or "Disc image"
    return platform or fallback, fields


def import_multi_platform(
    folder: Path | str,
    extensions_set: Iterable[str],
    platform_map: dict[str, str],
    progress_callback: Callable | None = None,
    *,
    write_m3u: bool = True,
    m3u_dir: Path | None = None,
    recursive: bool = True,
    inspect_archives: bool = True,
) -> list[dict]:
    """Scan *folder* into library rows, one per game.

    ``progress_callback`` receives keyword events. The legacy keys
    (``found_count`` while scanning, ``processed_count``/``total_count`` while
    importing) are kept, and every event also carries ``phase``
    (``"scanning"``/``"importing"``), ``source_path``, ``current_path``,
    ``current_title``, ``current`` and ``total``.
    """
    folder = Path(folder).expanduser()
    if not folder.is_dir():
        raise ValueError(f"Folder does not exist: {folder}")
    source_path = str(folder)

    def scan_progress(found_count=0, **_ignored):
        _emit_progress(
            progress_callback,
            found_count=found_count,
            phase="scanning",
            source_path=source_path,
            current_path="",
            current_title="",
            current=found_count,
            total=0,
        )

    found = _parallel_scandir(
        folder, extensions_set, progress_callback=scan_progress if progress_callback else None, recursive=recursive
    )

    # A .m3u or a .cue sheet points at the files it describes, so those
    # targets are imported through their sheet and not again on their own.
    # A cue and its .bin land in different platform buckets ("Disc image" vs
    # the adapter's own platform), so dedupe_ranked_imports cannot merge them:
    # without this the pair imports as two rows of the same game.
    referenced: set[str] = set()
    sheet_targets: dict[Path, list[Path]] = {}
    for path in found:
        suffix = path.suffix.casefold()
        if suffix == ".m3u":
            refs = parse_m3u(path)
        elif suffix == ".cue":
            refs = parse_cue(path)
        else:
            continue
        sheet_targets[path] = refs
        # Both sides of the comparison go through the same normalizer, so a sheet
        # that names its target with ".." segments (or a symlinked spelling) still
        # matches the scanned file and the disc is not imported twice.
        for ref in refs:
            referenced.add(_resolved_key(ref))
    filtered_found = [p for p in found if _resolved_key(p) not in referenced] if referenced else found

    additions = []
    now = datetime.now().isoformat(timespec="seconds")
    disc_groups = group_multi_disc(filtered_found)
    total_groups = len(disc_groups)

    for index, group in enumerate(disc_groups):
        if len(group) > 1:
            base = _disc_base(group[0])
            if write_m3u:
                m3u = _write_m3u_playlist(group, base, m3u_dir)
                if m3u is not None:
                    # The exclusion pass cached every sheet it read *before* this
                    # write. Leaving the stale entry in place makes _sheet_platform
                    # below resolve the platform from what the file used to point
                    # at, so a sheet we just generated over an old one reported
                    # "Disc image" instead of following its own disc images to the
                    # real platform. Refresh the entry with what was actually
                    # written -- the same list a re-parse would return.
                    sheet_targets[m3u] = [Path(item) for item in group]
                    path = m3u
                else:
                    path = group[0]
            else:
                path = group[0]
            name = base
        else:
            path = group[0]
            # Drop the whole matched suffix: "game.p8.png" is "game", not
            # "game.p8" (stem only removes the last component).
            matched = match_extension(path.name, platform_map)
            stem = path.name[: len(path.name) - len(matched)] if matched else path.stem
            name = display_name_for_file(stem)
        platform = platform_map.get(match_extension(path.name, platform_map) or "", "Imported")
        archive_fields: dict = {}
        # A sheet names a disc, but the emulator that matters is the one for
        # a file it points at: "Disc image" recommends nothing, so a sheet left
        # on it offers the user no suggestion. The group cannot be trusted for
        # this -- the sheet's own targets were excluded from the scan, and a
        # shipped playlist that was not written here is a group of one.
        if path.suffix.lower() in (".cue", ".m3u"):
            platform = _sheet_platform(path, platform_map, platform, sheet_targets.get(path))
        else:
            platform, archive_fields = detect_import_platform(
                path, platform_map, platform, inspect_archives=inspect_archives
            )
        additions.append({
            "name": name,
            "platform": platform,
            "genre": "",
            "path": str(path),
            "added_at": now,
            "discs": [str(item) for item in group] if len(group) > 1 else [],
            **archive_fields,
        })
        if progress_callback and (index % 10 == 0 or index == total_groups - 1):
            _emit_progress(
                progress_callback,
                processed_count=index + 1,
                total_count=total_groups,
                phase="importing",
                source_path=source_path,
                current_path=str(path),
                current_title=name,
                current=index + 1,
                total=total_groups,
            )
    return dedupe_ranked_imports(additions)


_ROM_TAGS_RE = re.compile(r"\(.*?\)|\[.*?\]")
_NON_ALPHANUM = re.compile(r"[^a-z0-9]+")


def _clean_rom_title(name: str) -> str:
    if "(" in name or "[" in name:
        cleaned = _ROM_TAGS_RE.sub(" ", name)
    else:
        cleaned = name
    norm = _NON_ALPHANUM.sub(" ", cleaned.casefold()).strip()
    return norm or _NON_ALPHANUM.sub(" ", name.casefold()).strip()


def dedupe_ranked_imports(additions: list[dict]) -> list[dict]:
    from pkg.parity.parity_premium import rank_rom_group

    buckets: dict[tuple[str, str], list[dict]] = {}
    title_cache: dict[str, str] = {}
    for item in additions:
        name = str(item.get("name", ""))
        norm_title = title_cache.get(name)
        if norm_title is None:
            norm_title = _clean_rom_title(name)
            title_cache[name] = norm_title
        key = (
            item.get("platform", ""),
            norm_title,
        )
        buckets.setdefault(key, []).append(item)
    result = []
    for items in buckets.values():
        if len(items) == 1:
            result.append(items[0])
            continue
        paths = [entry["path"] for entry in items]
        ranked = rank_rom_group(paths)
        best = ranked[0] if ranked else paths[0]
        winner = next((entry for entry in items if entry["path"] == best), items[0])
        winner["version_candidates"] = ranked
        result.append(winner)
    return result




def import_scummvm(home=None, path=None):
    """Import ScummVM's configured games.

    *path* is the custom folder (or ``scummvm.ini``) the Setup Center prompts
    for. It is tried in addition to the default locations, because a portable
    install keeps its ini anywhere the user likes.
    """
    home = Path(home or Path.home())
    ini_paths = [
        home / ".config/scummvm/scummvm.ini",
        home / ".var/app/org.scummvm.ScummVM/config/scummvm/scummvm.ini",
    ]
    if path:
        custom = Path(path).expanduser()
        candidates = [custom] if custom.suffix.casefold() == ".ini" else [
            custom / "scummvm.ini",
            custom / ".config/scummvm/scummvm.ini",
        ]
        # The explicit choice wins: the user picked this folder on purpose.
        ini_paths = candidates + [item for item in ini_paths if item not in candidates]
    games = []
    for ini_path in ini_paths:
        if not ini_path.is_file():
            continue
        parser = configparser.ConfigParser()
        parser.read(ini_path)
        for section in parser.sections():
            if section in {"scummvm", "cloud"}:
                continue
            description = parser.get(section, "description", fallback=section)
            path = parser.get(section, "path", fallback="")
            games.append({
                "name": description,
                "platform": "ScummVM",
                "genre": "Adventure",
                "path": path or str(ini_path),
                # `join_command` quotes the target: a section name with a space or a
                # quote used to split into several arguments (or inject scummvm flags).
                "launch": join_command(["scummvm", "--", section]),
                "source": "scummvm",
                "scummvm_id": section,
                "added_at": datetime.now().isoformat(timespec="seconds"),
            })
        if games:
            break
    return games


def _read_sfo_title(param_sfo: Path, fallback: str | None = None) -> str:
    """The ``TITLE`` in a PSP/PS3/Vita ``PARAM.SFO``, or *fallback*.

    The default fallback is the containing folder's name, which is right for
    RPCS3 (``<game>/PARAM.SFO``) but wrong for Vita3K: its manifest lives at
    ``<game>/sce_sys/param.sfo``, so the parent is literally ``"sce_sys"`` --
    a title no one wants, and one that also hid the real folder name from the
    title resolver. Callers pass the game folder explicitly.
    """
    fallback = param_sfo.parent.name if fallback is None else fallback
    try:
        data = param_sfo.read_bytes()
        if data[0:4] != b"\x00PSF":
            return fallback
        key_table, data_table, entry_count = struct.unpack_from("<III", data, 8)
        for index in range(entry_count):
            key_offset, data_fmt, data_len, data_max, data_offset = struct.unpack_from(
                "<HHIII", data, 20 + index * 16
            )
            key = data[key_table + key_offset:].split(b"\x00", 1)[0].decode("utf-8", "ignore")
            if key == "TITLE" and data_fmt in {0x0204, 0x0402}:
                raw = data[data_table + data_offset:data_table + data_offset + data_len]
                # PS3/Vita SFOs embed newlines to wrap a long title; a game name
                # is one line, and the line breaks reached the library verbatim.
                text = raw.split(b"\x00", 1)[0].decode("utf-8", "ignore")
                cleaned = text.replace("\r", " ").replace("\n", " ").strip()
                return cleaned or fallback
    except (OSError, struct.error, ValueError):
        pass
    return fallback


RPCS3_CONFIG_DIRS = (
    Path(".config") / "rpcs3",
    Path(".var") / "app" / "net.rpcs3.RPCS3" / "config" / "rpcs3",
    # rpcs3.net/faq: the macOS build keeps its data (games.yml, dev_hdd0) in
    # ~/Library/Application Support/rpcs3 -- the same folder ``_get_bios_hints``
    # already knows about for the firmware.
    Path("Library") / "Application Support" / "rpcs3",
)
RPCS3_GAME_PATH_KEYS = ("path", "Path", "game", "Game")
_RPCS3_ABSOLUTE_RE = re.compile(r"^(?:/|~|[A-Za-z]:[\\/])")
# One ``key: value`` pair as the fallback YAML parser hands it back when it
# flattens a ``- path: /games/ps3`` list item into the string "path: /games/ps3".
# A mapping needs whitespace after the colon, so a Windows ``C:\games`` stays a
# scalar, exactly like PyYAML reads it.
_RPCS3_MAPPING_ITEM_RE = re.compile(r"^([A-Za-z_][\w .-]{0,40}?)\s*:\s+(.+)$")


def _rpcs3_looks_like_path(text):
    return isinstance(text, str) and bool(_RPCS3_ABSOLUTE_RE.match(text.strip()))


def _rpcs3_path_value(value):
    if isinstance(value, dict):
        for key in RPCS3_GAME_PATH_KEYS:
            candidate = value.get(key)
            if _rpcs3_looks_like_path(candidate):
                return candidate.strip()
        return ""
    if _rpcs3_looks_like_path(value):
        return value.strip()
    if isinstance(value, str):
        # Without PyYAML (the AppImage and Windows zip run without it) the
        # fallback parser can be handed ``- path: /games/ps3`` already flattened
        # to the string "path: /games/ps3". Discarding that string lost the
        # whole entry, so the ``key: value`` shape is unwrapped here as well.
        split = _RPCS3_MAPPING_ITEM_RE.match(value.strip())
        if split is not None and _rpcs3_looks_like_path(split.group(2)):
            return split.group(2).strip()
    return ""


def _rpcs3_yaml_payload(path, errors):
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        errors.append(f"{path}: {error}")
        return None
    try:
        return _parse_yaml(text)
    except Exception as error:  # malformed YAML must skip the file, never abort the scan
        errors.append(f"{path}: {error}")
        return None


def _rpcs3_yaml_paths(path, payload):
    """Return the game paths an RPCS3 ``games.yml`` or ``config.yml`` declares.

    ``games.yml`` maps a game path to its metadata (or, in older layouts,
    carries a ``path`` value), while ``config.yml`` keeps a ``games:`` list or
    mapping. Anything that does not look path-shaped is ignored rather than
    imported as a bogus entry.
    """
    paths = []
    if path.name.casefold() == "games.yml":
        if isinstance(payload, dict):
            for key, value in payload.items():
                if _rpcs3_looks_like_path(key):
                    paths.append(key.strip())
                candidate = _rpcs3_path_value(value)
                if candidate:
                    paths.append(candidate)
        elif isinstance(payload, list):
            paths.extend(candidate for candidate in map(_rpcs3_path_value, payload) if candidate)
        return paths
    games = payload.get("games") if isinstance(payload, dict) else None
    if isinstance(games, dict):
        for key, value in games.items():
            candidate = _rpcs3_path_value(value)
            if candidate:
                paths.append(candidate)
            elif _rpcs3_looks_like_path(key):
                paths.append(key.strip())
    elif isinstance(games, list):
        paths.extend(candidate for candidate in map(_rpcs3_path_value, games) if candidate)
    return paths


def _rpcs3_sfo_path(folder, errors):
    """The ``PARAM.SFO`` of one RPCS3 game folder, or ``None``.

    An installed game (``dev_hdd0/game/<ID>``) keeps its manifest at the top of
    the folder, but an external *Blu-ray folder* dump -- the JB layout RPCS3 also
    registers in ``games.yml`` -- keeps it one level down in ``PS3_GAME/``:
    ``<dump>/PS3_GAME/PARAM.SFO``. Only probing ``<dump>/PARAM.SFO`` rejected
    every one of those dumps with "no PARAM.SFO found".
    """
    for candidate in (folder / "PARAM.SFO", folder / "PS3_GAME" / "PARAM.SFO"):
        try:
            if candidate.is_file():
                return candidate
        except OSError as error:
            errors.append(f"{candidate}: {error}")
            return None
    return None


def _rpcs3_game(path, errors):
    """Return ``(real_path, game)`` for one external entry, or ``None``."""
    text = os.path.expandvars(os.path.expanduser(str(path)))
    expanded = Path(text)
    try:
        expanded.stat()
    except OSError as error:
        errors.append(f"{expanded}: {error}")
        return None
    if expanded.is_dir():
        sfo = _rpcs3_sfo_path(expanded, errors)
        if sfo is None:
            errors.append(f"{expanded}: no PARAM.SFO found")
            return None
        # A JB dump's manifest belongs to PS3_GAME/, so the title's fallback has
        # to be the dump folder, never "PS3_GAME".
        name = _read_sfo_title(sfo, fallback=expanded.name)
    elif expanded.is_file() and expanded.suffix.casefold() == ".iso":
        name = expanded.stem
    else:
        errors.append(f"{expanded}: not a PlayStation 3 game folder or ISO")
        return None
    try:
        real = os.path.realpath(expanded)
    except OSError as error:
        errors.append(f"{expanded}: {error}")
        return None
    return real, {
        "name": name,
        "platform": "PlayStation 3",
        "genre": "",
        "path": str(expanded),
        # A PS3 folder under ``~/PS3 Games/`` has a space in it; the unquoted form split
        # the path into several arguments and never launched.
        "launch": join_command(["rpcs3", str(expanded)]),
        "source": "rpcs3",
        "added_at": datetime.now().isoformat(timespec="seconds"),
    }


def _rpcs3_scan_root(root, errors):
    """Append every game folder directly under *root* (a dev_hdd0/game or a dump dir)."""
    found = []
    try:
        entries = sorted(root.iterdir())
    except OSError as error:
        errors.append(f"{root}: {error}")
        return found
    for folder in entries:
        try:
            if folder.is_dir() and _rpcs3_sfo_path(folder, errors) is not None:
                found.append(folder)
        except OSError as error:
            errors.append(f"{folder}: {error}")
    return found


def import_rpcs3_hdd(home=None, errors=None, path=None):
    """Import installed games, external folders, and ISOs from RPCS3.

    The ``dev_hdd0/game`` scan stays the primary source. RPCS3 also records
    games installed outside the virtual HDD (and ISOs) in ``games.yml`` or the
    ``games:`` list of ``config.yml``, so both are read for the native, Flatpak,
    and macOS (``~/Library/Application Support/rpcs3``) config directories. An
    inaccessible entry is reported and skipped; one bad path never aborts the
    scan.
    """
    home = Path(home or Path.home())
    errors = errors if errors is not None else []
    candidates = []
    if path:
        # The custom folder the Setup Center prompts for: a dump root, a
        # ``dev_hdd0/game`` stand-in, or one game folder.
        custom = Path(path).expanduser()
        if custom.is_dir() and _rpcs3_sfo_path(custom, errors) is not None:
            candidates.append(custom)
        elif custom.is_dir():
            candidates.extend(_rpcs3_scan_root(custom, errors))
        else:
            errors.append(f"{custom}: not a PlayStation 3 game folder")
    roots = [
        home / ".config/rpcs3/dev_hdd0/game",
        home / ".var/app/net.rpcs3.RPCS3/config/rpcs3/dev_hdd0/game",
        home / "Library/Application Support/rpcs3/dev_hdd0/game",
    ]
    for root in roots:
        if not root.is_dir():
            continue
        try:
            entries = sorted(root.iterdir())
        except OSError as error:
            errors.append(f"{root}: {error}")
            continue
        for folder in entries:
            sfo = folder / "PARAM.SFO"
            try:
                if folder.is_dir() and sfo.is_file():
                    candidates.append(folder)
            except OSError as error:
                errors.append(f"{folder}: {error}")

    for config_dir in RPCS3_CONFIG_DIRS:
        for name in ("games.yml", "config.yml"):
            path = home / config_dir / name
            if not path.is_file():
                continue
            payload = _rpcs3_yaml_payload(path, errors)
            if payload is None:
                continue
            candidates.extend(_rpcs3_yaml_paths(path, payload))

    games = []
    seen = set()
    for candidate in candidates:
        item = _rpcs3_game(candidate, errors)
        if item is None:
            continue
        real, game = item
        if real in seen:
            continue
        seen.add(real)
        games.append(game)
    return games


def import_vita3k(home=None, path=None):
    home = Path(home or Path.home())
    roots = ([Path(path).expanduser()] if path else []) + [
        home / ".local/share/Vita3K/Vita3K/ux0/app",
        home / ".config/Vita3K/ux0/app",
        home / ".var/app/org.vita3k.Vita3K/data/Vita3K/Vita3K/ux0/app",
    ]
    games = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            folders = sorted(root.iterdir())
        except OSError:
            continue
        for folder in folders:
            if not folder.is_dir():
                continue
            sfo = folder / "sce_sys" / "param.sfo"
            try:
                has_sfo = sfo.is_file()
            except OSError:
                has_sfo = False
            # Parsed once, not twice: `_read_sfo_title` reads the whole file.
            # `fallback=folder.name` because the SFO's own parent is `sce_sys`.
            title = _read_sfo_title(sfo, fallback=folder.name) if has_sfo else folder.name
            entry = {
                "title": title,
                "title_id": folder.name,
                "metadata": {"Title": title},
            }
            from pkg.parity.parity_premium import resolve_vita_title
            title = resolve_vita_title(entry)
            games.append({
                "name": title,
                "platform": "PlayStation Vita",
                "genre": "",
                "path": str(folder),
                "source": "vita3k",
                "added_at": datetime.now().isoformat(timespec="seconds"),
            })
        if games:
            break
    return games


def detect_dependencies(emulator_name, home=None):
    home = Path.home() if home is None else Path(home)
    hints = [(label, _rebase_bios_hint(path, home)) for label, path in BIOS_HINTS.get(emulator_name, [])]
    required, missing = [], []
    for label, path in hints:
        path = Path(path)
        try:
            found = path.is_file() or (path.is_dir() and any(path.iterdir()))
        except OSError:
            found = False
        entry = {"name": label, "path": str(path), "found": bool(found)}
        required.append(entry)
        if not found:
            missing.append(entry)
    return {"required": required, "missing": missing}
