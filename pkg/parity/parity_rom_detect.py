"""Layered ROM platform detection (issue #101), mirrored by ``crates/openbox-imports/src/rom_detect.rs``.

A disc extension (``.iso``, ``.bin``, ``.cue``...) is shared by several
systems, so the extension alone cannot say whether a file is a PSP, PS2 or
GameCube game. Detection runs three layers, first answer wins:

1. Header sniffing: a few bounded seek+read probes (GameCube/Wii magic, Sega
   disc signatures, the Xbox media header, ISO9660 PVD and root directory,
   CSO sector 16, the PBP ``PARAM.SFO``). A full image is never read.
2. Closest-parent folder hints: ES-DE / RetroDECK / OpenBox folder slugs,
   closest folder first, only when the system can own the extension.
3. Filename tags and PSP title ids (``[PS2]``, ``(GameCube)``, ``ULUS-10041``).

An unresolved disc returns an empty platform so the caller keeps its own
fallback ("Disc image", or the Setup Center's platform picker).

Archives (``.zip``/``.7z``/``.rar``) are listed without extraction: a single
console ROM inside is reported as ``archive_member`` with
``extract_archive=True``; MAME/arcade sets stay ``Arcade``.

Runtime stays stdlib-only (``struct``, ``zlib``, ``zipfile``).
"""

from __future__ import annotations

import re
import struct
import sys
import zipfile
import zlib
from pathlib import Path, PurePosixPath

from pkg.parity.parity_emulator_defs import match_extension

PSP = "PSP"
PS1 = "PlayStation"
PS2 = "PlayStation 2"
PS3 = "PlayStation 3"
VITA = "PlayStation Vita"
GAMECUBE = "GameCube"
WII = "Wii"
WIIWARE = "WiiWare"
WIIU = "Wii U"
DREAMCAST = "Sega Dreamcast"
SATURN = "Sega Saturn"
SEGA_CD = "Sega CD"
GENESIS = "Sega Genesis"
XBOX = "Xbox"
XBOX360 = "Xbox 360"
THREEDO = "3DO"
PC_ENGINE = "PC Engine"
ARCADE = "Arcade"

ARCHIVE_SUFFIXES = (".zip", ".7z", ".rar")
AMBIGUOUS_SUFFIXES = (".iso", ".bin", ".img", ".cue", ".chd", ".ciso", ".cso", ".pbp", ".wad", ".m3u")
SHEET_SUFFIXES = (".cue", ".m3u")

# Files that ride along inside ROM archives and never decide the platform.
SIDECAR_SUFFIXES = frozenset({
    ".txt", ".nfo", ".diz", ".md", ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".pdf",
    ".srm", ".sav", ".ips", ".bps", ".ups", ".cht", ".xml", ".json",
})

_DISC_PLATFORMS = frozenset({PSP, PS1, PS2, PS3, GAMECUBE, WII, XBOX, XBOX360, DREAMCAST, SATURN, SEGA_CD, THREEDO, PC_ENGINE})

# Which systems may own each ambiguous extension. A folder or filename hint
# outside this set is ignored, so a "psp" folder never relabels a Genesis .bin.
COMPATIBLE_PLATFORMS = {
    ".iso": frozenset({PSP, PS1, PS2, PS3, GAMECUBE, WII, XBOX, XBOX360, DREAMCAST, SATURN, SEGA_CD, THREEDO}),
    ".bin": frozenset({PS1, PS2, SATURN, SEGA_CD, DREAMCAST, GENESIS, "Atari 2600", "Atari 7800", THREEDO}),
    ".img": frozenset({PS1, PS2, SATURN, SEGA_CD, DREAMCAST}),
    ".cue": frozenset({PS1, PS2, SATURN, SEGA_CD, DREAMCAST, PC_ENGINE, THREEDO}),
    ".chd": frozenset({PS1, PS2, PSP, SATURN, SEGA_CD, DREAMCAST, PC_ENGINE, THREEDO}),
    ".ciso": frozenset({GAMECUBE, WII, PS2, PSP}),
    ".cso": frozenset({PSP, PS2}),
    ".pbp": frozenset({PSP, PS1}),
    ".wad": frozenset({WII, WIIWARE}),
    ".m3u": _DISC_PLATFORMS,
}

# Console ROM extensions recognized inside an archive. Anything else (chip
# dumps, .exe, unknown blobs) leaves the archive as an arcade set.
CONSOLE_ROM_PLATFORMS = {
    ".nes": "NES", ".sfc": "SNES", ".smc": "SNES", ".gba": "Game Boy Advance",
    ".gb": "Game Boy", ".gbc": "Game Boy Color", ".n64": "Nintendo 64", ".z64": "Nintendo 64",
    ".v64": "Nintendo 64", ".nds": "Nintendo DS", ".3ds": "Nintendo 3DS", ".3dsx": "Nintendo 3DS",
    ".cia": "Nintendo 3DS", ".cci": "Nintendo 3DS", ".cxi": "Nintendo 3DS",
    ".md": GENESIS, ".gen": GENESIS, ".smd": GENESIS, ".sms": "Sega Master System",
    ".sg": "Sega Master System", ".gg": "Sega Game Gear", ".pce": PC_ENGINE, ".sgx": PC_ENGINE,
    ".a26": "Atari 2600", ".a78": "Atari 7800", ".j64": "Atari Jaguar", ".jag": "Atari Jaguar",
    ".lnx": "Atari Lynx", ".ngp": "Neo Geo Pocket", ".ngc": "Neo Geo Pocket", ".vb": "Virtual Boy",
    ".vboy": "Virtual Boy", ".ws": "WonderSwan", ".wsc": "WonderSwan", ".d64": "Commodore 64",
    ".g64": "Commodore 64", ".t64": "Commodore 64", ".adf": "Amiga", ".ipf": "Amiga",
    ".mx1": "MSX", ".mx2": "MSX", ".rom": "MSX", ".gcm": GAMECUBE, ".gcz": GAMECUBE, ".rvz": GAMECUBE,
    ".wbfs": WII, ".wia": WII, ".wua": WIIU, ".wud": WIIU, ".wux": WIIU, ".nsp": "Nintendo Switch",
    ".xci": "Nintendo Switch", ".vpk": VITA, ".p8": "PICO-8", ".p8.png": "PICO-8",
    ".gdi": DREAMCAST, ".cdi": DREAMCAST, ".xiso": XBOX, ".xex": XBOX360,
    # Ambiguous discs: platform comes from the cascade, never from this table.
    ".iso": "", ".bin": "", ".img": "", ".cue": "", ".chd": "", ".ciso": "", ".cso": "",
    ".pbp": "", ".wad": "", ".m3u": "",
}

ARCADE_FOLDER_SLUGS = frozenset({
    "arcade", "mame", "fbneo", "fba", "finalburn", "finalburnneo", "neogeo", "cps", "cps1", "cps2", "cps3",
})

# Normalized folder slug -> platform. Keys are lower-case alphanumerics.
FOLDER_SLUGS = {
    **{slug: ARCADE for slug in ARCADE_FOLDER_SLUGS},
    "psp": PSP, "playstationportable": PSP, "pspminis": PSP,
    "psx": PS1, "ps1": PS1, "psone": PS1, "playstation": PS1, "playstation1": PS1,
    "ps2": PS2, "playstation2": PS2,
    "ps3": PS3, "playstation3": PS3,
    "psvita": VITA, "vita": VITA, "playstationvita": VITA,
    "gc": GAMECUBE, "gamecube": GAMECUBE, "ngc": GAMECUBE,
    "wii": WII, "wiiware": WIIWARE, "wiiu": WIIU,
    "dreamcast": DREAMCAST, "dc": DREAMCAST,
    "saturn": SATURN, "segasaturn": SATURN,
    "segacd": SEGA_CD, "megacd": SEGA_CD, "segamegacd": SEGA_CD,
    "genesis": GENESIS, "megadrive": GENESIS, "md": GENESIS, "segagenesis": GENESIS, "segamegadrive": GENESIS,
    "xbox": XBOX, "xbox360": XBOX360, "x360": XBOX360,
    "gba": "Game Boy Advance", "gameboyadvance": "Game Boy Advance",
    "gbc": "Game Boy Color", "gameboycolor": "Game Boy Color",
    "gb": "Game Boy", "gameboy": "Game Boy",
    "snes": "SNES", "sfc": "SNES", "superfamicom": "SNES", "supernintendo": "SNES",
    "nes": "NES", "famicom": "NES",
    "n64": "Nintendo 64", "nintendo64": "Nintendo 64",
    "nds": "Nintendo DS", "nintendods": "Nintendo DS",
    "3ds": "Nintendo 3DS", "n3ds": "Nintendo 3DS", "nintendo3ds": "Nintendo 3DS",
    "switch": "Nintendo Switch", "nintendoswitch": "Nintendo Switch",
    "atari2600": "Atari 2600", "atari7800": "Atari 7800",
    "atarijaguar": "Atari Jaguar", "jaguar": "Atari Jaguar", "atarilynx": "Atari Lynx", "lynx": "Atari Lynx",
    "mastersystem": "Sega Master System", "sms": "Sega Master System", "segamastersystem": "Sega Master System",
    "gamegear": "Sega Game Gear", "gg": "Sega Game Gear",
    "pcengine": PC_ENGINE, "pce": PC_ENGINE, "tg16": PC_ENGINE, "turbografx16": PC_ENGINE,
    "pcenginecd": PC_ENGINE, "tgcd": PC_ENGINE,
    "ngp": "Neo Geo Pocket", "ngpc": "Neo Geo Pocket", "neogeopocket": "Neo Geo Pocket",
    "virtualboy": "Virtual Boy", "vb": "Virtual Boy",
    "wonderswan": "WonderSwan", "wswan": "WonderSwan", "wonderswancolor": "WonderSwan", "wswanc": "WonderSwan",
    "c64": "Commodore 64", "commodore64": "Commodore 64", "amiga": "Amiga",
    "msx": "MSX", "msx2": "MSX", "pico8": "PICO-8", "3do": THREEDO,
}

# Folder names are split on these, never on "_" (temp dirs and slugs alike use it).
_FOLDER_SPLIT_RE = re.compile(r"[\s\-.,()\[\]{}&+]+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
MAX_FOLDER_DEPTH = 4

_TAG_RE = re.compile(r"[\[(]\s*(psp|ps2|ps1|psx|gc|gamecube|wii|dc|dreamcast|saturn|sega\s*cd)\s*[\])]", re.I)
_TAG_PLATFORMS = {
    "psp": PSP, "ps2": PS2, "ps1": PS1, "psx": PS1, "gc": GAMECUBE, "gamecube": GAMECUBE,
    "wii": WII, "dc": DREAMCAST, "dreamcast": DREAMCAST, "saturn": SATURN, "segacd": SEGA_CD,
}
PSP_SERIAL_PREFIXES = (
    "ULUS", "ULES", "ULJM", "ULJS", "UCUS", "UCES", "UCJM", "UCJS", "ULAS", "UCAS",
    "NPUH", "NPEH", "NPJH", "NPUG", "NPEG", "NPJG", "NPUZ", "NPEZ", "NPJZ",
)
_PSP_SERIAL_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:" + "|".join(PSP_SERIAL_PREFIXES) + r")[-_ ]?\d{5}(?!\d)", re.I
)
_PS1_DISC_ID_PREFIXES = ("SLUS", "SCUS", "SLES", "SCES", "SLPS", "SCPS", "SLPM", "SCED", "SIPS", "PAPX", "PCPX")

PS2_SIZE_THRESHOLD = 800 * 1024 * 1024
MAX_DIRECTORY_BYTES = 64 * 1024
MAX_SYSTEM_CNF_BYTES = 4 * 1024
MAX_SFO_BYTES = 64 * 1024
MAX_SHEET_BYTES = 64 * 1024
# A zip member is a forward-only inflate stream: probes past this offset are skipped.
MAX_STREAM_PROBE_OFFSET = 16 * 1024 * 1024
_CD_SYNC = b"\x00" + b"\xff" * 10 + b"\x00"


def _result(platform="", reason="", archive_member="", extract_archive=False):
    return {
        "platform": platform or "",
        "archive_member": archive_member or "",
        "extract_archive": bool(extract_archive),
        "reason": reason,
    }


# --------------------------------------------------------------------------- readers


class _Reader:
    """Random-access reads over a file object, bounded for inflate streams."""

    def __init__(self, handle, size, max_offset=None):
        self.handle = handle
        self.size = size
        self.max_offset = max_offset

    def read(self, offset, length):
        if offset < 0 or length <= 0:
            return b""
        if self.max_offset is not None and offset + length > self.max_offset:
            return b""
        try:
            self.handle.seek(offset)
            return self.handle.read(length)
        except (OSError, ValueError, zipfile.BadZipFile, zlib.error, EOFError, RuntimeError):
            return b""


class _CsoReader:
    """Decompressed view of a CISO/CSO image, one block at a time."""

    def __init__(self, inner, block_size, align, total_bytes, header_size=24):
        self.inner = inner
        self.block_size = block_size
        self.align = align
        self.size = total_bytes
        self.header_size = header_size
        self._cache = {}

    def _block(self, index):
        if index in self._cache:
            return self._cache[index]
        entries = self.inner.read(self.header_size + index * 4, 8)
        if len(entries) < 8:
            return b""
        first, second = struct.unpack("<II", entries)
        start = (first & 0x7FFFFFFF) << self.align
        end = (second & 0x7FFFFFFF) << self.align
        length = min(max(end - start, 0), self.block_size + 1024)
        raw = self.inner.read(start, length)
        if first & 0x80000000:
            data = raw[: self.block_size]
        else:
            try:
                data = zlib.decompressobj(-15).decompress(raw, self.block_size)
            except zlib.error:
                data = b""
        if len(self._cache) > 64:
            self._cache.clear()
        self._cache[index] = data
        return data

    def read(self, offset, length):
        if offset < 0 or length <= 0 or self.block_size <= 0:
            return b""
        out = bytearray()
        while len(out) < length:
            index, within = divmod(offset + len(out), self.block_size)
            block = self._block(index)
            if len(block) <= within:
                break
            out.extend(block[within : within + length - len(out)])
        return bytes(out)


def _open_cso(reader):
    header = reader.read(0, 24)
    if len(header) < 24 or header[:4] != b"CISO":
        return None
    header_size, total_bytes, block_size = struct.unpack_from("<IQI", header, 4)
    align = header[21]
    if block_size <= 0 or block_size > 0x100000 or total_bytes <= 0:
        return None
    return _CsoReader(reader, block_size, align, total_bytes, header_size=24 if header_size in (0, 24) else 24)


def _dolphin_ciso_platform(reader):
    """Dolphin's ``.ciso`` (block size >= 32 KiB, data after a 32 KiB map) holds a GC/Wii disc header."""
    header = reader.read(0, 8)
    if len(header) < 8 or header[:4] != b"CISO":
        return ""
    block_size = struct.unpack_from("<I", header, 4)[0]
    if block_size < 0x8000:
        return ""
    disc = reader.read(0x8000, 0x20)
    return _nintendo_disc_platform(disc)


# --------------------------------------------------------------------------- Layer 1


def _nintendo_disc_platform(head):
    if len(head) >= 0x20 and struct.unpack_from(">I", head, 0x1C)[0] == 0xC2339F3D:
        return GAMECUBE
    if len(head) >= 0x1C and struct.unpack_from(">I", head, 0x18)[0] == 0x5D1C9EA3:
        return WII
    if head[:4] == b"WBFS":
        return WII
    return ""


def _find_pvd(reader):
    """``(pvd, sector_size, data_offset)`` for a 2048-byte or raw 2352-byte image, else ``None``."""
    pvd = reader.read(0x8000, 2048)
    if len(pvd) >= 190 and pvd[:6] == b"\x01CD001":
        return pvd, 2048, 0
    if reader.read(0, 12) == _CD_SYNC:
        for data_offset in (24, 16):
            pvd = reader.read(16 * 2352 + data_offset, 2048)
            if len(pvd) >= 190 and pvd[:6] == b"\x01CD001":
                return pvd, 2352, data_offset
    return None


def _read_extent(reader, lba, length, sector_size, data_offset, cap):
    length = min(length, cap)
    out = bytearray()
    sector = lba
    while len(out) < length:
        chunk = reader.read(sector * sector_size + data_offset, min(2048, length - len(out)))
        if not chunk:
            break
        out.extend(chunk)
        sector += 1
    return bytes(out)


def _root_entries(reader, pvd, sector_size, data_offset):
    """``{NAME: (lba, size)}`` for the ISO9660 root directory, names upper-cased without ``;1``."""
    record = pvd[156:190]
    if len(record) < 34:
        return {}
    lba = struct.unpack_from("<I", record, 2)[0]
    size = struct.unpack_from("<I", record, 10)[0]
    data = _read_extent(reader, lba, size, sector_size, data_offset, MAX_DIRECTORY_BYTES)
    entries = {}
    position = 0
    while position < len(data):
        length = data[position]
        if length == 0:
            # Records never cross a sector; zero padding means "next sector".
            position = (position // 2048 + 1) * 2048
            continue
        entry = data[position : position + length]
        position += length
        if len(entry) < 33:
            break
        name_length = entry[32]
        raw_name = entry[33 : 33 + name_length]
        if raw_name in (b"\x00", b"\x01"):
            continue
        name = raw_name.decode("ascii", errors="ignore").split(";", 1)[0].rstrip(".").upper()
        if name:
            entries[name] = (struct.unpack_from("<I", entry, 2)[0], struct.unpack_from("<I", entry, 10)[0])
    return entries


def _iso9660_platform(reader, size):
    found = _find_pvd(reader)
    if found is None:
        return ""
    pvd, sector_size, data_offset = found
    system_id = pvd[8:40].upper()
    if b"PSP GAME" in system_id:
        return PSP
    entries = _root_entries(reader, pvd, sector_size, data_offset)
    if "PSP_GAME" in entries or "UMD_DATA.BIN" in entries:
        return PSP
    if "PS3_GAME" in entries or "PS3_DISC.SFB" in entries:
        return PS3
    if "DEFAULT.XEX" in entries:
        return XBOX360
    if "DEFAULT.XBE" in entries:
        return XBOX
    if "SYSTEM.CNF" in entries:
        lba, length = entries["SYSTEM.CNF"]
        text = _read_extent(reader, lba, length, sector_size, data_offset, MAX_SYSTEM_CNF_BYTES).upper()
        if b"BOOT2" in text:
            return PS2
        if b"BOOT" in text:
            return PS1
    if b"PLAYSTATION" in system_id:
        return PS2 if size and size > PS2_SIZE_THRESHOLD else PS1
    return ""


def _disc_image_platform(reader, size, suffix):
    head = reader.read(0, 0x40)
    platform = _nintendo_disc_platform(head)
    if platform:
        return platform
    if b"SEGA SEGAKATANA" in head:
        return DREAMCAST
    if b"SEGA SEGASATURN" in head:
        return SATURN
    if b"SEGADISCSYSTEM" in head:
        return SEGA_CD
    if reader.read(0x10000, 20) == b"MICROSOFT*XBOX*MEDIA":
        return XBOX
    if head[:7] == b"\x01\x5a\x5a\x5a\x5a\x5a\x01":
        return THREEDO
    if suffix == ".bin":
        cart = reader.read(0x100, 16)
        if cart.startswith((b"SEGA MEGA DRIVE", b"SEGA GENESIS", b"SEGA 32X")):
            return GENESIS
    return _iso9660_platform(reader, size)


def _sfo_fields(data):
    """``{KEY: str}`` for the string entries of a ``PARAM.SFO``."""
    fields = {}
    if len(data) < 20 or data[:4] != b"\x00PSF":
        return fields
    try:
        key_table, data_table, count = struct.unpack_from("<III", data, 8)
        for index in range(min(count, 256)):
            key_offset, fmt, length, _max, data_offset = struct.unpack_from("<HHIII", data, 20 + index * 16)
            key = data[key_table + key_offset :].split(b"\x00", 1)[0].decode("ascii", "ignore")
            if fmt in (0x0204, 0x0004):
                raw = data[data_table + data_offset : data_table + data_offset + length]
                fields[key] = raw.split(b"\x00", 1)[0].decode("utf-8", "ignore").strip()
    except struct.error:
        pass
    return fields


def _pbp_platform(reader):
    header = reader.read(0, 16)
    if len(header) < 16 or header[:4] != b"\x00PBP":
        return ""
    start, end = struct.unpack_from("<II", header, 8)
    if end <= start:
        return None
    fields = _sfo_fields(reader.read(start, min(end - start, MAX_SFO_BYTES)))
    category = fields.get("CATEGORY", "").upper()
    disc_id = fields.get("DISC_ID", "").upper()
    if category == "ME" or disc_id.startswith(_PS1_DISC_ID_PREFIXES):
        return PS1
    if category in {"UG", "MG", "EG", "HG"} or disc_id.startswith(PSP_SERIAL_PREFIXES):
        return PSP
    # A real EBOOT that names neither system: hints decide, then PSP.
    return None


def _sniff_reader(reader, size, suffix):
    """Layer 1 for one image. ``None`` means "this format defaults to PSP when nothing else answers"."""
    if suffix in (".cso", ".ciso"):
        cso = _open_cso(reader)
        if cso is not None:
            platform = _iso9660_platform(cso, cso.size)
            return platform or None
        return _dolphin_ciso_platform(reader) if suffix == ".ciso" else ""
    if suffix == ".pbp":
        return _pbp_platform(reader)
    if suffix == ".wad":
        head = reader.read(0, 8)
        if len(head) == 8 and head[:4] == b"\x00\x00\x00\x20" and head[4:6] in (b"Is", b"ib"):
            return WIIWARE
        return ""
    if suffix in (".iso", ".bin", ".img"):
        return _disc_image_platform(reader, size, suffix)
    return ""


def detect_disc_platform(path):
    """Layer 1 only: the platform a disc image's header names, or ``""``."""
    target = Path(path)
    suffix = _suffix(target.name)
    try:
        size = target.stat().st_size
        with open(target, "rb") as handle:
            platform = _sniff_reader(_Reader(handle, size), size, suffix)
    except OSError:
        return ""
    if platform is None:
        return PSP
    return platform


# --------------------------------------------------------------------------- Layers 2 & 3


def _normalize_slug(text):
    return _NON_ALNUM_RE.sub("", str(text).casefold())


def folder_slug_platform(name):
    """The platform one folder name names, or ``""``: whole name first, then longest token run."""
    full = _normalize_slug(name)
    if full in FOLDER_SLUGS:
        return FOLDER_SLUGS[full]
    tokens = [token for token in (_normalize_slug(part) for part in _FOLDER_SPLIT_RE.split(str(name))) if token]
    for width in range(len(tokens), 0, -1):
        for start in range(len(tokens) - width + 1):
            joined = "".join(tokens[start : start + width])
            if joined in FOLDER_SLUGS:
                return FOLDER_SLUGS[joined]
    return ""


def folder_platform(parent, compatible=None):
    """Closest-parent folder hint, at most ``MAX_FOLDER_DEPTH`` levels up.

    The closest compatible folder wins, so ``/PlayStation/PSP/game.iso`` is a
    PSP game: ``psp`` is checked before ``playstation``.
    """
    current = Path(parent) if parent else None
    for _ in range(MAX_FOLDER_DEPTH):
        if current is None or not current.name:
            break
        platform = folder_slug_platform(current.name)
        if platform and (compatible is None or platform in compatible):
            return platform
        current = current.parent if current.parent != current else None
    return ""


def is_arcade_folder(parent):
    """True when the closest recognized parent folder is an arcade one."""
    current = Path(parent) if parent else None
    for _ in range(MAX_FOLDER_DEPTH):
        if current is None or not current.name:
            break
        platform = folder_slug_platform(current.name)
        if platform:
            return platform == ARCADE
        current = current.parent if current.parent != current else None
    return False


def filename_platform(*names, compatible=None):
    """Bracket/paren tags and PSP title ids in any of *names*, or ``""``."""
    for name in names:
        text = str(name or "")
        if not text:
            continue
        if _PSP_SERIAL_RE.search(text) and (compatible is None or PSP in compatible):
            return PSP
        for match in _TAG_RE.finditer(text):
            platform = _TAG_PLATFORMS.get(_normalize_slug(match.group(1)), "")
            if platform and (compatible is None or platform in compatible):
                return platform
    return ""


def _hints(parent, names, suffix):
    compatible = COMPATIBLE_PLATFORMS.get(suffix)
    platform = folder_platform(parent, compatible)
    if platform:
        return platform, "folder"
    platform = filename_platform(*names, compatible=compatible)
    if platform:
        return platform, "filename"
    return "", ""


# --------------------------------------------------------------------------- helpers


_KNOWN_SUFFIXES = frozenset(CONSOLE_ROM_PLATFORMS) | frozenset(ARCHIVE_SUFFIXES)


def _suffix(name):
    """The longest known suffix of *name* (``.p8.png`` beats ``.png``), else its last suffix."""
    text = PurePosixPath(str(name).replace("\\", "/")).name.casefold()
    index = text.find(".")
    while index != -1:
        if text[index:] in _KNOWN_SUFFIXES:
            return text[index:]
        index = text.find(".", index + 1)
    return PurePosixPath(text).suffix


_SHEET_FILE_RE = re.compile(r'FILE\s+["\']?([^"\']+?)["\']?\s+\w+\s*$', re.I | re.M)


def _sheet_references(text, suffix):
    if suffix == ".cue":
        return [match.group(1).strip() for match in _SHEET_FILE_RE.finditer(text)]
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


def _cascade(reader_factory, suffix, parent, names, sheet_resolver=None):
    """Layers 1-3 for one ambiguous image. Returns ``(platform, reason)``."""
    default_psp = False
    if suffix in SHEET_SUFFIXES:
        if sheet_resolver is not None:
            platform = sheet_resolver()
            if platform:
                return platform, "sheet"
    else:
        sniffed = reader_factory() if reader_factory is not None else ""
        if sniffed is None:
            default_psp = True
        elif sniffed:
            return sniffed, "header"
    platform, reason = _hints(parent, names, suffix)
    if platform:
        return platform, reason
    if default_psp:
        return PSP, "header-default"
    return "", ""


def _file_sniffer(path, suffix):
    def sniff():
        try:
            size = path.stat().st_size
            with open(path, "rb") as handle:
                return _sniff_reader(_Reader(handle, size), size, suffix)
        except OSError:
            return ""

    return sniff


def _file_sheet_resolver(sheet, depth=0):
    def resolve():
        if depth > 3:
            return ""
        try:
            with open(sheet, "rb") as handle:
                text = handle.read(MAX_SHEET_BYTES).decode("utf-8", errors="replace")
        except OSError:
            return ""
        for reference in _sheet_references(text, sheet.suffix.casefold()):
            target = Path(reference.replace("\\", "/")) if "\\" in reference else Path(reference)
            target = target if target.is_absolute() else sheet.parent / target
            target_suffix = _suffix(target.name)
            if target_suffix in SHEET_SUFFIXES:
                platform = _file_sheet_resolver(target, depth + 1)()
            elif target_suffix in AMBIGUOUS_SUFFIXES:
                platform = _file_sniffer(target, target_suffix)()
                platform = PSP if platform is None else platform
            else:
                platform = CONSOLE_ROM_PLATFORMS.get(target_suffix, "")
            if platform:
                return platform
        return ""

    return resolve


_DEFAULT_MAP_CACHE: dict = {}


def default_extension_map():
    """Registry extensions plus the console table, lowest ``priority`` adapter first."""
    from pkg.parity.parity_emulator_defs import _registry, build_platform_by_extension

    key = id(_registry())
    cached = _DEFAULT_MAP_CACHE.get(key)
    if cached is None:
        cached = {**build_platform_by_extension(), **{k: v for k, v in CONSOLE_ROM_PLATFORMS.items() if v}}
        _DEFAULT_MAP_CACHE.clear()
        _DEFAULT_MAP_CACHE[key] = cached
    return cached


def _list_members(path):
    try:
        from archives import list_archive_members
    except ImportError:  # pragma: no cover - app/ not on sys.path
        app_dir = str(Path(__file__).resolve().parents[2] / "app")
        if app_dir not in sys.path:
            sys.path.insert(0, app_dir)
        from archives import list_archive_members
    return list_archive_members(path)


def _is_sidecar(name):
    lowered = name.casefold()
    if lowered.endswith(".p8.png"):
        return False
    return PurePosixPath(lowered).suffix in SIDECAR_SUFFIXES


def _member_sort_key(name):
    suffix = _suffix(name)
    if suffix == ".m3u":
        rank = 0
    elif suffix == ".cue":
        rank = 1
    elif suffix in (".gdi",):
        rank = 2
    elif suffix in (".bin", ".rom"):
        rank = 4
    else:
        rank = 3
    natural = [(0, int(part)) if part.isdigit() else (1, part) for part in re.split(r"(\d+)", name.casefold())]
    return (rank, name.count("/"), natural)


def choose_archive_member(members):
    """``(member, reason)`` for the console ROM an archive holds, or ``("", "arcade-set")``."""
    candidates = [name for name in members if not _is_sidecar(name)]
    if not candidates:
        return "", "arcade-empty"
    suffixes = [_suffix(name) for name in candidates]
    chips = sum(1 for suffix in suffixes if suffix in (".bin", ".rom"))
    has_sheet = any(suffix in SHEET_SUFFIXES for suffix in suffixes)
    if chips > 4 and not has_sheet:
        return "", "arcade-chip-dumps"
    recognized = [name for name, suffix in zip(candidates, suffixes, strict=True) if suffix in CONSOLE_ROM_PLATFORMS]
    if not recognized:
        return "", "arcade-set"
    return min(recognized, key=_member_sort_key), "archive-member"


class _ZipMemberSource:
    """Header and sheet reads from members of one open zip."""

    def __init__(self, package, members):
        self.package = package
        self.by_name = {name.casefold(): name for name in members}
        self._infos = {}
        for info in package.infolist():
            parts = [part for part in info.filename.replace("\\", "/").split("/") if part not in ("", ".")]
            self._infos["/".join(parts).casefold()] = info

    def sniffer(self, member, suffix):
        def sniff():
            info = self._infos.get(member.casefold())
            if info is None:
                return ""
            try:
                with self.package.open(info) as handle:
                    return _sniff_reader(_Reader(handle, info.file_size, MAX_STREAM_PROBE_OFFSET), info.file_size, suffix)
            except (OSError, RuntimeError, ValueError, zipfile.BadZipFile, zlib.error, NotImplementedError):
                return ""

        return sniff

    def sheet_resolver(self, member, depth=0):
        def resolve():
            info = self._infos.get(member.casefold())
            if info is None or depth > 3:
                return ""
            try:
                with self.package.open(info) as handle:
                    text = handle.read(MAX_SHEET_BYTES).decode("utf-8", errors="replace")
            except (OSError, RuntimeError, ValueError, zipfile.BadZipFile, zlib.error, NotImplementedError):
                return ""
            base = PurePosixPath(member).parent
            for reference in _sheet_references(text, _suffix(member)):
                target = str(base / reference.replace("\\", "/")) if str(base) != "." else reference.replace("\\", "/")
                target_suffix = _suffix(target)
                if target_suffix in SHEET_SUFFIXES:
                    platform = self.sheet_resolver(target, depth + 1)()
                elif target_suffix in AMBIGUOUS_SUFFIXES:
                    platform = self.sniffer(target, target_suffix)()
                    platform = PSP if platform is None else platform
                else:
                    platform = CONSOLE_ROM_PLATFORMS.get(target_suffix, "")
                if platform:
                    return platform
            return ""

        return resolve


def _detect_archive(path, ext_map):
    parent = path.parent
    fallback = ext_map.get(_suffix(path.name), "") or ARCADE
    if is_arcade_folder(parent):
        return _result(ARCADE, "arcade-folder")
    members = _list_members(path)
    if not members:
        return _result(fallback, "archive-unreadable" if fallback != ARCADE else "arcade-empty")
    member, reason = choose_archive_member(members)
    if not member:
        return _result(ARCADE, reason)
    suffix = _suffix(member)
    member_name = PurePosixPath(member).name
    if suffix not in AMBIGUOUS_SUFFIXES:
        platform = CONSOLE_ROM_PLATFORMS.get(suffix) or ext_map.get(suffix, "")
        return _result(platform, "archive-member", member, True)
    names = (member_name, path.name)
    if path.suffix.casefold() == ".zip":
        try:
            with zipfile.ZipFile(path) as package:
                source = _ZipMemberSource(package, members)
                platform, layer = _cascade(
                    source.sniffer(member, suffix), suffix, parent, names, source.sheet_resolver(member)
                )
        except (OSError, zipfile.BadZipFile, RuntimeError, ValueError):
            platform, layer = _cascade(None, suffix, parent, names)
    else:
        platform, layer = _cascade(None, suffix, parent, names)
    if not platform and suffix == ".bin":
        # A lone .bin no layer recognizes is far more likely an arcade chip
        # dump than a console disc: keep the archive as the set it was.
        return _result(ARCADE, "arcade-unresolved-bin")
    return _result(platform, f"archive-{layer}" if layer else "archive-unresolved", member, True)


def detect_rom_platform(path, ext_map=None, inspect_archives=True):
    """Detect one ROM's platform.

    Returns ``{"platform", "archive_member", "extract_archive", "reason"}``.
    ``platform`` is ``""`` for an ambiguous disc no layer could resolve; the
    caller keeps its own fallback. Unambiguous extensions return ``ext_map``'s
    platform untouched.
    """
    target = Path(path)
    ext_map = ext_map if ext_map is not None else default_extension_map()
    suffix = _suffix(target.name)
    if suffix in ARCHIVE_SUFFIXES:
        if not inspect_archives:
            return _result(ext_map.get(suffix, ""), "extension")
        return _detect_archive(target, ext_map)
    if suffix in AMBIGUOUS_SUFFIXES:
        sheet = _file_sheet_resolver(target) if suffix in SHEET_SUFFIXES else None
        platform, layer = _cascade(_file_sniffer(target, suffix), suffix, target.parent, (target.name,), sheet)
        return _result(platform, layer or "unresolved")
    matched = match_extension(target.name, ext_map)
    platform = ext_map.get(matched, "") if matched else ""
    return _result(platform, "extension" if platform else "unknown")


def is_ambiguous_suffix(name):
    return _suffix(name) in AMBIGUOUS_SUFFIXES


def is_archive_suffix(name):
    return _suffix(name) in ARCHIVE_SUFFIXES
