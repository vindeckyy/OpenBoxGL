"""Optional ScreenScraper metadata/media provider (ADR 0022).

ScreenScraper (https://www.screenscraper.fr) is the emulation community's
per-ROM-hash scraping service. This module mirrors parity_igdb.py: pure
stdlib HTTP via urllib, credentials from ~/.env (never settings JSON),
polite rate limiting, and a local disk cache to respect quotas.

All network calls are user-triggered (search, hash-match, apply); nothing
here scrapes a whole library in the background.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import threading
import time
import zlib
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request

from backend_io import provider_urlopen as urlopen

from backend_io import atomic_write_text, read_limited
from env_config import ensure_env_loaded, env_value
from updates import VERSION

SS_ENDPOINT = "https://www.screenscraper.fr/api2"
# Name of the calling software; the API docs list softname on every request.
SS_SOFTNAME = f"OpenBox-{VERSION}"
SS_CACHE_TTL = 30 * 24 * 3600
_MIN_REQUEST_INTERVAL = 1.0
_HASH_SIZE_LIMIT = 512 * 1024 * 1024
_MAX_RETRIES = 3

_REQUEST_LOCK = threading.Lock()
_LAST_REQUEST = [0.0]

# OpenBox platform names -> ScreenScraper system ids (systems list subset;
# ids match ScreenScraper's public systems.php values). Platforms left out
# fall back to name-only search and system-less hash matching, which the
# service supports.
PLATFORM_SYSTEM_IDS = {
    "arcade": 11,
    "dreamcast": 23,
    "game boy": 9,
    "game boy advance": 12,
    "game boy color": 10,
    "gamecube": 13,
    "nes": 3,
    "nintendo 64": 14,
    "playstation": 2,
    "playstation 2": 15,
    "playstation 3": 65,
    "playstation vita": 68,
    "psp": 61,
    "sega saturn": 17,
    "scummvm": 123,
    "snes": 4,
    "switch": 225,
    "nintendo switch": 225,
    "wii": 16,
    "wii u": 18,
    "xbox": 29,
    "xbox 360": 32,
}

# LaunchBox-style region names -> ScreenScraper region codes.
REGION_CODES = {
    "world": "wor", "north america": "us", "europe": "eu", "japan": "jp",
    "australia": "au", "brazil": "br", "canada": "ca", "china": "cn",
    "france": "fr", "germany": "de", "italy": "it", "korea": "ko",
    "netherlands": "nl", "spain": "es", "sweden": "se", "united kingdom": "uk",
}

# ScreenScraper media types -> OpenBox media kinds.
MEDIA_TYPE_MAP = {
    "box2D": "cover", "boxback": "box_back", "boxspine": "box_spine",
    "box3D": "box_3d", "fanart": "fanart", "banner": "banner",
    "cart": "cart_front", "cart2": "cart_back", "disc": "disc",
    "image": "title_screen", "logo": "clear_logo", "flyer": "advertisement",
    "video": "video_snap", "manual": "manual",
}

# jeuInfos.php romtype is "rom" (one ROM file, archives included), "iso" (one disc
# image) or "dossier" (a folder). Any other format is sent as "rom".
_ISO_SUFFIXES = frozenset({".iso", ".gcm"})


def credentials():
    """Return (user, password, dev_id, dev_password) from ~/.env.

    The developer pair is required, not optional: the API docs list devid and
    devpassword as mandatory, and lookups without them are refused.
    """
    ensure_env_loaded()
    user = env_value("SCREENSCRAPER_USER", "OPENBOX_SCREENSCRAPER_USER")
    password = env_value("SCREENSCRAPER_PASSWORD", "OPENBOX_SCREENSCRAPER_PASSWORD")
    if not user or not password:
        raise ValueError("Set SCREENSCRAPER_USER and SCREENSCRAPER_PASSWORD in ~/.env to use ScreenScraper.")
    dev_id = env_value("SCREENSCRAPER_DEV_ID", "OPENBOX_SCREENSCRAPER_DEV_ID")
    dev_password = env_value("SCREENSCRAPER_DEV_PASSWORD", "OPENBOX_SCREENSCRAPER_DEV_PASSWORD")
    if not dev_id or not dev_password:
        raise ValueError(
            "Set SCREENSCRAPER_DEV_ID and SCREENSCRAPER_DEV_PASSWORD in ~/.env. "
            "ScreenScraper requires a developer ID and password for its API."
        )
    return user, password, dev_id, dev_password


def system_id_for_platform(platform):
    """Map an OpenBox platform name to a ScreenScraper system id (or None)."""
    key = str(platform or "").strip().casefold()
    return PLATFORM_SYSTEM_IDS.get(key)


def region_codes(region_priority):
    """Translate the settings.region_priority names to SS region codes."""
    codes = []
    for name in region_priority or []:
        code = REGION_CODES.get(str(name).strip().casefold())
        if code and code not in codes:
            codes.append(code)
    return codes or ["wor", "us", "eu", "jp"]


def _throttle():
    with _REQUEST_LOCK:
        wait = _MIN_REQUEST_INTERVAL - (time.monotonic() - _LAST_REQUEST[0])
        if wait > 0:
            time.sleep(wait)
        _LAST_REQUEST[0] = time.monotonic()


def _with_server_text(error):
    """Add the plain-text reason ScreenScraper sends with an HTTP error, if any."""
    try:
        reason = error.read(200).decode("utf-8", "replace").strip()
    except Exception:  # no readable body; the HTTP status stands alone
        reason = ""
    return f"{error} ({reason})" if reason else error


def ss_request(endpoint, params, *, timeout=30):
    """GET an api2 endpoint as JSON with credentials, throttling, and retries."""
    user, password, dev_id, dev_password = credentials()
    # Empty optional values are dropped rather than sent as blank parameters.
    query = {key: value for key, value in params.items() if value not in (None, "")}
    query.update({
        "devid": dev_id,
        "devpassword": dev_password,
        "softname": SS_SOFTNAME,
        "ssid": user,
        "sspassword": password,
        "output": "json",
    })
    url = f"{SS_ENDPOINT}/{endpoint}?{urlencode(query)}"
    last_error = None
    for attempt in range(_MAX_RETRIES):
        _throttle()
        try:
            request = Request(url, headers={"User-Agent": f"OpenBox/{VERSION}"})
            with urlopen(request, timeout=timeout) as response:
                body = read_limited(response, 8 * 1024 * 1024).decode("utf-8", "replace")
        except Exception as error:  # urllib raises HTTPError/URLError subclasses
            status = getattr(error, "code", 0)
            last_error = _with_server_text(error) if status else error
            if status and status not in (429, 500, 502, 503, 504):
                break
            # No trailing sleep after the last attempt: a provider that timed out
            # three times also cost the caller 4.5 s of pointless waiting (PP-246).
            if attempt + 1 < _MAX_RETRIES:
                time.sleep(1.5 * (attempt + 1))
            continue
        try:
            return json.loads(body)
        except ValueError:
            # Refusals such as "Erreur de login" arrive as plain text even with a 200.
            # They are final, so they are reported without retrying.
            detail = body.strip()[:200] or "empty response"
            raise ValueError(f"ScreenScraper request failed: {detail}") from None
    raise ValueError(f"ScreenScraper request failed: {last_error}")


# ── Disk cache ─────────────────────────────────────────────────────────────

def _cache_key(params):
    canonical = urlencode(sorted((str(k), str(v)) for k, v in params.items()))
    return hashlib.sha1(canonical.encode()).hexdigest()


def cache_get(cache_dir, params):
    path = Path(cache_dir) / "screenscraper" / f"{_cache_key(params)}.json"
    try:
        if path.is_file() and time.time() - path.stat().st_mtime < SS_CACHE_TTL:
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return None


def cache_put(cache_dir, params, payload):
    directory = Path(cache_dir) / "screenscraper"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        # Atomic and 0600: two concurrent writers of the same key used to leave a
        # truncated JSON file readable by other local users (PP-246).
        atomic_write_text(
            directory / f"{_cache_key(params)}.json",
            json.dumps(payload, ensure_ascii=False),
            mode=0o600,
        )
    except OSError:
        pass


def cache_size(cache_dir):
    directory = Path(cache_dir) / "screenscraper"
    if not directory.is_dir():
        return 0
    return sum(1 for item in directory.iterdir() if item.is_file())


def _object(payload):
    """The JSON object a request returned, or ``{}`` for arrays/nulls/scalars.

    A provider that answers with ``null`` or a list used to crash the caller on
    ``.get`` with an `AttributeError` (PP-246).
    """
    return payload if isinstance(payload, dict) else {}


# ── API operations ─────────────────────────────────────────────────────────

def user_info(cache_dir=None):
    """Credential + quota check via ssuserInfos.php."""
    # The cache key only; the call itself sends nothing beyond the login.
    params = {"endpoint": "ssuserInfos.php"}
    if cache_dir is not None:
        cached = cache_get(cache_dir, params)
        if cached is not None:
            return cached
    payload = ss_request("ssuserInfos.php", {})
    if cache_dir is not None:
        cache_put(cache_dir, params, payload)
    return payload


def search_games(name, system_id=None, limit=12):
    """Text search via jeuRecherche.php -> [{id, name, system_id, system_name, year}]."""
    name = str(name).strip()
    if not name:
        return []
    try:
        limit = min(50, max(1, int(limit)))
    except (TypeError, ValueError):
        limit = 12
    payload = ss_request("jeuRecherche.php", {"recherche": name, "systemeid": system_id or "", "st": 0})
    rows = _object(_object(payload).get("response")).get("jeux")
    results = []
    for row in (rows if isinstance(rows, list) else [])[:limit]:
        if not isinstance(row, dict):
            continue
        results.append({
            "id": row.get("id"),
            "name": row.get("name", ""),
            "system_id": row.get("systemid"),
            "system_name": row.get("systemname", ""),
            "year": str(row.get("year") or ""),
        })
    return results


def hash_rom(path):
    """Stream md5/sha1/crc of *path* (capped) for per-ROM-hash matching."""
    rom_path = Path(path)
    if not rom_path.is_file():
        raise ValueError(f"ROM file not found: {rom_path.name}")
    if rom_path.stat().st_size > _HASH_SIZE_LIMIT:
        raise ValueError("ROM file is too large to hash for scraping.")
    md5 = hashlib.md5()
    sha1 = hashlib.sha1()
    crc = 0
    with rom_path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            md5.update(chunk)
            sha1.update(chunk)
            crc = zlib.crc32(chunk, crc)
    return {"md5": md5.hexdigest(), "sha1": sha1.hexdigest(), "crc": f"{crc:08x}", "size": rom_path.stat().st_size}


def rom_type_for(path):
    return "iso" if Path(path).suffix.casefold() in _ISO_SUFFIXES else "rom"


def _rom_params(rom_path, hashes, hash_kinds=("md5", "sha1", "crc")):
    """Identify a ROM to jeuInfos.php by type, bare file name, size, and hashes.

    The API names the hashes md5, sha1 and crc, takes them with the size
    (romtaille), and refuses a file name that includes a directory.
    """
    params = {
        "romtype": rom_type_for(rom_path),
        "romnom": Path(rom_path).name,
        "romtaille": hashes["size"],
    }
    for kind in hash_kinds:
        params[kind] = hashes[kind].upper()
    return params


def game_info(game_id=None, *, rom_path=None, system_id=None, cache_dir=None):
    """Fetch one game's metadata via jeuInfos.php (by id or by ROM hash).

    Returns a normalized metadata dict with a `media` list of
    {kind, url, region, order} entries. Raises ValueError when the game
    is not found.
    """
    params = {}
    if game_id is not None:
        params["gameid"] = int(game_id)
    elif rom_path:
        params.update(_rom_params(rom_path, hash_rom(rom_path)))
    else:
        raise ValueError("game_info needs a game id or a ROM path.")
    if system_id:
        params["systemeid"] = int(system_id)
    if cache_dir is not None:
        cached = cache_get(cache_dir, params)
        if cached is not None:
            return _normalize_jeu(cached)
    payload = ss_request("jeuInfos.php", params)
    jeu = _object(_object(_object(payload).get("response")).get("jeu"))
    if not jeu:
        raise ValueError("Game not found on ScreenScraper.")
    if cache_dir is not None:
        cache_put(cache_dir, params, payload)
    return _normalize_jeu(payload)


def _text(node):
    if isinstance(node, dict):
        return str(node.get("text", "") or "").strip()
    return str(node or "").strip()


# ── ROM-hash confidence tiers (Flagship 2) ────────────────────────────────
# Auto-apply requires HASH_TIER_DUAL: two independent single-hash lookups
# (MD5-only and CRC32-only) that agree on the same ScreenScraper game id.
# Anything weaker stays review-only and is never auto-applied.
HASH_TIER_DUAL = "dual"
HASH_TIER_SINGLE = "single"
HASH_TIER_TITLE = "title"
HASH_TIER_NONE = "none"
HASH_AUTO_APPLY_TIERS = frozenset({HASH_TIER_DUAL})


def auto_apply_allowed(tier):
    """True only for confidence tiers at/above the auto-apply bar."""
    return tier in HASH_AUTO_APPLY_TIERS


def hash_lookup(rom_path, hashes, *, hash_kind, system_id=None, cache_dir=None):
    """Targeted jeuInfos lookup using exactly one local hash kind.

    hash_kind is "md5" or "crc"; *hashes* is a hash_rom() result so the ROM
    is only streamed once per confident_hash_match() call. Raises ValueError
    when ScreenScraper has no game for that hash.
    """
    if hash_kind not in ("md5", "crc"):
        raise ValueError("hash_kind must be 'md5' or 'crc'.")
    params = _rom_params(rom_path, hashes, hash_kinds=(hash_kind,))
    if system_id:
        params["systemeid"] = int(system_id)
    if cache_dir is not None:
        cached = cache_get(cache_dir, params)
        if cached is not None:
            return _normalize_jeu(cached)
    payload = ss_request("jeuInfos.php", params)
    jeu = _object(_object(_object(payload).get("response")).get("jeu"))
    if not jeu:
        raise ValueError("Game not found on ScreenScraper.")
    if cache_dir is not None:
        cache_put(cache_dir, params, payload)
    return _normalize_jeu(payload)


def hash_tier(md5_metadata, crc_metadata):
    """Confidence tier for two independent single-hash lookups of one ROM."""
    md5_id = (md5_metadata or {}).get("id")
    crc_id = (crc_metadata or {}).get("id")
    if md5_id and md5_id == crc_id:
        return HASH_TIER_DUAL
    if md5_id or crc_id:
        return HASH_TIER_SINGLE
    return HASH_TIER_NONE


def confident_hash_match(rom_path, *, system_id=None, cache_dir=None):
    """Match a ROM by hash, returning (metadata, tier).

    Runs an MD5-only and a CRC32-only lookup and requires both to agree on
    the same game for the dual tier. Returns the MD5 lookup's metadata when
    it exists, else the CRC lookup's. Raises ValueError when neither hash
    finds a game.
    """
    hashes = hash_rom(rom_path)
    md5_metadata = crc_metadata = None
    for kind in ("md5", "crc"):
        try:
            result = hash_lookup(rom_path, hashes, hash_kind=kind, system_id=system_id, cache_dir=cache_dir)
        except ValueError:
            continue
        if kind == "md5":
            md5_metadata = result
        else:
            crc_metadata = result
    metadata = md5_metadata or crc_metadata
    if metadata is None:
        raise ValueError("Game not found on ScreenScraper.")
    return metadata, hash_tier(md5_metadata, crc_metadata)


def _normalize_jeu(payload):
    jeu = _object(_object(_object(payload).get("response")).get("jeu"))
    media_entries = []
    for media in jeu.get("medias") or []:
        if not isinstance(media, dict):
            continue
        url = str(media.get("url", "") or "").strip()
        if not url:
            continue
        media_entries.append({
            "type": str(media.get("type", "") or ""),
            "kind": MEDIA_TYPE_MAP.get(str(media.get("type", "")), ""),
            "url": url,
            "region": str(media.get("region", "") or ""),
            "order": media.get("order") if isinstance(media.get("order"), int) else 0,
        })
    title_screen = [entry for entry in media_entries if entry["type"] == "ss"]
    media_entries.extend({**entry, "kind": "screenshots"} for entry in title_screen)
    scraper_id = jeu.get("id")
    # api2 JSON is converted from XML, so ids arrive as digit strings ("3");
    # dropping them to None made every hash match tier "none".
    if isinstance(scraper_id, str) and scraper_id.strip().isdigit():
        scraper_id = int(scraper_id.strip())
    return {
        "id": scraper_id if isinstance(scraper_id, int) and not isinstance(scraper_id, bool) else None,
        "name": _text(jeu.get("nom")),
        "description": _text(jeu.get("synopsis")),
        "year": _text(jeu.get("year")),
        "developer": _text(jeu.get("developpeur")),
        "publisher": _text(jeu.get("editeur")),
        "genre": _text(jeu.get("genre")),
        "players": _text(jeu.get("players")),
        "rating": _rating(jeu.get("note")),
        "region": _text(jeu.get("region")),
        "media": media_entries,
    }


def _rating(node):
    """ScreenScraper's 0-20 grade on OpenBox's 0-5 scale.

    A `/20` divisor is the IGDB conversion (`/100` -> `/5`); ScreenScraper grades
    are already out of 20, so dividing by 20 produced a 0.0-1.0 number and
    `static/library.js` displayed `1 / 5` for a perfect score.
    """
    value = _text(node)
    if not value:
        return None
    try:
        rating = float(value) / 4
    except ValueError:
        return None
    if not math.isfinite(rating) or rating < 0:
        return None
    return round(min(5.0, rating), 2)


def choose_media(metadata, media_kinds, region_priority=None, limit=20):
    """Pick the best URL per requested kind, honoring region priority.

    Returns {openbox_kind: url}. 'screenshots' yields up to *limit* urls
    under the key 'screenshots' as a list.
    """
    codes = region_codes(region_priority)
    order = {code: index for index, code in enumerate(codes)}
    chosen = {}
    screenshots = []
    for entry in metadata.get("media", []):
        kind = entry.get("kind")
        if kind not in media_kinds and kind != "screenshots":
            continue
        if kind == "screenshots":
            screenshots.append((order.get(entry["region"], 99), entry["order"], entry["url"]))
            continue
        current = chosen.get(kind)
        rank = (order.get(entry["region"], 99), entry["order"])
        if current is None or rank < current[0]:
            chosen[kind] = (rank, entry["url"])
    result = {kind: url for kind, (_rank, url) in chosen.items()}
    if "screenshots" in media_kinds:
        screenshots.sort(key=lambda item: (item[0], item[1]))
        result["screenshots"] = [url for _region, _order, url in screenshots[:limit]]
    return result


def apply_to_game(game, metadata, fields=("name", "description", "year", "genre", "developer", "publisher")):
    """Apply selected metadata fields onto a game dict (mirrors IGDB apply)."""
    if not isinstance(game, dict) or not isinstance(metadata, dict):
        raise ValueError("Invalid ScreenScraper metadata payload.")
    for field in fields:
        value = metadata.get(field)
        if value:
            game[field] = value
    if metadata.get("rating") is not None:
        game["rating"] = metadata["rating"]
    if metadata.get("id") is not None:
        game["screenscraper_id"] = metadata["id"]
    return game


def is_configured():
    try:
        credentials()
        return True
    except ValueError:
        return False


def clean_media_url(url):
    """Reject non-https URLs and literal private addresses before download.

    Hostnames are checked again by ``download_file``, which also refuses a
    redirect onto a private address. Resolving here would drop a provider URL
    whenever DNS is briefly unavailable.
    """
    from urllib.parse import urlparse

    from backend_io import is_public_ip, validate_http_url

    candidate = str(url or "").strip()
    if not candidate.lower().startswith("https://"):
        return ""
    try:
        cleaned = validate_http_url(candidate)
    except ValueError:
        return ""
    host = (urlparse(cleaned).hostname or "").strip().casefold().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        return ""
    try:
        literal = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return cleaned
    return cleaned if is_public_ip(literal) else ""
