"""RetroAchievements account, matching, and progress."""

import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from backend_io import atomic_write_text, read_limited
from state_store import secure_text_write


SYSTEM_NAMES = {
    "nes": ("Nintendo Entertainment System", "NES/Famicom"),
    "nintendo entertainment system": ("Nintendo Entertainment System", "NES/Famicom"),
    "snes": ("Super Nintendo Entertainment System", "SNES/Super Famicom"),
    "super nintendo entertainment system": ("Super Nintendo Entertainment System", "SNES/Super Famicom"),
    "game boy": ("Game Boy",),
    "game boy color": ("Game Boy Color",),
    "game boy advance": ("Game Boy Advance",),
    "nintendo 64": ("Nintendo 64",),
    "arcade": ("Arcade",),
    "sega genesis": ("Mega Drive",),
    "mega drive": ("Mega Drive",),
    "master system": ("Master System",),
    "game gear": ("Game Gear",),
    "atari 2600": ("Atari 2600",),
    "atari 7800": ("Atari 7800",),
    "atari lynx": ("Atari Lynx",),
    "pc engine": ("PC Engine",),
    "turbografx-16": ("PC Engine",),
    "playstation": ("PlayStation",),
    "sony playstation": ("PlayStation",),
    "ps1": ("PlayStation",),
    "gamecube": ("GameCube",),
    "nintendo gamecube": ("GameCube",),
    "wii": ("Wii",),
    "nintendo wii": ("Wii",),
    "wiiware": ("Wii",),
    "nintendo wiiware": ("Wii",),
}
RAW_MD5 = {
    "game boy", "game boy color", "game boy advance", "sega genesis",
    "mega drive", "master system", "game gear", "atari 2600",
    "playstation", "sony playstation", "ps1",
}


def api_get(endpoint, params, credentials, opener=urlopen):
    query = urlencode({**params, "y": credentials["api_key"]})
    request = Request(
        f"https://retroachievements.org/API/{endpoint}?{query}",
        headers={"User-Agent": "OpenBox/1"},
    )
    try:
        with opener(request, timeout=20) as response:
            return json.loads(read_limited(response, 8 * 1024 * 1024))
    except HTTPError as error:
        if error.code in (401, 403):
            raise ValueError("RetroAchievements rejected those credentials.") from None
        # The request URL carries ``y=<web API key>``; re-raising the HTTPError
        # would attach that URL (and the key) to every traceback and log line.
        raise ValueError(f"RetroAchievements request failed (HTTP {error.code}).") from None
    except URLError as error:
        raise ValueError(f"RetroAchievements request failed: {error.reason}") from None


def load_credentials(directory):
    try:
        data = json.loads((Path(directory) / "retroachievements.json").read_text(encoding="utf-8"))
        if data.get("username") and data.get("api_key"):
            return data
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    from env_config import retroachievements_from_env
    return retroachievements_from_env()


def save_credentials(directory, username, api_key, fetch=api_get):
    # The values arrive from an HTTP form; ``null`` used to raise AttributeError
    # from ``.strip()`` before the "required" message could run.
    credentials = {"username": str(username or "").strip(), "api_key": str(api_key or "").strip()}
    if not all(credentials.values()):
        raise ValueError("RetroAchievements username and web API key are required.")
    profile = fetch("API_GetUserProfile.php", {"u": credentials["username"]}, credentials)
    if not profile.get("User"):
        raise ValueError("RetroAchievements rejected those credentials.")
    path = Path(directory) / "retroachievements.json"
    secure_text_write(path, json.dumps(credentials))
    return profile


MAX_ROM_BYTES = 512 * 1024 * 1024


def _as_rom_bytes(data, *, source="archive"):
    """Coerce ROM bytes from an archive reader into ``bytes``.

    A 7z reader can hand back ``None`` (empty entry) or a stream object, and
    ``len(data)``/``data.startswith(...)`` on either raised TypeError out of
    matching instead of reporting an unusable ROM.
    """
    if isinstance(data, str):
        raise ValueError(f"The {source} produced text instead of ROM data.")
    if isinstance(data, (bytearray, memoryview)):
        return bytes(data)
    if not isinstance(data, bytes):
        raise ValueError(f"The {source} produced no usable ROM data.")
    return data


def rom_data(path):
    from pkg.parity.parity_premium import archive_rom_bytes

    path = Path(path)
    if path.suffix.casefold() in {".zip", ".7z"}:
        data = _as_rom_bytes(archive_rom_bytes(path))
        if len(data) > MAX_ROM_BYTES:
            raise ValueError("ROM file is too large for hashing.")
        return data
    try:
        size = path.stat().st_size
    except OSError as error:
        raise FileNotFoundError(f"Could not stat ROM file: {path}") from error
    if size > MAX_ROM_BYTES:
        raise ValueError("ROM file is too large for hashing.")
    data = path.read_bytes()
    if len(data) > MAX_ROM_BYTES:
        raise ValueError("ROM file is too large for hashing.")
    return data


def _m3u_disc(path):
    """The first existing disc referenced by a playlist, resolved beside it."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as error:
        raise FileNotFoundError(f"Could not read playlist: {path}") from error
    for line in lines:
        candidate = line.strip()
        if not candidate or candidate.startswith("#"):
            continue
        if len(candidate) >= 2 and candidate[0] == candidate[-1] and candidate[0] in {'"', "'"}:
            candidate = candidate[1:-1]
        disc = Path(candidate)
        if not disc.is_absolute():
            disc = path.parent / disc
        if disc.is_file():
            return disc
    raise ValueError("The M3U playlist does not reference an existing disc image.")


def _run_hash_tool(argv):
    if shutil.which(argv[0]) is None:
        raise ValueError(f"{argv[0]} is required to hash this game's format.")
    try:
        completed = subprocess.run(
            argv, capture_output=True, text=True, timeout=120, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"{argv[0]} could not hash this game.") from error
    if completed.returncode:
        detail = (completed.stderr or completed.stdout).strip().splitlines()
        raise ValueError(detail[0] if detail else f"{argv[0]} could not hash this game.")
    return completed.stdout


def _chd_data(path):
    """Extract a CHD's first data track and return its bytes.

    RetroAchievements hashes the disc image data, not the CHD container. The
    playlist-style extraction keeps multi-track discs deterministic: the first
    FILE entry is the track RA expects.
    """
    with TemporaryDirectory(prefix="openbox-chd-") as directory:
        cue = Path(directory) / "disc.cue"
        _run_hash_tool(["chdman", "extractcd", "-i", str(path), "-o", str(cue)])
        first = None
        try:
            for line in cue.read_text(encoding="utf-8", errors="replace").splitlines():
                match = re.match(r'\s*FILE\s+"([^"]+)"', line, re.IGNORECASE)
                if match:
                    first = Path(directory) / match.group(1)
                    break
        except OSError as error:
            raise ValueError("chdman produced no usable cue sheet.") from error
        data_files = sorted(
            item for item in Path(directory).iterdir()
            if item.suffix.casefold() in {".bin", ".iso", ".img"}
        )
        inside_temp = bool(first) and first.resolve().parent == Path(directory).resolve()
        chosen = first if first and inside_temp and first.is_file() else (data_files[0] if data_files else None)
        if not chosen:
            raise ValueError("chdman produced no data track.")
        if chosen.stat().st_size > MAX_ROM_BYTES:
            raise ValueError("ROM file is too large for hashing.")
        return chosen.read_bytes()


def _dolphin_hash(path):
    """Return Dolphin's SHA-1 for an RVZ disc image."""
    output = _run_hash_tool(["dolphin-tool", "hash", "-a", "sha1", str(path)])
    match = re.search(r"\b([0-9a-fA-F]{40})\b", output)
    if not match:
        raise ValueError("dolphin-tool did not return a usable SHA-1 hash.")
    return match.group(1).casefold()


def _wad_hash(path):
    """Return the MD5 RetroAchievements uses for a WiiWare WAD.

    A WAD is not hashed as a flat file: the TMD table and each encrypted
    content are hashed separately, with the WAD's 0x40-byte alignment padding
    skipped. This mirrors rcheevos' rc_hash_wiiware so a WAD matches the same
    game as Dolphin does.
    """
    try:
        file_size = path.stat().st_size
    except OSError as error:
        raise FileNotFoundError(f"Could not stat WAD file: {path}") from error
    try:
        with path.open("rb") as handle:
            header = handle.read(0x40)
            if len(header) != 0x40 or header[4:8] != b"Is\x00\x00":
                raise ValueError("The file is not a WiiWare WAD.")
            cert_size = (int.from_bytes(header[8:12], "big") + 0x3F) & ~0x3F
            ticket_size = (int.from_bytes(header[16:20], "big") + 0x3F) & ~0x3F
            tmd_size = (int.from_bytes(header[20:24], "big") + 0x3F) & ~0x3F
            if tmd_size < 0x1E6:
                raise ValueError("The WAD title metadata is too short.")
            tmd_start = 0x40 + cert_size + ticket_size
            if tmd_start + tmd_size > file_size:
                raise ValueError("The WAD title metadata runs past the end of the file.")
            handle.seek(tmd_start)
            tmd = handle.read(tmd_size)
            if len(tmd) != tmd_size:
                raise ValueError("The WAD title metadata is truncated.")
            digest = hashlib.md5(tmd)
            content_count = int.from_bytes(tmd[0x1DE:0x1E0], "big")
            if content_count > 4096:
                raise ValueError("The WAD declares too many contents.")
            content_addr = tmd_start + tmd_size
            for index in range(content_count):
                entry = 0x1E4 + 8 + index * 0x24
                if entry + 8 > len(tmd):
                    raise ValueError("The WAD content table is truncated.")
                size_field = tmd[entry:entry + 8]
                if size_field[:4] == b"\x00\x00\x00\x00":
                    content_size = int.from_bytes(size_field[4:8], "big")
                    content_size = (content_size + 0x0F) & ~0x0F
                else:
                    content_size = MAX_ROM_BYTES
                hashed_size = min(content_size, MAX_ROM_BYTES)
                if content_addr + hashed_size > file_size:
                    raise ValueError("A WAD content runs past the end of the file.")
                handle.seek(content_addr)
                remaining = hashed_size
                while remaining:
                    chunk = handle.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError("A WAD content is truncated.")
                    digest.update(chunk)
                    remaining -= len(chunk)
                content_addr = (content_addr + content_size + 0x3F) & ~0x3F
            return digest.hexdigest()
    except OSError as error:
        raise ValueError(f"Could not read WAD file: {error}") from error


def game_hash(game):
    path = Path(game.get("path", ""))
    platform = str(game.get("platform", "")).casefold()
    if platform == "arcade":
        if not path.is_file():
            raise FileNotFoundError("The game path must be a local ROM file for automatic achievement matching.")
        return hashlib.md5(path.stem.encode()).hexdigest()
    if platform not in SYSTEM_NAMES:
        raise ValueError("Automatic matching is unavailable for this platform. Enter a RetroAchievements Game ID in Edit metadata.")
    if path.suffix.casefold() == ".m3u":
        path = _m3u_disc(path)
    if not path.is_file():
        raise FileNotFoundError("The game path must be a local ROM file for automatic achievement matching.")
    suffix = path.suffix.casefold()
    if suffix == ".rvz":
        if platform not in {"gamecube", "nintendo gamecube", "wii", "nintendo wii"}:
            raise ValueError("RVZ hashing is available for GameCube and Wii games only.")
        return _dolphin_hash(path)
    if suffix == ".wad":
        if platform not in {"wii", "nintendo wii", "wiiware", "nintendo wiiware"}:
            raise ValueError("WAD hashing is available for Wii and WiiWare games only.")
        return _wad_hash(path)
    if suffix == ".chd":
        if platform not in {"playstation", "sony playstation", "ps1"}:
            raise ValueError("CHD hashing is available for PlayStation games only.")
        data = _chd_data(path)
    else:
        data = rom_data(path)
    data = _as_rom_bytes(data, source="ROM")
    if platform in {"nes", "nintendo entertainment system"}:
        if data.startswith(b"NES\x1a"):
            data = data[16:]
    elif platform in {"snes", "super nintendo entertainment system"}:
        if len(data) % 8192 == 512:
            data = data[512:]
    elif platform == "atari 7800":
        if data.startswith(b"\x01ATARI7800"):
            data = data[128:]
    elif platform == "atari lynx":
        if data.startswith(b"LYNX\x00"):
            data = data[64:]
    elif platform in {"pc engine", "turbografx-16"}:
        if len(data) % (128 * 1024) == 512:
            data = data[512:]
    elif platform == "nintendo 64":
        if path.suffix.casefold() == ".v64":
            data = _swap_word_order(data, 2)
        elif path.suffix.casefold() == ".n64":
            data = _swap_word_order(data, 4)
    elif platform not in RAW_MD5 and platform != "arcade":
        raise ValueError("Automatic matching is unavailable for this platform. Enter a RetroAchievements Game ID in Edit metadata.")
    return hashlib.md5(data).hexdigest()


def cached(path, getter, max_age=604800):
    path = Path(path)
    try:
        if time() - path.stat().st_mtime < max_age:
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    data = getter()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data), mode=0o600)
    return data


def match_game(game, credentials, cache_directory, fetch=api_get):
    if str(game.get("ra_game_id", "")).isdigit():
        return int(game["ra_game_id"]), game.get("ra_hash", "")
    platform = str(game.get("platform", "")).casefold()
    targets = SYSTEM_NAMES.get(platform)
    if not targets:
        raise ValueError("This platform has no RetroAchievements system mapping. Enter a Game ID in Edit metadata.")
    systems = cached(
        Path(cache_directory) / "systems.json",
        lambda: fetch("API_GetConsoleIDs.php", {"a":1, "g":1}, credentials),
    )
    if not isinstance(systems, list):
        systems = []
    console = next((
        item for item in systems
        if isinstance(item, dict) and any(str(item.get("Name", "")).casefold() == name.casefold() for name in targets)
    ), None)
    if not console:
        raise ValueError("RetroAchievements did not return a matching system.")
    digest = game_hash(game)
    # ``console['ID']`` is a field from a remote API response, and it was being
    # interpolated straight into a cache filename. Line 175 already coerces the
    # sibling field with int(); do the same here so a non-numeric (or hostile)
    # value cannot place a file outside the cache directory. The value is also
    # the request parameter, so one coerced value is used for both.
    try:
        console_id = int(console["ID"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("RetroAchievements returned an unusable system ID.") from None
    games = cached(
        Path(cache_directory) / f"system-{console_id}.json",
        lambda: fetch("API_GetGameList.php", {"i": console_id, "h": 1, "f": 1}, credentials),
    )
    if not isinstance(games, list):
        games = []
    match = next((item for item in games if isinstance(item, dict) and digest in (item.get("Hashes") or [])), None)
    if not match:
        raise ValueError("This ROM hash is not linked to a RetroAchievements game.")
    # ``ID`` is a remote field: a null or a non-numeric value used to escape as
    # TypeError/ValueError from int() instead of the "unusable" message.
    matched_id = _int_field(match.get("ID"))
    if matched_id <= 0:
        raise ValueError("RetroAchievements returned an unusable game ID.")
    return matched_id, digest


def _swap_word_order(data, width):
    """Byte-swap each *width*-byte word in place and return ``bytes``.

    ``b"".join(data[i:i + w][::-1] for i in range(0, len(data), w))`` built one
    bytes object per word: a 32 MiB N64 ROM meant ~16 million temporaries and
    roughly 2 GB of peak RSS. One ``bytearray`` allocation does the same work.
    """
    swapped = bytearray(data)
    for index in range(0, len(swapped) - width + 1, width):
        swapped[index:index + width] = swapped[index:index + width][::-1]
    return bytes(swapped)


def _int_field(value, default=0):
    """Coerce a numeric API field; a JSON ``null`` used to reach ``int()``."""
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def game_progress(game_id, credentials, fetch=api_get):
    data = fetch(
        "API_GetGameInfoAndUserProgress.php",
        {"g":game_id, "u":credentials["username"], "a":1},
        credentials,
    )
    if not isinstance(data, dict):
        data = {}
    achievements = data.get("Achievements") or {}
    if isinstance(achievements, dict):
        achievements = list(achievements.values())
    elif not isinstance(achievements, list):
        achievements = []
    achievements = [item for item in achievements if isinstance(item, dict)]
    earned = _int_field(data.get("NumAwardedToUser"))
    earned_hardcore = _int_field(data.get("NumAwardedToUserHardcore"))
    total = _int_field(data.get("NumAchievements"), len(achievements))
    beaten = data.get("Beaten")
    if beaten in (None, ""):
        beaten = data.get("NumAwardedToUserBeaten")
    beaten_count = _int_field(beaten)
    return {
        "title": data.get("Title") or "",
        "earned": earned,
        "earned_hardcore": earned_hardcore,
        "total": total,
        "completion": data.get("UserCompletion") or "0%",
        "beaten": beaten_count,
        "mastered": bool(earned_hardcore >= total > 0),
        "achievements": [{
            "id": item.get("ID"),
            "title": item.get("Title") or "",
            "description": item.get("Description") or "",
            "points": item.get("Points") or 0,
            "badge": re.sub(r"[^A-Za-z0-9_-]", "", str(item.get("BadgeName") or "")),
            "earned": bool(item.get("DateEarned") or item.get("DateEarnedHardcore")),
            "hardcore": bool(item.get("DateEarnedHardcore")),
            "date_earned": item.get("DateEarned") or None,
            "date_earned_hardcore": item.get("DateEarnedHardcore") or None,
        } for item in achievements],
    }
