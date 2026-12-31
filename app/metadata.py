"""LaunchBox Games Database sync, search, and media download. Independent open-source implementation not affiliated with LaunchBox or Unbroken Software, LLC."""

import base64
import concurrent.futures
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen
from xml.etree import ElementTree

from api_errors import BadRequest, PreviewExpired, PreviewNotFound, PreviewStale
from backend_io import atomic_write_text, download_file, guarded_urlopen


DATABASE_URL = "https://gamesdb.launchbox-app.com/Metadata.zip"
IMAGE_URL = "https://images.launchbox-app.com/"
MANUAL_SUFFIXES = (".pdf", ".txt")

_LOCAL = threading.local()


def get_db_connection(database_path):
    """Retrieve or create a thread-local cached SQLite connection for the LBDB."""
    path = Path(database_path).resolve()
    try:
        st = path.stat()
        key = (path, st.st_ino, st.st_mtime_ns)
    except OSError:
        key = (path, 0, 0)
    conns = getattr(_LOCAL, "connections", None)
    if conns is None:
        conns = {}
        _LOCAL.connections = conns

    # Close stale connections for the same path if inode/mtime changed
    for existing_key in list(conns.keys()):
        if existing_key[0] == path and existing_key != key:
            try:
                conns[existing_key].close()
            except Exception:
                pass
            conns.pop(existing_key, None)

    conn = conns.get(key)
    if conn is None:
        conn = sqlite3.connect(str(path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON;")
        except sqlite3.Error:
            pass
        conns[key] = conn
    return conn


def close_db_connections(database_path=None):
    """Close this thread's cached LBDB connections, for one database or all.

    Windows refuses to replace or delete a file another handle holds open (WAL
    keeps the main database open), so callers drop the cached readers before
    swapping in a rebuilt database or removing its directory. POSIX is
    unaffected but benefits from not pinning the replaced inode.
    """
    conns = getattr(_LOCAL, "connections", None)
    if not conns:
        return
    if database_path is None:
        keys = list(conns)
    else:
        path = Path(database_path).resolve()
        keys = [key for key in conns if key[0] == path]
    for key in keys:
        connection = conns.pop(key, None)
        if connection is None:
            continue
        try:
            connection.close()
        except Exception:
            pass


# LBDB image type strings mapped to OpenBox media fields, in preference order.
MEDIA_TYPE_MAP = {
    "cover": ("Box - Front", "Box - Front - Reconstructed"),
    "background": ("Fanart - Background",),
    "screenshots": ("Screenshot - Gameplay",),
    "box_back": ("Box - Back", "Box - Back - Reconstructed"),
    "box_spine": ("Box - Spine",),
    "box_3d": ("Box - 3D",),
    "clear_logo": ("Clear Logo",),
    "fanart": ("Fanart - Box - Front", "Fanart - Box - Back"),
    "banner": ("Banner",),
    "icon": ("Icon",),
    "title_screen": ("Screenshot - Game Title",),
    "cart_front": ("Cart - Front",),
    "cart_back": ("Cart - Back",),
    "disc": ("Disc", "Fanart - Disc"),
    "advertisement": ("Advertisement Flyer - Front", "Advertisement Flyer - Back"),
    # `poster`/`square` are aspect variants of the box front/icon artwork
    # (media_probe.MEDIA_TYPES_ALL) and fall back to the closest LaunchBox type.
    # Without their own entry a media-queue job for them was remapped onto
    # `cover`, so it could hand the existing cover path back as a "poster" and,
    # with `overwrite`, replace the cover file on disk (PP-260).
    "poster": ("Box - Front",),
    "square": ("Icon", "Box - Front"),
    # No LBDB type ships manual scans; find_archive_manual handles this field.
    "manual": (),
}


# App platform names mapped to LBDB spellings for search ranking; unlisted names pass through.
PLATFORM_ALIASES = {
    "NES": "Nintendo Entertainment System",
    "SNES": "Super Nintendo Entertainment System",
    "Game Boy": "Nintendo Game Boy",
    "Game Boy Color": "Nintendo Game Boy Color",
    "Game Boy Advance": "Nintendo Game Boy Advance",
    "Nintendo 64": "Nintendo 64",
    "Nintendo DS": "Nintendo DS",
    "Nintendo 3DS": "Nintendo 3DS",
    "GameCube": "Nintendo GameCube",
    "Wii": "Nintendo Wii",
    "Wii U": "Nintendo Wii U",
    "Nintendo Switch": "Nintendo Switch",
    "PlayStation": "Sony Playstation",
    "PlayStation 2": "Sony Playstation 2",
    "PlayStation 3": "Sony Playstation 3",
    "PSP": "Sony PSP",
    "PlayStation Vita": "Sony Playstation Vita",
    "Xbox": "Microsoft Xbox",
    "Xbox 360": "Microsoft Xbox 360",
    "Genesis": "Sega Genesis",
    "Sega Saturn": "Sega Saturn",
    "Arcade": "Arcade",
    "ScummVM": "ScummVM",
    "PC": "Windows",
    "MS-DOS": "MS-DOS",
    "DOS": "MS-DOS",
}


def normalized(text):
    text = re.sub(r"\([^)]*(?:USA|Europe|Japan|World|Rev|Disc)[^)]*\)|\[[^]]+]", "", str(text), flags=re.I)
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


def element_values(element):
    return {
        child.tag.rsplit("}", 1)[-1]: (child.text or "").strip()
        for child in element
    }


def build_database(metadata_zip, destination):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".tmp")
    temporary.unlink(missing_ok=True)
    database = sqlite3.connect(temporary)
    try:
        database.executescript("""
            PRAGMA journal_mode=DELETE;
            PRAGMA synchronous=NORMAL;
            CREATE TABLE games (
                database_id INTEGER PRIMARY KEY, name TEXT, normalized TEXT, platform TEXT,
                release_date TEXT, developer TEXT, publisher TEXT, genre TEXT, overview TEXT,
                series TEXT, esrb TEXT, max_players TEXT, cooperative TEXT
            );
            CREATE TABLE images (database_id INTEGER, filename TEXT, type TEXT, region TEXT);
            CREATE INDEX game_lookup ON games(normalized, platform);
            CREATE INDEX image_lookup ON images(database_id, type);
        """)
        with zipfile.ZipFile(metadata_zip) as package:
            for member in package.namelist():
                if not member.casefold().endswith(".xml"):
                    continue
                with package.open(member) as source:
                    for _, element in ElementTree.iterparse(source, events=("end",)):
                        tag = element.tag.rsplit("}", 1)[-1]
                        if tag not in {"Game", "GameImage"}:
                            continue
                        values = element_values(element)
                        try:
                            database_id = int(values.get("DatabaseID", ""))
                        except ValueError:
                            element.clear()
                            continue
                        if tag == "Game" and values.get("Name"):
                            database.execute(
                                "INSERT OR REPLACE INTO games VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (
                                    database_id, values["Name"], normalized(values["Name"]), values.get("Platform", ""),
                                    values.get("ReleaseDate", ""), values.get("Developer", ""), values.get("Publisher", ""),
                                    values.get("Genres") or values.get("Genre", ""), values.get("Overview", ""),
                                    values.get("Series", ""), values.get("ESRB", ""), values.get("MaxPlayers", ""),
                                    values.get("Cooperative", ""),
                                ),
                            )
                        elif tag == "GameImage" and values.get("FileName"):
                            database.execute(
                                "INSERT INTO images VALUES (?,?,?,?)",
                                (database_id, Path(values["FileName"]).name, values.get("Type", ""), values.get("Region", "")),
                            )
                        element.clear()
        database.commit()
    finally:
        database.close()
    close_db_connections(destination)
    for sidecar in (Path(f"{destination}-wal"), Path(f"{destination}-shm")):
        sidecar.unlink(missing_ok=True)
    temporary.replace(destination)


# Optional pinned digest for the published archive. Left empty in source so a
# release can pin the hash without changing the download path; when empty the
# first successful sync records the observed digest in ``METADATA_SHA_FILE``
# (trust on first use) and later syncs must match it.
DATABASE_SHA256 = ""
METADATA_SHA_FILE = "metadata-db.sha256"
_MAX_SYNC_ATTEMPTS = 3
_SYNC_BACKOFF = (2, 8)


class _HashingResponse:
    """Response proxy that hashes every byte read by ``download_file``.

    ``backend_io.download_file`` stays the only downloader; this wrapper gives
    the caller the streamed SHA-256 and download progress without buffering the
    archive and without a second HTTP client.
    """

    def __init__(self, response, on_read=None):
        self._response = response
        self._on_read = on_read
        self.digest = hashlib.sha256()
        self.received = 0
        self.headers = getattr(response, "headers", None)
        self.status = getattr(response, "status", 200)
        self.total = 0
        length = getattr(self.headers, "get", None)
        if callable(length):
            try:
                self.total = max(0, int(length("Content-Length", "0") or 0))
            except (TypeError, ValueError):
                self.total = 0

    def read(self, size=-1):
        chunk = self._response.read(size)
        if chunk:
            self.digest.update(chunk)
            self.received += len(chunk)
            if self._on_read is not None:
                self._on_read(self.received, self.total)
        return chunk

    def close(self):
        close = getattr(self._response, "close", None)
        if callable(close):
            close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
        return False

    def __getattr__(self, name):
        return getattr(self._response, name)


def _notify_progress(progress, phase, current, total):
    if progress is None:
        return
    try:
        progress({"phase": phase, "bytes": int(current or 0), "total": int(total or 0)})
    except Exception:  # noqa: BLE001 - progress reporting must never break a sync
        pass


def _metadata_sha_path(destination: Path) -> Path:
    override = os.environ.get("OPENBOX_DATA_DIR")
    if override:
        return Path(override) / "cache" / METADATA_SHA_FILE
    destination = Path(destination)
    # The running app installs the database under <data>/metadata; keep the
    # digest in <data>/cache. Ad-hoc and test destinations get an isolated file
    # next to the database so a self-test never writes into the user's data.
    if destination.parent.name == "metadata":
        return destination.parent.parent / "cache" / METADATA_SHA_FILE
    return destination.parent / METADATA_SHA_FILE


def _pinned_metadata_sha() -> str:
    """Explicit build/configured pin for the metadata archive, or ``""``.

    Deliberately *not* the digest of the previous download: ``DATABASE_URL`` is
    LaunchBox's rolling archive, which they rebuild daily. Trusting the first
    download's digest turned the recorded file into a permanent failure pin -
    every later sync re-downloaded the whole archive and then reported a
    checksum mismatch until the user asked for a reset (RH-163).
    """
    return str(DATABASE_SHA256 or "").strip().casefold()


def _last_synced_sha(checksum_file: Path) -> str:
    """Digest of the archive the local database was last built from.

    Informational only - it records what was synced and is never enforced as an
    invariant, because the upstream file legitimately changes (RH-163).
    """
    try:
        return Path(checksum_file).read_text(encoding="utf-8").strip().casefold()
    except OSError:
        return ""


def reset_metadata_checksum(destination=None, *, checksum_path=None) -> bool:
    """Forget the recorded last-synced metadata digest; True when one was removed.

    The record is informational since RH-163 (only an explicit ``DATABASE_SHA256``
    pin gates a sync), so this is now just a way to clear the bookkeeping - for
    example after switching to a mirrored database. The pinned
    ``DATABASE_SHA256`` is *not* affected: it comes from the build, so a reset
    can never weaken a pinned install.
    """
    if checksum_path is not None:
        checksum_file = Path(checksum_path)
    elif destination is not None:
        checksum_file = _metadata_sha_path(Path(destination))
    else:
        raise ValueError("A destination or a checksum path is required.")
    if str(DATABASE_SHA256 or "").strip():
        return False
    try:
        checksum_file.unlink()
    except FileNotFoundError:
        return False
    return True


def sync_database(
    destination,
    opener=urlopen,
    progress=None,
    *,
    sleep=None,
    checksum_path=None,
    reset_checksum=False,
):
    """Download, verify, and atomically build the LaunchBox metadata database.

    Only an explicit ``DATABASE_SHA256`` pin gates the build. A mismatch deletes
    the temporary archive and retries the whole download up to two more times
    with 2 s/8 s backoff before raising. The digest of the last successful sync
    is recorded next to the database and diffed so an unchanged feed is
    detectable, but it is never enforced: the published archive is rebuilt
    upstream, so pinning it would fail every later sync (RH-163).
    ``reset_checksum`` still forgets a recorded digest on request.
    """
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    checksum_file = Path(checksum_path) if checksum_path else _metadata_sha_path(destination)
    if reset_checksum:
        reset_metadata_checksum(destination, checksum_path=checksum_file)
    pinned = _pinned_metadata_sha()
    last_synced = _last_synced_sha(checksum_file)
    # ``download_file`` only runs its SSRF guard when it is handed the default
    # opener. The hashing wrapper below is a custom opener, so the guard has to
    # be applied here or the metadata download -- a 2 GB fetch from a URL the
    # user never chooses -- would follow a redirect anywhere.
    guard = opener is urlopen
    sleep = sleep or time.sleep
    last_checksum = ""
    for attempt in range(_MAX_SYNC_ATTEMPTS):
        with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".zip", delete=False) as temporary:
            archive = Path(temporary.name)
        holder = {}

        def on_read(received, total):
            _notify_progress(progress, "download", received, total)

        def streaming_opener(request, timeout=120, holder=holder):
            if guard:
                response = guarded_urlopen(request, timeout=timeout, https_only=True)
            else:
                response = opener(request, timeout=timeout)
            wrapped = _HashingResponse(response, on_read)
            holder["response"] = wrapped
            return wrapped

        try:
            try:
                download_file(
                    DATABASE_URL,
                    archive,
                    max_bytes=2 * 1024 * 1024 * 1024,
                    timeout=120,
                    opener=streaming_opener,
                )
            except (URLError, TimeoutError) as error:
                reason = getattr(error, "reason", error)
                raise ValueError(f"Could not reach the metadata database ({reason}). Check the connection and try again.") from error
            response = holder.get("response")
            digest = response.digest.hexdigest() if response is not None else ""
            size = archive.stat().st_size
            _notify_progress(progress, "verify", size, size)
            if pinned and digest != pinned:
                last_checksum = digest
                if attempt < _MAX_SYNC_ATTEMPTS - 1:
                    sleep(_SYNC_BACKOFF[min(attempt, len(_SYNC_BACKOFF) - 1)])
                    continue
                # Only an explicit pin can fail here; a digest recorded by an
                # earlier sync never can (RH-163).
                raise ValueError(
                    "Metadata database checksum mismatch. The published database may have "
                    "been rebuilt; retry with a checksum reset to accept the new digest."
                )
            if digest != last_synced:
                atomic_write_text(checksum_file, digest + "\n", mode=0o600)
            _notify_progress(progress, "build", 0, size)
            build_database(archive, destination)
            return
        finally:
            archive.unlink(missing_ok=True)
    # The loop always returns or raises; this defends against a future edit
    # that lowers the attempt count without adjusting the final mismatch path.
    raise ValueError(
        f"Metadata database checksum mismatch ({last_checksum or 'unknown'}). "
        "The published database may have been rebuilt; retry with a checksum reset."
    )


def search_games(database_path, title, platform="", limit=20):
    database = get_db_connection(database_path)
    query = normalized(title)
    # ``normalized`` keeps only ASCII [a-z0-9], so a non-ASCII or
    # punctuation-only title ("マリオ", "+++") becomes "". Running that through the
    # query below issued LIKE '%%' and returned arbitrary rows from the whole
    # database (RH-164).
    if not query:
        return []
    lbdb_platform = PLATFORM_ALIASES.get(platform, platform)
    rows = database.execute(
        """SELECT * FROM games
           WHERE normalized = ? OR normalized LIKE ?
           ORDER BY (normalized = ?) DESC, (lower(platform) = lower(?)) DESC, length(name)
           LIMIT ?""",
        (query, f"%{query}%", query, lbdb_platform, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def batch_match(database_path, titles):
    """Match many (title, platform) pairs against LBDB in one pass.

    Only exact normalized-title hits qualify; auto-match never guesses fuzzy or partial titles.
    Uses chunked parameterized IN queries and in-memory indexed ranking for high throughput.
    """
    if not titles:
        return {}
    database = get_db_connection(database_path)
    pairs = [(title, platform, normalized(title)) for title, platform in titles]
    queries = sorted({query for _, _, query in pairs if query})
    if not queries:
        return {}

    rows = {}
    CHUNK_SIZE = 500
    for i in range(0, len(queries), CHUNK_SIZE):
        chunk = queries[i : i + CHUNK_SIZE]
        placeholders = ",".join("?" for _ in chunk)
        for row in database.execute(
            f"""SELECT database_id, name, platform, normalized FROM games
               WHERE normalized IN ({placeholders})
               ORDER BY length(name)""",
            chunk,
        ).fetchall():
            rows.setdefault(row["normalized"], []).append(dict(row))

    matched = {}
    for title, platform, query in pairs:
        candidates = rows.get(query)
        if not candidates:
            continue
        lbdb_platform = PLATFORM_ALIASES.get(platform, platform)
        best = max(
            candidates,
            key=lambda item: (
                str(item["platform"]).casefold() == str(lbdb_platform).casefold(),
                -len(str(item["name"])),
            ),
        )
        matched[(title, platform)] = best
    return matched


def best_match(database_path, title, platform=""):
    """Return the single most confident LBDB match for a title, or None."""
    return batch_match(database_path, [(title, platform)]).get((title, platform))


def match_pair_key(title, platform):
    return (str(title or "").strip(), str(platform or ""))


def token_overlap(left, right):
    left_tokens = set(normalized(left).split()) - {""}
    right_tokens = set(normalized(right).split()) - {""}
    if not left_tokens or not right_tokens:
        return 0.0
    return len(left_tokens & right_tokens) / len(left_tokens | right_tokens)


def title_similarity(left, right):
    left_norm = normalized(left)
    right_norm = normalized(right)
    if not left_norm or not right_norm:
        return 0.0
    if left_norm == right_norm:
        return 1.0
    return SequenceMatcher(None, left_norm, right_norm).ratio()


def platform_exact_match(game_platform, db_platform):
    left = PLATFORM_ALIASES.get(str(game_platform or ""), str(game_platform or ""))
    return str(left).casefold() == str(db_platform or "").casefold()


def _match_score(title, platform, candidate):
    reasons = []
    title_sim = title_similarity(title, candidate.get("name", ""))
    overlap = token_overlap(title, candidate.get("name", ""))
    exact_platform = platform_exact_match(platform, candidate.get("platform", ""))
    if title_sim == 1.0:
        reasons.append("exact normalized title")
    elif title_sim >= 0.9:
        reasons.append("high title similarity")
    if overlap >= 0.8:
        reasons.append("strong token overlap")
    if exact_platform:
        reasons.append("exact platform")
    else:
        reasons.append("platform mismatch")
    return {
        "title_similarity": round(title_sim, 4),
        "token_overlap": round(overlap, 4),
        "platform_exact": exact_platform,
        "reasons": reasons,
    }


def _year_from_record(record):
    value = str(record.get("release_date") or "").strip()
    if not value:
        return None
    return value[:4] if len(value) >= 4 else value


def _media_categories_for_game(game):
    categories = []
    for media_type in MEDIA_TYPE_MAP:
        if media_type == "screenshots":
            if game.get("screenshots"):
                categories.append(media_type)
        elif game.get(media_type):
            categories.append(media_type)
    return categories


def _media_categories_for_record(database, database_id):
    rows = database.execute(
        "SELECT DISTINCT type FROM images WHERE database_id = ?",
        (int(database_id),),
    ).fetchall()
    categories = set()
    reverse = {}
    for field, types in MEDIA_TYPE_MAP.items():
        for lbdb_type in types:
            reverse.setdefault(lbdb_type, field)
    for row in rows:
        mapped = reverse.get(row["type"])
        if mapped:
            categories.add(mapped)
    return sorted(categories)


def _current_snapshot(game):
    return {
        "title": str(game.get("name") or ""),
        "platform": game.get("platform"),
        "year": game.get("year"),
        "developer": game.get("developer"),
        "publisher": game.get("publisher"),
        "genre": game.get("genre"),
        "esrb": game.get("esrb"),
        "description": game.get("description"),
        "media_categories": _media_categories_for_game(game),
    }


def _proposed_snapshot(database_path, database_id):
    _, record = _load_metadata_record(database_path, database_id)
    database = get_db_connection(database_path)
    return {
        "database_id": str(database_id),
        "title": str(record.get("name") or ""),
        "platform": record.get("platform"),
        "year": _year_from_record(record),
        "developer": record.get("developer"),
        "publisher": record.get("publisher"),
        "genre": record.get("genre"),
        "esrb": record.get("esrb"),
        "description": record.get("overview"),
        "media_categories": _media_categories_for_record(database, database_id),
    }


def _alternative_entry(candidate, title, platform):
    return {
        "database_id": str(candidate["database_id"]),
        "title": str(candidate.get("name") or ""),
        "platform": candidate.get("platform"),
        "score": _match_score(title, platform, candidate),
    }


def classify_game_match(database_path, game, *, rejected_ids=None):
    title = str(game.get("name") or "").strip()
    platform = str(game.get("platform") or "")
    rejected = {str(item) for item in (rejected_ids or [])}
    if not title:
        return "unmatched", {
            "game_id": str(game.get("game_id")),
            "class": "unmatched",
            "score": {
                "title_similarity": 0.0,
                "token_overlap": 0.0,
                "platform_exact": False,
                "reasons": ["empty title"],
            },
            "current": _current_snapshot(game),
            "proposed": None,
            "alternatives": [],
        }, None

    query = normalized(title)
    database = get_db_connection(database_path)
    # A non-ASCII or punctuation-only title survives the empty-title guard above
    # but normalizes to "": `WHERE normalized = ''` then auto-matched unrelated
    # rows against each other (RH-164).
    if not query:
        return "unmatched", {
            "game_id": str(game.get("game_id")),
            "class": "unmatched",
            "score": {
                "title_similarity": 0.0,
                "token_overlap": 0.0,
                "platform_exact": False,
                "reasons": ["title has no matchable characters"],
            },
            "current": _current_snapshot(game),
            "proposed": None,
            "alternatives": [],
        }, None
    exact_rows = [
        dict(row)
        for row in database.execute(
            "SELECT database_id, name, platform, normalized FROM games WHERE normalized = ?",
            (query,),
        ).fetchall()
    ]
    exact_platform_rows = [row for row in exact_rows if platform_exact_match(platform, row.get("platform"))]
    available_exact = [row for row in exact_platform_rows if str(row["database_id"]) not in rejected]

    if len(available_exact) == 1:
        return "auto", None, str(available_exact[0]["database_id"])
    if len(available_exact) > 1:
        proposed = available_exact[0]
        alternatives = [_alternative_entry(row, title, platform) for row in available_exact[1:6]]
        return "exact_review", {
            "game_id": str(game.get("game_id")),
            "class": "exact_review",
            "score": _match_score(title, platform, proposed),
            "current": _current_snapshot(game),
            "proposed": _proposed_snapshot(database_path, proposed["database_id"]),
            "alternatives": alternatives,
        }, None

    candidates = search_games(database_path, title, platform, limit=12)
    ranked = []
    for candidate in candidates:
        if str(candidate["database_id"]) in rejected:
            continue
        score = _match_score(title, platform, candidate)
        ranked.append((score["title_similarity"], score["token_overlap"], candidate, score))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    if not ranked:
        return "unmatched", {
            "game_id": str(game.get("game_id")),
            "class": "unmatched",
            "score": {
                "title_similarity": 0.0,
                "token_overlap": 0.0,
                "platform_exact": False,
                "reasons": ["no candidates"],
            },
            "current": _current_snapshot(game),
            "proposed": None,
            "alternatives": [],
        }, None

    best = ranked[0][2]
    best_score = ranked[0][3]
    alternatives = [_alternative_entry(row[2], title, platform) for row in ranked[1:6]]
    if best_score["title_similarity"] >= 0.90 and best_score["token_overlap"] >= 0.80 and best_score["platform_exact"]:
        match_class = "likely"
    elif best_score["title_similarity"] >= 0.75 and best_score["token_overlap"] >= 0.75:
        match_class = "possible"
    else:
        match_class = "unmatched"
    item = {
        "game_id": str(game.get("game_id")),
        "class": match_class,
        "score": best_score,
        "current": _current_snapshot(game),
        "proposed": _proposed_snapshot(database_path, best["database_id"]) if match_class != "unmatched" else None,
        "alternatives": alternatives if match_class != "unmatched" else [],
    }
    return match_class, item, None


MATCH_PREVIEW_TTL_HOURS = 24
MAX_MATCH_DECISION_BATCH = 200
DEFAULT_MATCH_ITEMS_LIMIT = 50
MAX_MATCH_ITEMS_LIMIT = 200
MAX_REJECTED_IDS = 20
MATCH_COMMIT_BATCH_SIZE = 250
# The operation record is rewritten whole on every progress report, so the
# resume checkpoint is only flushed this often rather than once per game.
MATCH_CHECKPOINT_SECONDS = 5.0
MATCH_COUNT_KEYS = (
    "auto_applied",
    "exact_review",
    "likely",
    "possible",
    "unmatched",
    "already_matched",
    "skipped_stale",
)
# Serializes the read-modify-write of a preview file between request threads.
_MATCH_PREVIEW_RMW_LOCK = threading.RLock()


def _report_match_checkpoint(cancel_event, game_id):
    """Store the resume point on the running job.

    ``cancel_event`` is a JobContext in production, which can write through to
    the operation record that a resume reads back, and a bare Event in tests.
    Progress reporting is best effort: it must never fail the job.
    """
    report = getattr(cancel_event, "progress", None)
    if not callable(report):
        return
    try:
        report(checkpoint={"last_game_id": str(game_id)})
    except Exception:  # pragma: no cover - defensive, depends on the operation store
        logging.getLogger("openbox.metadata").warning(
            "Match preview checkpoint could not be stored", exc_info=True
        )


def resumed_match_counts(preview):
    """Counts for a job that may be continuing an earlier run.

    The preview persists ``items`` and ``auto_applied`` between runs, so the
    item buckets are recomputed from them instead of being reset to zero when a
    checkpoint resumes mid-library. ``already_matched`` and ``skipped_stale``
    only ever lived in the counter, so they are carried over as-is.
    """
    items = preview.get("items") if isinstance(preview.get("items"), dict) else {}
    auto_applied = preview.get("auto_applied") if isinstance(preview.get("auto_applied"), list) else []
    counts = dict.fromkeys(MATCH_COUNT_KEYS, 0)
    prior = preview.get("counts") if isinstance(preview.get("counts"), dict) else {}
    for key in ("already_matched", "skipped_stale"):
        try:
            counts[key] = max(0, int(prior.get(key) or 0))
        except (TypeError, ValueError):
            counts[key] = 0
    for item in items.values():
        if isinstance(item, dict) and item.get("class") in counts:
            counts[item["class"]] += 1
    counts["auto_applied"] = len(auto_applied)
    return counts


def commit_staged_auto_matches(state, batch):
    """Revalidate identity, title, platform, rejected IDs, and existing bindings in one batch."""
    if not batch:
        return []
    games = state.get("games")
    if not isinstance(games, list):
        return []
    by_id = {}
    for game in games:
        if isinstance(game, dict):
            gid = str(game.get("game_id") or "")
            if gid and gid not in by_id:
                by_id[gid] = game
    committed = []
    for entry in batch:
        game = by_id.get(entry["game_id"])
        if game is None:
            continue
        if game.get("launchbox_db_id"):
            continue
        if str(game.get("name") or "").strip() != entry["expected_title"]:
            continue
        if str(game.get("platform") or "") != entry["expected_platform"]:
            continue
        rejected = {str(item) for item in (game.get("rejected_launchbox_ids") or [])}
        if entry["database_id"] in rejected:
            continue
        game["launchbox_db_id"] = entry["database_id"]
        committed.append(entry["game_id"])
    return committed


def _match_data_path(data_dir=None):
    if data_dir is not None:
        return data_dir / "library.json" if data_dir.is_dir() else data_dir
    from openbox import DATA

    return DATA


def match_previews_dir(data_dir=None):
    return _match_data_path(data_dir).parent / "match_previews"


def _match_preview_path(preview_id, data_dir=None):
    from pkg.platform_compat import UnsafeIdentifier, contained_path, safe_identifier
    try:
        clean_id = safe_identifier(preview_id, field="preview_id")
        return contained_path(match_previews_dir(data_dir), f"{clean_id}.json")
    except UnsafeIdentifier as error:
        raise PreviewNotFound("Preview not found.") from error


def _match_now_iso():
    return datetime.now(timezone.utc).isoformat()


def _match_expires_at(hours=MATCH_PREVIEW_TTL_HOURS):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def _match_is_expired(expires_at):
    if not expires_at:
        return False
    try:
        return datetime.fromisoformat(expires_at) < datetime.now(timezone.utc)
    except ValueError:
        return False


def save_match_preview(preview, *, data_dir=None):
    preview_id = str(preview["preview_id"])
    path = _match_preview_path(preview_id, data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(preview, indent=2, sort_keys=True))


def load_match_preview(preview_id, *, data_dir=None, allow_expired=False):
    preview_id = str(preview_id or "").strip()
    if not preview_id:
        raise PreviewNotFound("preview_id is required.")
    path = _match_preview_path(preview_id, data_dir)
    if not path.is_file():
        raise PreviewNotFound("Match preview not found.")
    try:
        preview = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as error:
        raise PreviewNotFound("Match preview not found.") from error
    if not allow_expired and _match_is_expired(str(preview.get("expires_at") or "")):
        raise PreviewExpired("Match preview has expired.")
    return preview


def create_match_preview_record(*, game_ids=None, import_batch_id=None, scope=None, target_count=None, data_dir=None):
    scope_clean = str(scope).strip() if scope is not None else None
    if scope_clean is not None:
        if scope_clean != "library":
            raise BadRequest("scope must be 'library'.")
        if game_ids is not None or bool(str(import_batch_id or "").strip()):
            raise BadRequest("scope='library' is mutually exclusive with game_ids and import_batch_id.")
    else:
        has_games = bool(game_ids)
        has_batch = bool(str(import_batch_id or "").strip())
        if has_games == has_batch:
            raise BadRequest("Provide either game_ids, import_batch_id, or scope='library'.")
    preview_id = uuid.uuid4().hex
    count_hint = int(target_count) if target_count is not None else len(game_ids or [])
    preview = {
        "preview_id": preview_id,
        "revision": 1,
        "expires_at": _match_expires_at(),
        "state": "queued",
        "cancelled": False,
        "job_id": None,
        "scope": scope_clean,
        "target_count": count_hint,
        "game_ids": list(game_ids or []),
        "import_batch_id": str(import_batch_id or ""),
        "counts": {
            "auto_applied": 0,
            "exact_review": 0,
            "likely": 0,
            "possible": 0,
            "unmatched": 0,
            "already_matched": 0,
            "skipped_stale": 0,
            "processed": 0,
            "pending": count_hint,
            "total": count_hint,
        },
        "items": {},
        "decisions": {},
        "auto_applied": [],
    }
    save_match_preview(preview, data_dir=data_dir)
    return preview


def undecided_counts_for_preview(preview):
    undecided = {"exact_review": 0, "likely": 0, "possible": 0, "unmatched": 0}
    decisions = preview.get("decisions") or {}
    for gid, item in (preview.get("items") or {}).items():
        if gid in decisions:
            continue
        cls = item.get("class") or "unmatched"
        if cls in undecided:
            undecided[cls] += 1
    return undecided


def match_preview_document(preview):
    return {
        "preview_id": preview["preview_id"],
        "revision": preview["revision"],
        "state": preview.get("state", "ready"),
        "cancelled": bool(preview.get("cancelled", False)),
        "job_id": preview.get("job_id"),
        "scope": preview.get("scope"),
        "target_count": int(preview.get("target_count") or 0),
        "counts": dict(preview.get("counts") or {}),
        "undecided_counts": undecided_counts_for_preview(preview),
        "decided_count": len(preview.get("decisions") or {}),
    }


def _encode_match_cursor(preview_id, revision, offset):
    raw = json.dumps({"preview_id": preview_id, "revision": revision, "offset": offset}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_match_cursor(cursor, *, preview_id, revision):
    if not cursor:
        return 0
    try:
        padding = "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(cursor + padding).decode())
    except (ValueError, json.JSONDecodeError) as error:
        raise PreviewStale("Cursor is stale.") from error
    if payload.get("preview_id") != preview_id or int(payload.get("revision") or 0) != revision:
        raise PreviewStale("Cursor is stale.")
    return int(payload.get("offset") or 0)


def list_match_preview_items(
    preview_id,
    *,
    cursor=None,
    limit=DEFAULT_MATCH_ITEMS_LIMIT,
    match_class=None,
    undecided_only=False,
    data_dir=None,
):
    preview = load_match_preview(preview_id, data_dir=data_dir)
    revision = int(preview.get("revision") or 1)
    offset = _decode_match_cursor(cursor or "", preview_id=preview_id, revision=revision)
    decisions = preview.get("decisions") or {}
    items = []
    for gid, item in (preview.get("items") or {}).items():
        if undecided_only and gid in decisions:
            continue
        if match_class and item.get("class") != match_class:
            continue
        entry = dict(item)
        entry["decision"] = decisions.get(gid)
        items.append(entry)
    total = len(items)
    page = items[offset : offset + limit]
    next_offset = offset + len(page)
    next_cursor = _encode_match_cursor(preview_id, revision, next_offset) if next_offset < total else None
    return {
        "preview_id": preview_id,
        "revision": revision,
        "cursor": cursor,
        "next_cursor": next_cursor,
        "total": total,
        "items": page,
    }


def _selected_games(state, preview, resolved_game_ids=None):
    games = state.get("games") or []
    if resolved_game_ids is not None:
        wanted = {str(game_id) for game_id in resolved_game_ids}
        return [game for game in games if str(game.get("game_id")) in wanted]
    if preview.get("scope") == "library":
        return [game for game in games if str(game.get("game_id") or "").strip()]
    if preview.get("game_ids"):
        wanted = {str(game_id) for game_id in preview["game_ids"]}
        return [game for game in games if str(game.get("game_id")) in wanted]
    batch_id = str(preview.get("import_batch_id") or "")
    return [game for game in games if str(game.get("import_batch_id") or "") == batch_id]


def run_match_preview_job(
    preview_id,
    *,
    database_path,
    transact_state,
    cancel_event=None,
    data_dir=None,
    checkpoint=None,
    resolved_game_ids=None,
    batch_size=MATCH_COMMIT_BATCH_SIZE,
):
    preview = load_match_preview(preview_id, data_dir=data_dir, allow_expired=True)
    from openbox import load_state

    state = load_state()
    games = _selected_games(state, preview, resolved_game_ids=resolved_game_ids)
    total_targets = len(games)
    start_index = 0
    if checkpoint and checkpoint.get("last_game_id"):
        for index, game in enumerate(games):
            if str(game.get("game_id")) == str(checkpoint["last_game_id"]):
                start_index = index + 1
                break

    counts = resumed_match_counts(preview)
    counts["processed"] = start_index
    counts["pending"] = max(0, total_targets - start_index)
    counts["total"] = total_targets
    items = dict(preview.get("items") or {})
    auto_applied = list(preview.get("auto_applied") or [])
    effective_batch = max(1, int(batch_size or MATCH_COMMIT_BATCH_SIZE))
    staged = []
    processed = start_index
    cancelled = False
    last_checkpoint = time.monotonic()

    def flush_staged():
        if not staged:
            return
        batch = list(staged)
        staged.clear()
        batch_committed = []

        def mutate(current_state):
            batch_committed.clear()
            batch_committed.extend(commit_staged_auto_matches(current_state, batch))
            return list(batch_committed)

        transact_state(mutate)
        committed_count = len(batch_committed)
        counts["auto_applied"] += committed_count
        counts["skipped_stale"] += max(0, len(batch) - committed_count)
        auto_applied.extend(batch_committed)

    for game in games[start_index:]:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        processed += 1
        if game.get("launchbox_db_id"):
            counts["already_matched"] += 1
            continue
        rejected_ids = list(game.get("rejected_launchbox_ids") or [])
        match_class, item, auto_id = classify_game_match(database_path, game, rejected_ids=rejected_ids)
        game_id = str(game.get("game_id"))
        if match_class == "auto" and auto_id:
            staged.append({
                "game_id": game_id,
                "expected_title": str(game.get("name") or "").strip(),
                "expected_platform": str(game.get("platform") or ""),
                "database_id": str(auto_id),
            })
            if len(staged) >= effective_batch:
                flush_staged()
        elif item:
            items[game_id] = item
            counts[item["class"]] += 1
        if cancel_event is not None and time.monotonic() - last_checkpoint >= MATCH_CHECKPOINT_SECONDS:
            # A local assignment used to stand here and went nowhere, so a
            # resume always started from the first game.
            last_checkpoint = time.monotonic()
            _report_match_checkpoint(cancel_event, game_id)

    if not cancelled:
        flush_staged()
    elif staged:
        # Uncommitted exact matches from an interrupted partial batch are NOT written
        # after cancellation; count them in pending so committed + pending match disk state.
        processed = max(0, processed - len(staged))
        staged.clear()

    counts["processed"] = processed
    counts["pending"] = max(0, total_targets - processed)
    counts["total"] = total_targets
    preview["target_count"] = total_targets
    preview["counts"] = counts
    preview["items"] = items
    preview["auto_applied"] = auto_applied
    preview["cancelled"] = cancelled
    preview["state"] = "cancelled" if cancelled else "ready"
    save_match_preview(preview, data_dir=data_dir)
    return preview


def apply_match_decisions(preview_id, decision_items, *, revision=None, data_dir=None):
    """Record review decisions against a preview.

    Serialized with :data:`_MATCH_PREVIEW_RMW_LOCK`: two concurrent batches each
    loaded revision N and wrote revision N+1, so the loser's decisions vanished
    even though both callers were told they succeeded.
    """
    with _MATCH_PREVIEW_RMW_LOCK:
        return _apply_match_decisions_locked(
            preview_id, decision_items, revision=revision, data_dir=data_dir,
        )


def _apply_match_decisions_locked(preview_id, decision_items, *, revision=None, data_dir=None):
    preview = load_match_preview(preview_id, data_dir=data_dir)
    cur_rev = int(preview.get("revision") or 1)
    if revision is not None and int(revision) != cur_rev:
        raise PreviewStale("Preview revision is stale.")
    if not isinstance(decision_items, list) or not decision_items:
        raise BadRequest("items must be a non-empty array.")
    if len(decision_items) > MAX_MATCH_DECISION_BATCH:
        raise BadRequest(f"items length must be <= {MAX_MATCH_DECISION_BATCH}.")
    accepted = chosen = skipped = never = 0
    decisions = dict(preview.get("decisions") or {})
    never_rejections = []
    for entry in decision_items:
        if not isinstance(entry, dict):
            raise BadRequest("Each decision entry must be an object.")
        game_id = str(entry.get("game_id") or "")
        action = str(entry.get("action") or "")
        database_id = entry.get("database_id")
        if action not in {"accept", "choose", "skip", "never"}:
            raise BadRequest("Invalid decision action.")
        if action == "choose" and not database_id:
            raise BadRequest("database_id is required for choose.")
        if action in {"skip", "never"} and database_id not in (None, ""):
            raise BadRequest("database_id must be null for skip/never.")
        item = (preview.get("items") or {}).get(game_id)
        if not item:
            raise BadRequest(f"Unknown game_id {game_id}.")
        if action == "accept":
            if item.get("class") not in {"exact_review", "likely"}:
                raise BadRequest("accept is only allowed for exact_review or likely.")
            database_id = (item.get("proposed") or {}).get("database_id")
        if action == "never":
            proposed_id = (item.get("proposed") or {}).get("database_id")
            decisions[game_id] = {"action": action, "database_id": proposed_id}
            if proposed_id:
                never_rejections.append((game_id, str(proposed_id)))
            never += 1
            continue
        decisions[game_id] = {"action": action, "database_id": str(database_id) if database_id else None}
        if action == "accept":
            accepted += 1
        elif action == "choose":
            chosen += 1
        else:
            skipped += 1
    next_rev = cur_rev + 1
    preview["decisions"] = decisions
    preview["revision"] = next_rev
    undecided = undecided_counts_for_preview(preview)
    save_match_preview(preview, data_dir=data_dir)
    return {
        "accepted": accepted,
        "chosen": chosen,
        "skipped": skipped,
        "never": never,
        "revision": next_rev,
        "undecided_counts": undecided,
    }, never_rejections


def persist_never_rejections(transact_state, rejections):
    if not rejections:
        return

    def mutate(state):
        for game_id, database_id in rejections:
            game = next((item for item in state["games"] if str(item.get("game_id")) == game_id), None)
            if game is None:
                continue
            existing = [str(item) for item in (game.get("rejected_launchbox_ids") or [])]
            if database_id not in existing:
                existing.append(database_id)
            game["rejected_launchbox_ids"] = existing[-MAX_REJECTED_IDS:]

    transact_state(mutate)


def _apply_fields(game, record, database_id, field_allow_list, media_allow_list, replace_existing):
    if field_allow_list is None:
        field_allow_list = ["title", "platform", "year", "developer", "publisher", "genre", "esrb", "description"]
    mapping = {
        "title": ("name", "name"),
        "platform": ("platform", "platform"),
        "year": ("year", "release_date"),
        "developer": ("developer", "developer"),
        "publisher": ("publisher", "publisher"),
        "genre": ("genre", "genre"),
        "esrb": ("esrb", "esrb"),
        "description": ("description", "overview"),
    }
    for field in field_allow_list:
        if field not in mapping:
            raise BadRequest(f"Unknown metadata field: {field}")
        target, source = mapping[field]
        value = record.get(source)
        if field == "year":
            value = _year_from_record(record)
        if value and (replace_existing or not game.get(target)):
            game[target] = value
    if replace_existing or not game.get("launchbox_db_id"):
        game["launchbox_db_id"] = str(database_id)
    if media_allow_list:
        raise BadRequest("media_allow_list is not supported in metadata apply; use /api/media/bulk.")


def apply_match_preview(
    preview_id,
    *,
    revision,
    game_ids=None,
    field_allow_list=None,
    media_allow_list=None,
    replace_existing=False,
    database_path,
    data_dir,
    transact_state,
    create_backup,
    data_parent,
    running_map,
    cancel_event=None,
):
    preview = load_match_preview(preview_id, data_dir=data_dir)
    if int(preview.get("revision") or 0) != int(revision):
        raise PreviewStale("Preview revision is stale.")
    if replace_existing and not field_allow_list and not media_allow_list:
        raise BadRequest("replace_existing requires a non-empty allow-list.")
    if media_allow_list:
        raise BadRequest("media_allow_list is not supported in metadata apply; use /api/media/bulk.")
    if replace_existing:
        from openbox import load_state

        create_backup(data_parent, load_state(), ["library", "settings"], keep=0, running_map=running_map)
    decisions = preview.get("decisions") or {}
    wanted = None if game_ids is None else {str(game_id) for game_id in game_ids}
    targets = []
    for game_id, decision in decisions.items():
        if wanted is not None and game_id not in wanted:
            continue
        if decision.get("action") in {"accept", "choose"} and decision.get("database_id"):
            targets.append((game_id, str(decision["database_id"])))
    pending_records = []

    def flush_apply():
        if not pending_records:
            return
        batch = list(pending_records)
        pending_records.clear()

        def mutate(state):
            by_id = {str(item.get("game_id")): item for item in state.get("games", []) if isinstance(item, dict)}
            for gid, db_id, rec in batch:
                game = by_id.get(gid)
                if game is None:
                    continue
                _apply_fields(
                    game,
                    rec,
                    db_id,
                    field_allow_list,
                    media_allow_list,
                    replace_existing,
                )

        transact_state(mutate)

    cancelled_apply = False
    for game_id, database_id in targets:
        if cancel_event is not None and cancel_event.is_set():
            cancelled_apply = True
            break
        _, record = _load_metadata_record(database_path, database_id)
        pending_records.append((game_id, database_id, record))
        if len(pending_records) >= MATCH_COMMIT_BATCH_SIZE:
            flush_apply()
    if not cancelled_apply:
        flush_apply()
    return preview


def download_image(filename, destination, opener=urlopen):
    filename = Path(filename).name
    return str(download_file(
        IMAGE_URL + filename,
        destination,
        expected_types=("image/",),
        max_bytes=32 * 1024 * 1024,
        timeout=30,
        opener=opener,
    ))


def find_archive_manual(game, media_root, opener=urlopen):
    """Copy a manual (PDF or text) out of the game's own archive, if any.

    Reuses the extraction cache; returns the destination path string or None.
    """
    source = str(game.get("path") or "")
    if not source:
        return None
    archive = Path(source)
    if not archive.is_file() or archive.suffix.casefold() not in {".zip", ".7z", ".rar"}:
        return None
    try:
        from archives import extract_game, extraction_dir

        cache_root = Path(media_root).parent.parent / "cache" / "archives"
        # Extract (cached) for its side effect, then scan the extraction *root*:
        # ``extract_game`` returns the chosen launch file, and that file can sit
        # in a subdirectory (it is the largest member in the tree), so its
        # parent missed a manual that shipped at the archive root.
        extract_game(archive, cache_root)
        extraction_dir_path = extraction_dir(archive, cache_root)
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, subprocess.SubprocessError):
        # A 7z/unar exit code (CalledProcessError) or a timeout is a
        # SubprocessError, not an OSError: it escaped and failed the whole
        # metadata fetch for a game whose archive simply holds no manual.
        return None
    candidates = [
        path for path in extraction_dir_path.rglob("*")
        if not path.is_symlink() and path.is_file()
        and path.name != ".complete"
        and path.suffix.casefold() in MANUAL_SUFFIXES
    ]
    if not candidates:
        return None

    def rank(path):
        name = path.name.casefold()
        if name == "manual.pdf":
            return (0, 0, -path.stat().st_mtime)
        if name == "manual.txt":
            return (1, 0, -path.stat().st_mtime)
        return (2, len(path.name), -path.stat().st_mtime)

    # Rank everything, then slice: ``rglob`` order is arbitrary, so cutting to 8
    # first dropped ``manual.pdf`` whenever an archive shipped more than 8
    # text/PDF files (RH-166).
    chosen = min(sorted(candidates, key=rank)[:8], key=rank)
    destination = Path(media_root) / f"manual{chosen.suffix.casefold()}"
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(chosen, destination)
    return str(destination)


def _load_metadata_record(database_path, database_id):
    """Open the LBDB and fetch the game row; raises if the game is missing.

    Returns (database, record dict).
    """
    database = get_db_connection(database_path) if not isinstance(database_path, sqlite3.Connection) else database_path
    record = database.execute("SELECT * FROM games WHERE database_id = ?", (int(database_id),)).fetchone()
    if not record:
        raise ValueError("Metadata game not found.")
    return database, dict(record)


def _apply_metadata_fields(game, record, database_id, overwrite):
    """Copy metadata fields, ESRB rating, max players, and the LBDB id onto game."""
    fields = {
        "name": "name", "platform": "platform", "year": "release_date", "developer": "developer",
        "publisher": "publisher", "genre": "genre", "description": "overview", "series": "series",
    }
    for target, source in fields.items():
        # LBDB ReleaseDate is a full ISO timestamp; ``year`` stores only the year.
        value = _year_from_record(record) if target == "year" else record[source]
        if value and (overwrite or not game.get(target)):
            game[target] = value
    from pkg.parity.parity_premium import apply_esrb_from_record
    if overwrite or not game.get("esrb"):
        apply_esrb_from_record(game, record)
    if record.get("max_players") and (overwrite or not game.get("max_players")):
        game["max_players"] = record["max_players"]
    game["launchbox_db_id"] = str(database_id)


def _load_media_images(database, database_id, region_priority):
    """Load the game's images, region-sorted."""
    from pkg.parity.parity_media import REGION_PRIORITY_DEFAULT, sort_images_by_region

    return sort_images_by_region(
        [dict(row) for row in database.execute("SELECT * FROM images WHERE database_id = ?", (int(database_id),))],
        region_priority or REGION_PRIORITY_DEFAULT,
    )


def _group_images_by_type(images):
    """Bucket images by their LBDB type string."""
    images_by_type = {}
    for item in images:
        images_by_type.setdefault(item["type"], []).append(item)
    return images_by_type


def _download_media_for_type(game, media_type, images_by_type, root, overwrite, opener):
    """Download one media field from the LBDB image pool (or the game archive)."""
    if media_type == "screenshots":
        if overwrite or not game.get("screenshots"):
            candidates = images_by_type.get("Screenshot - Gameplay", [])
            downloaded = [
                download_image(item["filename"], root / f"screenshot-{index}{Path(item['filename']).suffix}", opener)
                for index, item in enumerate(candidates[:12], 1)
            ]
            if downloaded:
                game["screenshots"] = downloaded
        return
    if media_type == "manual":
        # LBDB zips ship no manuals; fall back to one inside the game's own archive.
        if overwrite or not game.get("manual"):
            candidate = find_archive_manual(game, root, opener)
            if candidate:
                game["manual"] = candidate
            else:
                game["_media_notes"] = list(game.get("_media_notes") or []) + ["manual: no manual in this archive"]
        return
    if not (overwrite or not game.get(media_type)):
        return
    for lbdb_type in MEDIA_TYPE_MAP.get(media_type, ()):
        candidates = images_by_type.get(lbdb_type, [])
        if not candidates:
            continue
        image = candidates[0]
        game[media_type] = download_image(
            image["filename"], root / f"{media_type}{Path(image['filename']).suffix}", opener
        )
        break


def apply_game_metadata(game, database_path, database_id, media_types, media_root, overwrite=False, opener=urlopen, region_priority=None):
    database, record = _load_metadata_record(database_path, database_id)
    _apply_metadata_fields(game, record, database_id, overwrite)
    images = _load_media_images(database, database_id, region_priority)
    images_by_type = _group_images_by_type(images)
    root = Path(media_root) / str(database_id)

    download_tasks = []
    for media_type in media_types:
        if media_type == "screenshots":
            if overwrite or not game.get("screenshots"):
                candidates = images_by_type.get("Screenshot - Gameplay", [])
                for index, item in enumerate(candidates[:12], 1):
                    target = root / f"screenshot-{index}{Path(item['filename']).suffix}"
                    download_tasks.append(("screenshots", target, item["filename"], index))
        elif media_type == "manual":
            if overwrite or not game.get("manual"):
                candidate = find_archive_manual(game, root, opener)
                if candidate:
                    game["manual"] = candidate
                else:
                    game["_media_notes"] = list(game.get("_media_notes") or []) + ["manual: no manual in this archive"]
        else:
            if overwrite or not game.get(media_type):
                for lbdb_type in MEDIA_TYPE_MAP.get(media_type, ()):
                    candidates = images_by_type.get(lbdb_type, [])
                    if candidates:
                        image = candidates[0]
                        target = root / f"{media_type}{Path(image['filename']).suffix}"
                        download_tasks.append((media_type, target, image["filename"], None))
                        break

    if not download_tasks:
        return game

    def _perform_download(task):
        m_type, dest_path, fn, idx = task
        try:
            res_path = download_image(fn, dest_path, opener)
            return (m_type, res_path, idx, None)
        except Exception as exc:
            return (m_type, None, idx, exc)

    if len(download_tasks) == 1:
        results = [_perform_download(download_tasks[0])]
    else:
        max_workers = min(8, len(download_tasks))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            results = list(executor.map(_perform_download, download_tasks))

    failures = [(m_type, exc) for m_type, res_path, _idx, exc in results if res_path is None and exc is not None]
    if failures:
        details = ", ".join(f"{m_type}: {exc}" for m_type, exc in failures[:3])
        raise ValueError(f"failed to download selected media: {details}")

    screenshots_results = []
    for m_type, res_path, idx, _exc in results:
        if m_type == "screenshots":
            screenshots_results.append((idx, res_path))
        else:
            game[m_type] = res_path

    if screenshots_results:
        screenshots_results.sort(key=lambda t: t[0])
        game["screenshots"] = [p for _, p in screenshots_results]

    return game
