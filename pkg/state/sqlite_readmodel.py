"""SQLite read model for OpenBox.

An optional read path for large libraries. The model is on by default for
libraries above SQLITE_AUTO_THRESHOLD games and stays opt-out with
OPENBOX_ENABLE_SQLITE_READ=0. When it is off, every method is a no-op and
the JSON read path is used exclusively.

The SQLite database is a projection of the canonical JSON state. It provides:
  - Canonical-name substring search with Unicode casefolding and library order.
  - Filtered queries with indexed lookups on platform, genre, favorite, etc.
  - Facet computation via GROUP BY.

Since 2.0 a rebuild never runs on a request thread. A write invalidates the
model, a debounced background thread rebuilds it, and a read that finds the
model stale answers from the JSON path instead of waiting for the rebuild.
The database file lives alongside library.json in the data directory; it is
excluded from backups, and deleting it costs nothing but a rebuild.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger("openbox.sqlite_readmodel")

_ENABLED = os.environ.get("OPENBOX_ENABLE_SQLITE_READ", "").strip() in ("1", "true", "yes")
_DISABLED = os.environ.get("OPENBOX_ENABLE_SQLITE_READ", "").strip().casefold() in ("0", "false", "no", "off")
# Libraries at or above this size self-enable the read model (1.12.0); the
# env var still forces the feature on (any truthy value) or off.
SQLITE_AUTO_THRESHOLD = 5000
# A write schedules the rebuild this many seconds later. Bursts of writes
# collapse into one rebuild, and the request that triggered them never waits.
REBUILD_DEBOUNCE_SECONDS = 0.75
# A burst of requests keeps pushing the rebuild back. This is the longest a
# pending rebuild may wait before it runs anyway.
REBUILD_MAX_WAIT_SECONDS = 5.0
_FTS5_AVAILABLE: bool | None = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    game_id TEXT PRIMARY KEY,
    name TEXT,
    -- ``title`` is retained as an internal compatibility column for older
    -- read-model databases.  Search semantics use the canonical ``name``
    -- projection below.
    title TEXT,
    platform TEXT,
    genre TEXT,
    developer TEXT,
    publisher TEXT,
    series TEXT,
    region TEXT,
    year INTEGER,
    favorite INTEGER DEFAULT 0,
    hidden INTEGER DEFAULT 0,
    installed INTEGER DEFAULT 0,
    broken INTEGER DEFAULT 0,
    portable INTEGER DEFAULT 0,
    play_count INTEGER DEFAULT 0,
    playtime_seconds INTEGER DEFAULT 0,
    last_played TEXT,
    date_added TEXT,
    rating REAL,
    progress TEXT,
    esrb TEXT,
    controller_support TEXT,
    sort_title TEXT,
    description TEXT,
    raw_json TEXT,
    library_order INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_games_platform ON games(platform);
CREATE INDEX IF NOT EXISTS idx_games_genre ON games(genre);
CREATE INDEX IF NOT EXISTS idx_games_favorite ON games(favorite);
CREATE INDEX IF NOT EXISTS idx_games_hidden ON games(hidden);
CREATE INDEX IF NOT EXISTS idx_games_title ON games(title);
"""

_FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS games_fts USING fts5(
    game_id UNINDEXED,
    title,
    platform,
    genre,
    developer,
    description,
    content='games',
    content_rowid='rowid'
);
"""

_FTS_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS games_ai AFTER INSERT ON games BEGIN
    INSERT INTO games_fts(rowid, game_id, title, platform, genre, developer, description)
    VALUES (new.rowid, new.game_id, new.title, new.platform, new.genre, new.developer, new.description);
END;
CREATE TRIGGER IF NOT EXISTS games_ad AFTER DELETE ON games BEGIN
    INSERT INTO games_fts(games_fts, rowid, game_id, title, platform, genre, developer, description)
    VALUES ('delete', old.rowid, old.game_id, old.title, old.platform, old.genre, old.developer, old.description);
END;
CREATE TRIGGER IF NOT EXISTS games_au AFTER UPDATE ON games BEGIN
    INSERT INTO games_fts(games_fts, rowid, game_id, title, platform, genre, developer, description)
    VALUES ('delete', old.rowid, old.game_id, old.title, old.platform, old.genre, old.developer, old.description);
    INSERT INTO games_fts(rowid, game_id, title, platform, genre, developer, description)
    VALUES (new.rowid, new.game_id, new.title, new.platform, new.genre, new.developer, new.description);
END;
"""


def _check_fts5() -> bool:
    """Check if FTS5 is available in the current SQLite build."""
    global _FTS5_AVAILABLE
    if _FTS5_AVAILABLE is not None:
        return _FTS5_AVAILABLE
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE fts5_test USING fts5(x)")
        conn.close()
        _FTS5_AVAILABLE = True
    except sqlite3.OperationalError:
        _FTS5_AVAILABLE = False
        LOGGER.info("SQLite FTS5 not available; falling back to LIKE search")
    return _FTS5_AVAILABLE


class SqliteReadModel:
    """Optional SQLite-backed read model for the game library."""

    def __init__(self, db_path: Path | str):
        self._db_path = Path(db_path)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._signature: tuple[int, int, int] | None = None
        # Bumped every time a rebuild starts, so a slow rebuild can tell that a
        # newer one overtook it and decline to publish its older signature.
        self._generation = 0
        self._enabled = _ENABLED
        # Background rebuild state: the pending snapshot, the timer that will
        # rebuild it, and the callable that hands over the current state when
        # the caller does not have one to hand.
        self._pending_state: dict[str, Any] | None = None
        self._pending_signature: tuple[int, int, int] | None = None
        self._pending_since: float | None = None
        self._timer: threading.Timer | None = None
        self._rebuild_thread: threading.Thread | None = None
        self._closing = False
        self._state_provider = None
        # The thread the last background rebuild ran on, so a caller can tell
        # the rebuild happened off its own thread.
        self._rebuild_thread_name = None
        # A parity failure drops the model back to the JSON path until a later
        # rebuild proves the projection matches again.
        self._trusted = True

    @property
    def enabled(self) -> bool:
        return self._enabled

    def should_auto_enable(self, game_count) -> bool:
        """Latch the read model on for large libraries; returns effective state.

        An explicit opt-out (``OPENBOX_ENABLE_SQLITE_READ=0``) is honored and
        never overridden. Latching is one-way per process: once the model
        has rebuilt for a large library it stays on, which is exactly the
        steady state for a 5k+ collection.
        """
        if self._enabled or _DISABLED:
            return self._enabled
        try:
            count = int(game_count or 0)
        except (TypeError, ValueError):
            return False
        if count >= SQLITE_AUTO_THRESHOLD:
            self._enabled = True
            LOGGER.info("SQLite read model auto-enabled for %d games", count)
        return self._enabled

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            conn = self._open_database()
        except sqlite3.DatabaseError:
            # A corrupt projection is not data loss: the canonical state is
            # the JSON file. Drop the database and build it again.
            LOGGER.warning("Discarding the corrupt read-model database at %s", self._db_path)
            self._discard_database()
            conn = self._open_database()
        self._conn = conn
        return conn

    def _open_database(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)
            # Read-model databases created before the canonical-name projection
            # lack these columns.  Keep the optional projection readable and let
            # the next rebuild populate them from JSON state.
            columns = {row[1] for row in conn.execute("PRAGMA table_info(games)")}
            if "name" not in columns:
                conn.execute("ALTER TABLE games ADD COLUMN name TEXT")
            if "library_order" not in columns:
                conn.execute("ALTER TABLE games ADD COLUMN library_order INTEGER DEFAULT 0")
            if _check_fts5():
                conn.executescript(_FTS_SCHEMA)
                conn.executescript(_FTS_TRIGGERS)
            conn.commit()
        except sqlite3.DatabaseError:
            # A corrupt file keeps the handle open, and Windows refuses to
            # unlink a file that is still open.  Release it before the caller
            # discards the database.
            conn.close()
            raise
        return conn

    def _discard_database(self) -> None:
        """Remove the read-model database and its write-ahead log."""
        for suffix in ("", "-wal", "-shm"):
            Path(f"{self._db_path}{suffix}").unlink(missing_ok=True)

    def rebuild(self, state: dict[str, Any], generation: int | None = None) -> None:
        """Rebuild the SQLite database from a canonical state dict.

        ``generation`` is the rebuild token ``ensure_fresh`` took before calling.
        If a newer rebuild has started since, this one is superseded and does
        nothing at all -- not just the signature, the table. Letting it run
        would be last-writer-wins: a slow rebuild carrying older data would
        overwrite the newer table that is already there, and the freshness
        check would then correctly report "up to date" for the *wrong* rows.
        Direct callers pass nothing and always rebuild, as before.
        """
        if not self._enabled:
            return
        with self._lock:
            if generation is not None and generation != self._generation:
                LOGGER.debug("Skipping superseded read-model rebuild (generation %s)", generation)
                return
            conn = self._connect()
            games = state.get("games", [])
            if not isinstance(games, list):
                games = []

            def _opt_int(val):
                if val in (None, ""):
                    return None
                try:
                    return int(str(val).strip()[:4]) if isinstance(val, str) and not val.strip().lstrip("-").isdigit() else int(val)
                except (TypeError, ValueError):
                    return None

            def _safe_int(val):
                try:
                    return int(val or 0)
                except (TypeError, ValueError):
                    return 0

            def _opt_float(val):
                if val in (None, ""):
                    return None
                try:
                    num = float(val)
                    return num if math.isfinite(num) else None
                except (TypeError, ValueError):
                    return None

            rows = []
            for game in games:
                if not isinstance(game, dict):
                    continue
                gid = str(game.get("game_id") or "").strip()
                if not gid:
                    continue
                # ``name`` is the canonical library field.  Do not project
                # the legacy ``title`` field into search semantics.
                name = str(game.get("name") or "")
                library_order = len(rows)
                rows.append((
                    gid,
                    name,
                    name,
                    str(game.get("platform") or ""),
                    str(game.get("genre") or ""),
                    str(game.get("developer") or ""),
                    str(game.get("publisher") or ""),
                    str(game.get("series") or ""),
                    str(game.get("region") or ""),
                    _opt_int(game.get("year")),
                    1 if game.get("favorite") else 0,
                    1 if game.get("hidden") else 0,
                    1 if game.get("installed") else 0,
                    1 if game.get("broken") else 0,
                    1 if game.get("portable") else 0,
                    _safe_int(game.get("play_count")),
                    _safe_int(game.get("playtime_seconds")),
                    str(game.get("last_played") or ""),
                    str(game.get("date_added") or ""),
                    _opt_float(game.get("rating")),
                    str(game.get("progress") or ""),
                    str(game.get("esrb") or ""),
                    str(game.get("controller_support") or ""),
                    str(game.get("sort_title") or ""),
                    str(game.get("description") or ""),
                    json.dumps(game, ensure_ascii=False),
                    library_order,
                ))
            with conn:
                conn.execute("DELETE FROM games")
                conn.executemany(
                    """INSERT OR REPLACE INTO games (
                        game_id, name, title, platform, genre, developer, publisher,
                        series, region, year, favorite, hidden, installed, broken,
                        portable, play_count, playtime_seconds, last_played,
                        date_added, rating, progress, esrb, controller_support,
                        sort_title, description, raw_json, library_order
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    rows,
                )

    def invalidate(self) -> None:
        """Mark the read model as stale; next query triggers a rebuild.

        Bumps ``_generation`` as well as dropping the signature: a rebuild that
        was already running when the write landed would otherwise publish its
        own signature on resume and undo the invalidation, leaving the model
        reporting itself fresh for the snapshot the write replaced.
        """
        with self._lock:
            self._signature = None
            self._generation += 1

    def ensure_fresh(self, state: dict[str, Any], signature: tuple[int, int, int]) -> None:
        """Rebuild if the signature has changed since the last rebuild."""
        if not self._enabled:
            return
        with self._lock:
            if self._signature == signature:
                return
            self._generation += 1
            mine = self._generation
        # Rebuild outside the check lock to avoid deadlock with rebuild's own lock
        self.rebuild(state, generation=mine)
        with self._lock:
            # Publish the signature only if no newer rebuild started while this
            # one was running. A-rebuild -> B-rebuild (newer) -> A-resume (older)
            # otherwise leaves _signature naming the *older* snapshot, so every
            # later caller passes the check and is served the wrong rows until
            # something else happens to carry a newer signature.
            if self._generation == mine:
                self._signature = signature

    def set_state_provider(self, provider) -> None:
        """Register the callable that hands over the current state.

        The provider runs on the background thread, so it may read the
        canonical state without making the request that scheduled the rebuild
        wait for it.
        """
        self._state_provider = provider

    def is_fresh(self, signature) -> bool:
        """True when the model holds this snapshot and passed the parity check."""
        with self._lock:
            return self._trusted and self._signature == signature

    def schedule_rebuild(self, state=None, signature=None, delay=None) -> bool:
        """Queue a debounced rebuild on a background thread.

        The caller never waits for the rebuild. When no state is supplied the
        registered provider is asked for the current one on the background
        thread, so scheduling stays cheap for the request that triggered it.
        """
        if not self._enabled:
            return False
        now = time.monotonic()
        with self._lock:
            if self._closing:
                return False
            self._pending_state = state
            self._pending_signature = signature
            if self._pending_since is None:
                self._pending_since = now
            # A steady stream of requests must not postpone the rebuild for
            # ever: past the max wait it runs on the next request.
            if now - self._pending_since >= REBUILD_MAX_WAIT_SECONDS:
                wait = 0.0
            else:
                wait = delay if delay is not None else REBUILD_DEBOUNCE_SECONDS
            if self._timer is not None:
                self._timer.cancel()
            timer = threading.Timer(wait, self._run_pending_rebuild)
            timer.daemon = True
            self._timer = timer
            timer.start()
        return True

    def _run_pending_rebuild(self) -> None:
        self._rebuild_thread_name = threading.current_thread().name
        with self._lock:
            if self._closing:
                return
            self._rebuild_thread = threading.current_thread()
            state = self._pending_state
            signature = self._pending_signature
            self._pending_state = None
            self._pending_signature = None
            self._pending_since = None
            self._timer = None
        try:
            self._execute_pending_rebuild(state, signature)
        finally:
            with self._lock:
                if self._rebuild_thread is threading.current_thread():
                    self._rebuild_thread = None

    def _execute_pending_rebuild(self, state, signature) -> None:
        if state is None:
            provider = self._state_provider
            if provider is None:
                return
            try:
                state, signature = provider()
            except Exception:
                LOGGER.exception("The read-model state provider failed")
                return
        if not isinstance(state, dict):
            return
        with self._lock:
            if self._closing:
                return
        try:
            self.ensure_fresh(state, signature)
        except Exception:
            LOGGER.exception("The background read-model rebuild failed")
            return
        with self._lock:
            if self._closing:
                return
            sig_matches = signature is not None and self._signature == signature
        if not sig_matches:
            return
        # The parity check is the safety net: a projection that disagrees with
        # the canonical state must not answer a read.
        games = state.get("games")
        if not isinstance(games, list):
            return
        if self.query_parity_check(games):
            with self._lock:
                self._trusted = True
        else:
            LOGGER.warning("The read-model parity check failed; reads fall back to the JSON path")
            with self._lock:
                self._trusted = False

    def status(self) -> dict[str, Any]:
        """Diagnostics: is the model on, fresh, trusted, or rebuilding?"""
        with self._lock:
            enabled = self._enabled
            trusted = self._trusted
            fresh = self._signature is not None
            pending = self._pending_state is not None
            rebuilding = self._timer is not None
        return {
            "enabled": enabled,
            "trusted": trusted,
            "fresh": fresh,
            "pending": pending,
            "rebuilding": rebuilding,
            "games": self.count(),
        }

    def query(
        self,
        platform: str | None = None,
        genre: str | None = None,
        favorite: bool | None = None,
        hidden: bool | None = None,
        installed: bool | None = None,
        limit: int = 10000,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Query games with optional filters. Returns list of game dicts."""
        if not self._enabled:
            return []
        clauses = []
        params: list[Any] = []
        if platform:
            clauses.append("platform = ?")
            params.append(platform)
        if genre:
            clauses.append("genre = ?")
            params.append(genre)
        if favorite is not None:
            clauses.append("favorite = ?")
            params.append(1 if favorite else 0)
        if hidden is not None:
            clauses.append("hidden = ?")
            params.append(1 if hidden else 0)
        if installed is not None:
            clauses.append("installed = ?")
            params.append(1 if installed else 0)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        sql = f"SELECT raw_json FROM games{where} ORDER BY library_order, rowid LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        # The lock is the model's own, held across rebuild's DELETE + INSERT
        # transaction. A reader that skips it can observe the post-DELETE,
        # pre-INSERT state and return a truncated or empty result set -- the
        # stdlib serializes individual statements, not transaction boundaries,
        # and the connection is shared with check_same_thread=False.
        with self._lock:
            conn = self._connect()
            rows = conn.execute(sql, params).fetchall()
        return [json.loads(r[0]) for r in rows]

    def search(self, query: str, limit: int = 50) -> list[dict[str, Any]]:
        """Search canonical game names by casefolded substring in library order.

        The v2 API promises substring matching over ``name`` only.  Keeping
        matching here in Python avoids SQLite LIKE/FTS differences for Unicode
        casefolding and treats punctuation and malformed FTS expressions as
        ordinary text.
        """
        if not self._enabled:
            return []
        try:
            limit = max(1, min(int(limit), 200))
        except (TypeError, ValueError):
            limit = 50
        needle = str(query or "").casefold()
        if not needle:
            return []
        # Under the lock, for the same reason as query(): the row set must be
        # read as one consistent snapshot, not across a rebuild's transaction.
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT raw_json FROM games ORDER BY library_order, rowid"
            ).fetchall()
        results = []
        for raw_json, in rows:
            game = json.loads(raw_json)
            if needle in str(game.get("name") or "").casefold():
                results.append(game)
                if len(results) >= limit:
                    break
        return results

    def facets(self, field: str, limit: int = 40) -> list[tuple[str, int]]:
        """Compute facets (value, count) for a given field via GROUP BY."""
        if not self._enabled:
            return []
        allowed = {"platform", "genre", "developer", "publisher", "series", "region", "progress", "esrb"}
        if field not in allowed:
            return []
        sql = f"SELECT {field}, COUNT(*) as cnt FROM games WHERE {field} != '' GROUP BY {field} ORDER BY cnt DESC LIMIT ?"
        with self._lock:
            conn = self._connect()
            rows = conn.execute(sql, [limit]).fetchall()
        return [(r[0], r[1]) for r in rows]

    def count(self) -> int:
        """Return the total number of games in the read model."""
        if not self._enabled:
            return 0
        with self._lock:
            conn = self._connect()
            return conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]

    def close(self) -> None:
        """Close the database connection after joining any in-flight rebuild."""
        with self._lock:
            self._closing = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._pending_state = None
            self._pending_signature = None
            rebuild_thread = self._rebuild_thread
        if rebuild_thread is not None and rebuild_thread is not threading.current_thread():
            rebuild_thread.join(timeout=5.0)
        with self._lock:
            try:
                if self._conn is not None:
                    self._conn.close()
                    self._conn = None
            finally:
                # Callers such as SearchHttpTests reuse the singleton after close().
                self._closing = False

    def query_parity_check(self, json_games: list[dict[str, Any]]) -> bool:
        """Verify that the SQLite read model returns the same games as the JSON path."""
        if not self._enabled:
            return True
        sqlite_games = self.query(limit=100000)
        json_ids = {str(g.get("game_id") or "") for g in json_games if isinstance(g, dict)}
        sqlite_ids = {str(g.get("game_id") or "") for g in sqlite_games if isinstance(g, dict)}
        return json_ids == sqlite_ids
