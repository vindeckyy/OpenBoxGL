//! Optional SQLite-backed read model via bundled `rusqlite` (FTS5 guaranteed).
//! Mirrors `pkg/state/sqlite_readmodel.py` (ADR 0014, ADR 0032, ADR 0101).

use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex as StdMutex};
use std::time::{Duration, Instant};

use parking_lot::Mutex;
use rusqlite::{Connection, params};
use serde_json::{Value, json};

use crate::json_store::{FileSignature, JsonStateStore};

pub const SQLITE_AUTO_THRESHOLD: usize = 5000;
pub const REBUILD_DEBOUNCE_MS: u64 = 750;
pub const REBUILD_MAX_WAIT_MS: u64 = 5000;

const SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS games (
    game_id TEXT PRIMARY KEY,
    name TEXT,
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
"#;

const FTS_SCHEMA: &str = r#"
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
"#;

struct ReadModelMeta {
    signature: Option<FileSignature>,
    generation: u64,
    trusted: bool,
    cached_count: usize,
}

enum RebuildSource {
    Snapshot(Arc<Value>, Option<FileSignature>),
    Store(Arc<JsonStateStore>),
}

#[derive(Default)]
struct RebuildQueue {
    pending: Option<RebuildSource>,
    first_queued_at: Option<Instant>,
    last_queued_at: Option<Instant>,
    rebuilding: bool,
    worker_started: bool,
    shutdown: bool,
    handle: Option<std::thread::JoinHandle<()>>,
}

struct IndexedGameRow {
    gid: String,
    name: String,
    platform: String,
    genre: String,
    developer: String,
    publisher: String,
    series: String,
    region: String,
    year: Option<i64>,
    favorite: i64,
    hidden: i64,
    installed: i64,
    broken: i64,
    portable: i64,
    play_count: i64,
    playtime_seconds: i64,
    last_played: String,
    date_added: String,
    rating: Option<f64>,
    progress: String,
    esrb: String,
    controller_support: String,
    sort_title: String,
    description: String,
    raw_json: String,
    order: i64,
}

/// Read a whole number that may be stored as a JSON float (`120.0`).
fn int_of(value: Option<&Value>) -> i64 {
    value
        .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
        .unwrap_or(0)
}

pub struct SqliteReadModel {
    db_path: PathBuf,
    enabled: Arc<AtomicBool>,
    disabled_explicitly: bool,
    meta: Arc<Mutex<ReadModelMeta>>,
    db: Arc<Mutex<Option<Connection>>>,
    rebuild_queue: Arc<(StdMutex<RebuildQueue>, Condvar)>,
}

impl Drop for SqliteReadModel {
    /// Stop the rebuild worker and wait for it.
    ///
    /// The worker holds strong `Arc` clones of the connection and the queue and
    /// loops forever, so without this the thread and its `-wal`/`-shm` handles
    /// leak for the rest of the process (and block removing the data folder on
    /// Windows).
    fn drop(&mut self) {
        let (lock, cvar) = &*self.rebuild_queue;
        let handle = {
            let mut q = match lock.lock() {
                Ok(g) => g,
                Err(p) => p.into_inner(),
            };
            q.shutdown = true;
            q.pending = None;
            q.first_queued_at = None;
            q.last_queued_at = None;
            let handle = q.handle.take();
            cvar.notify_all();
            handle
        };
        if let Some(handle) = handle {
            let _ = handle.join();
        }
        // Close the connection so the `-wal`/`-shm` files are released.
        *self.db.lock() = None;
    }
}

impl SqliteReadModel {
    pub fn new(db_path: impl Into<PathBuf>) -> Self {
        let raw = env::var("OPENBOX_ENABLE_SQLITE_READ")
            .unwrap_or_default()
            .trim()
            .to_lowercase();
        let enabled = matches!(raw.as_str(), "1" | "true" | "yes");
        let disabled_explicitly = matches!(raw.as_str(), "0" | "false" | "no" | "off");
        Self {
            db_path: db_path.into(),
            enabled: Arc::new(AtomicBool::new(enabled)),
            disabled_explicitly,
            meta: Arc::new(Mutex::new(ReadModelMeta {
                signature: None,
                generation: 0,
                trusted: true,
                cached_count: 0,
            })),
            db: Arc::new(Mutex::new(None)),
            rebuild_queue: Arc::new((StdMutex::new(RebuildQueue::default()), Condvar::new())),
        }
    }

    pub fn enabled(&self) -> bool {
        self.enabled.load(Ordering::Acquire)
    }

    pub fn set_enabled(&self, enabled: bool) {
        self.enabled.store(enabled, Ordering::Release);
    }

    pub fn should_auto_enable(&self, game_count: usize) -> bool {
        if self.enabled.load(Ordering::Acquire) {
            return true;
        }
        if self.disabled_explicitly {
            return false;
        }
        if game_count >= SQLITE_AUTO_THRESHOLD {
            self.enabled.store(true, Ordering::Release);
            return true;
        }
        false
    }

    pub fn is_fresh(&self, sig: Option<FileSignature>) -> bool {
        if !self.enabled.load(Ordering::Acquire) || sig.is_none() {
            return false;
        }
        let meta = self.meta.lock();
        meta.trusted && meta.signature == sig
    }

    pub fn invalidate(&self) {
        let mut meta = self.meta.lock();
        meta.signature = None;
        meta.generation = meta.generation.wrapping_add(1);
    }

    /// Queue a debounced rebuild on a single persistent background worker thread.
    /// Avoids thread-spawn storms under rapid writes while bounding staleness by `REBUILD_MAX_WAIT_MS`.
    pub fn schedule_rebuild(&self, state: Arc<Value>, sig: Option<FileSignature>) {
        self.enqueue_rebuild(RebuildSource::Snapshot(state, sig));
    }

    /// Queue a debounced rebuild that loads the latest committed state from `store` only when
    /// the debounce window fires, so pending tasks never pin an extra `Arc<Value>` and force
    /// copy-on-write clones in `JsonStateStore::update_with_result`.
    pub fn schedule_rebuild_from_store(&self, store: Arc<JsonStateStore>) {
        self.enqueue_rebuild(RebuildSource::Store(store));
    }

    fn enqueue_rebuild(&self, source: RebuildSource) {
        if !self.enabled() {
            return;
        }
        self.invalidate();
        let (lock, cvar) = &*self.rebuild_queue;
        let mut q = match lock.lock() {
            Ok(g) => g,
            Err(p) => p.into_inner(),
        };
        let now = Instant::now();
        if q.first_queued_at.is_none() {
            q.first_queued_at = Some(now);
        }
        q.last_queued_at = Some(now);
        q.pending = Some(source);
        if !q.worker_started && !q.shutdown {
            q.worker_started = true;
            let db_path = self.db_path.clone();
            let enabled = Arc::clone(&self.enabled);
            let meta = Arc::clone(&self.meta);
            let db = Arc::clone(&self.db);
            let queue = Arc::clone(&self.rebuild_queue);
            if let Ok(handle) = std::thread::Builder::new()
                .name("openbox-sqlite-rebuild".to_owned())
                .spawn(move || {
                    Self::rebuild_worker(db_path, enabled, meta, db, queue);
                })
            {
                // Kept so `Drop` can wake and join the worker. Without it the
                // thread (and the SQLite -wal/-shm handles it pins) outlives the
                // read model forever and blocks removing the data folder on
                // Windows.
                q.handle = Some(handle);
            } else {
                q.worker_started = false;
            }
        }
        cvar.notify_all();
    }

    fn rebuild_worker(
        db_path: PathBuf,
        enabled: Arc<AtomicBool>,
        meta: Arc<Mutex<ReadModelMeta>>,
        db: Arc<Mutex<Option<Connection>>>,
        queue: Arc<(StdMutex<RebuildQueue>, Condvar)>,
    ) {
        let (lock, cvar) = &*queue;
        let debounce = Duration::from_millis(REBUILD_DEBOUNCE_MS);
        let max_wait = Duration::from_millis(REBUILD_MAX_WAIT_MS);
        loop {
            let task = {
                let mut q = match lock.lock() {
                    Ok(g) => g,
                    Err(p) => p.into_inner(),
                };
                loop {
                    if q.shutdown {
                        return;
                    }
                    let Some(first_at) = q.first_queued_at else {
                        q = match cvar.wait(q) {
                            Ok(g) => g,
                            Err(p) => p.into_inner(),
                        };
                        continue;
                    };
                    let last_at = q.last_queued_at.unwrap_or(first_at);
                    let now = Instant::now();
                    let debounce_elapsed = now.duration_since(last_at) >= debounce;
                    let max_elapsed = now.duration_since(first_at) >= max_wait;
                    if debounce_elapsed || max_elapsed {
                        q.first_queued_at = None;
                        q.last_queued_at = None;
                        q.rebuilding = true;
                        break q.pending.take();
                    }
                    let wait_dur = debounce
                        .saturating_sub(now.duration_since(last_at))
                        .min(max_wait.saturating_sub(now.duration_since(first_at)));
                    let (guard, _) = match cvar.wait_timeout(q, wait_dur) {
                        Ok(res) => res,
                        Err(p) => p.into_inner(),
                    };
                    q = guard;
                }
            };
            if let Some(source) = task
                && enabled.load(Ordering::Acquire)
            {
                let start_gen = meta.lock().generation;
                let extracted = match source {
                    RebuildSource::Snapshot(st, sig) => Some((Self::extract_rows(&st), sig)),
                    // The snapshot and its signature come from one locked read:
                    // calling `load_readonly()` and `signature()` separately let
                    // an external write in between stamp an older snapshot with
                    // the newer file signature, so a stale index looked fresh.
                    RebuildSource::Store(store) => store
                        .load_readonly_with_signature()
                        .ok()
                        .map(|(st, sig)| (Self::extract_rows(&st), sig)),
                };
                if let Some((rows, sig)) = extracted
                    && let Err(err) =
                        Self::write_rows(&db_path, &enabled, &meta, &db, rows, sig, start_gen)
                {
                    // Swallowing the error left `trusted = true` over an index
                    // that was never written. Mark it untrusted and drop the
                    // connection so the next rebuild starts from a fresh file.
                    tracing::warn!("sqlite read model rebuild failed: {err}");
                    *db.lock() = None;
                    meta.lock().trusted = false;
                }
            }
            let mut q = match lock.lock() {
                Ok(g) => g,
                Err(p) => p.into_inner(),
            };
            q.rebuilding = false;
        }
    }

    fn discard_files(path: &Path) {
        for suffix in ["", "-wal", "-shm"] {
            let mut s = path.as_os_str().to_os_string();
            s.push(suffix);
            let _ = fs::remove_file(PathBuf::from(s));
        }
    }

    fn open_db(path: &Path) -> rusqlite::Result<Connection> {
        if let Some(parent) = path.parent() {
            let _ = fs::create_dir_all(parent);
        }
        let conn = Connection::open(path)?;
        conn.execute_batch(
            "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;",
        )?;
        conn.execute_batch(SCHEMA)?;
        let _ = conn.execute_batch(FTS_SCHEMA);
        Ok(conn)
    }

    fn ensure_conn<'a>(
        slot: &'a mut Option<Connection>,
        db_path: &Path,
    ) -> rusqlite::Result<&'a mut Connection> {
        if slot.is_none() {
            let conn = match Self::open_db(db_path) {
                Ok(c) => c,
                Err(_) => {
                    Self::discard_files(db_path);
                    Self::open_db(db_path)?
                }
            };
            *slot = Some(conn);
        }
        Ok(slot.as_mut().expect("opened"))
    }

    fn extract_rows(state: &Value) -> Vec<IndexedGameRow> {
        let Some(games) = state.get("games").and_then(Value::as_array) else {
            return Vec::new();
        };
        let mut rows = Vec::with_capacity(games.len());
        let mut order: i64 = 0;
        for game in games {
            let Some(obj) = game.as_object() else {
                continue;
            };
            let gid = obj
                .get("game_id")
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("");
            if gid.is_empty() {
                continue;
            }
            let s =
                |k: &str| -> String { obj.get(k).and_then(Value::as_str).unwrap_or("").to_owned() };
            let b = |k: &str| -> i64 {
                i64::from(obj.get(k).and_then(Value::as_bool).unwrap_or(false))
            };
            let year = obj
                .get("year")
                .and_then(|v| {
                    v.as_i64()
                        .or_else(|| v.as_str().and_then(|t| t.trim().parse().ok()))
                })
                .filter(|&y| y != 0);
            let rating = obj
                .get("rating")
                .and_then(Value::as_f64)
                .filter(|&r| r != 0.0);
            let raw_json = serde_json::to_string(game).unwrap_or_else(|_| "{}".to_owned());
            rows.push(IndexedGameRow {
                gid: gid.to_owned(),
                name: s("name"),
                platform: s("platform"),
                genre: s("genre"),
                developer: s("developer"),
                publisher: s("publisher"),
                series: s("series"),
                region: s("region"),
                year,
                favorite: b("favorite"),
                hidden: b("hidden"),
                installed: b("installed"),
                broken: b("broken"),
                portable: b("portable"),
                // Python and JSON round-trips store whole numbers as floats:
                // `as_i64()` returns `None` for `120.0`, which silently wrote 0.
                play_count: int_of(obj.get("play_count")),
                playtime_seconds: int_of(obj.get("playtime_seconds")),
                last_played: s("last_played"),
                date_added: s("date_added"),
                rating,
                progress: s("progress"),
                esrb: s("esrb"),
                controller_support: s("controller_support"),
                sort_title: s("sort_title"),
                description: s("description"),
                raw_json,
                order,
            });
            order += 1;
        }
        rows
    }

    pub fn rebuild(&self, state: &Value, sig: Option<FileSignature>) -> rusqlite::Result<()> {
        if !self.enabled() {
            return Ok(());
        }
        let start_gen = self.meta.lock().generation;
        let rows = Self::extract_rows(state);
        let result = Self::write_rows(
            &self.db_path,
            &self.enabled,
            &self.meta,
            &self.db,
            rows,
            sig,
            start_gen,
        );
        if result.is_err() {
            // An index that was never written must not keep advertising itself
            // as trusted; dropping the connection makes the next attempt open a
            // fresh database instead of reusing a half-broken one.
            *self.db.lock() = None;
            self.meta.lock().trusted = false;
        }
        result
    }

    fn write_rows(
        db_path: &Path,
        enabled: &AtomicBool,
        meta: &Mutex<ReadModelMeta>,
        db: &Mutex<Option<Connection>>,
        rows: Vec<IndexedGameRow>,
        sig: Option<FileSignature>,
        start_gen: u64,
    ) -> rusqlite::Result<()> {
        if !enabled.load(Ordering::Acquire) {
            return Ok(());
        }
        let row_count = rows.len();
        {
            let mut conn_guard = db.lock();
            if !enabled.load(Ordering::Acquire) {
                return Ok(());
            }
            let conn = Self::ensure_conn(&mut conn_guard, db_path)?;
            let tx = conn.transaction()?;
            tx.execute("DELETE FROM games", [])?;
            {
                let mut stmt = tx.prepare_cached(
                    "INSERT OR REPLACE INTO games (
                        game_id, name, title, platform, genre, developer, publisher,
                        series, region, year, favorite, hidden, installed, broken,
                        portable, play_count, playtime_seconds, last_played,
                        date_added, rating, progress, esrb, controller_support,
                        sort_title, description, raw_json, library_order
                    ) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14,?15,?16,?17,?18,?19,?20,?21,?22,?23,?24,?25,?26,?27)",
                )?;
                for row in &rows {
                    stmt.execute(params![
                        row.gid,
                        row.name,
                        row.name,
                        row.platform,
                        row.genre,
                        row.developer,
                        row.publisher,
                        row.series,
                        row.region,
                        row.year,
                        row.favorite,
                        row.hidden,
                        row.installed,
                        row.broken,
                        row.portable,
                        row.play_count,
                        row.playtime_seconds,
                        row.last_played,
                        row.date_added,
                        row.rating,
                        row.progress,
                        row.esrb,
                        row.controller_support,
                        row.sort_title,
                        row.description,
                        row.raw_json,
                        row.order,
                    ])?;
                }
            }
            tx.commit()?;
        }
        let mut meta_guard = meta.lock();
        meta_guard.cached_count = row_count;
        meta_guard.trusted = true;
        if meta_guard.generation == start_gen {
            meta_guard.signature = sig;
        }
        Ok(())
    }

    fn build_fts_query(raw: &str) -> Option<String> {
        // FTS5's unicode61 tokenizer splits on every non-alphanumeric
        // character, so "Half-Life" is indexed as "half" + "life" and
        // "Baldur's" as "baldur" + "s". Deleting the punctuation instead
        // ("halflife"*) matched nothing at all (RC-16).
        const MAX_TERMS: usize = 16;
        let mut terms = Vec::new();
        for tok in raw.split(|c: char| !c.is_alphanumeric() && c != '_') {
            if tok.is_empty() {
                continue;
            }
            terms.push(format!("\"{tok}\"*"));
            if terms.len() >= MAX_TERMS {
                break;
            }
        }
        if terms.is_empty() {
            None
        } else {
            Some(terms.join(" "))
        }
    }

    pub fn search(&self, query: &str, limit: usize) -> Vec<Value> {
        let trimmed = query.trim();
        if trimmed.is_empty() || !self.enabled() {
            return Vec::new();
        }
        let capped = limit.clamp(1, 200) as i64;
        let mut conn_guard = self.db.lock();
        if !self.enabled() {
            return Vec::new();
        }
        let Ok(conn) = Self::ensure_conn(&mut conn_guard, &self.db_path) else {
            return Vec::new();
        };

        let mut out = Vec::new();
        if let Some(fts_query) = Self::build_fts_query(trimmed)
            && let Ok(mut stmt) = conn.prepare_cached(
                "SELECT g.raw_json
                 FROM games_fts f
                 JOIN games g ON g.rowid = f.rowid
                 WHERE games_fts MATCH ?1
                 ORDER BY bm25(games_fts), g.library_order, g.rowid
                 LIMIT ?2",
            )
            && let Ok(rows) = stmt.query_map(params![fts_query, capped], |r| r.get::<_, String>(0))
        {
            for raw in rows.flatten() {
                if let Ok(game) = serde_json::from_str::<Value>(&raw) {
                    out.push(game);
                }
            }
        }

        // Fall back to bounded SQL substring LIKE for mid-word or punctuation queries.
        if out.is_empty() {
            let escaped = trimmed
                .to_lowercase()
                .replace('\\', "\\\\")
                .replace('%', "\\%")
                .replace('_', "\\_");
            let pattern = format!("%{escaped}%");
            if let Ok(mut stmt) = conn.prepare_cached(
                "SELECT raw_json FROM games
                 WHERE lower(name) LIKE ?1 ESCAPE '\\' OR lower(title) LIKE ?1 ESCAPE '\\'
                    OR lower(genre) LIKE ?1 ESCAPE '\\' OR lower(platform) LIKE ?1 ESCAPE '\\'
                    OR lower(developer) LIKE ?1 ESCAPE '\\' OR lower(description) LIKE ?1 ESCAPE '\\'
                 ORDER BY library_order, rowid
                 LIMIT ?2",
            ) && let Ok(rows) =
                stmt.query_map(params![pattern, capped], |r| r.get::<_, String>(0))
            {
                for raw in rows.flatten() {
                    if let Ok(game) = serde_json::from_str::<Value>(&raw) {
                        out.push(game);
                    }
                }
            }
        }
        out
    }

    pub fn count(&self) -> usize {
        if !self.enabled() {
            return 0;
        }
        let mut conn_guard = self.db.lock();
        let Ok(conn) = Self::ensure_conn(&mut conn_guard, &self.db_path) else {
            return 0;
        };
        let n = conn
            .query_row("SELECT COUNT(*) FROM games", [], |r| r.get::<_, i64>(0))
            .map(|n| n.max(0) as usize)
            .unwrap_or(0);
        drop(conn_guard);
        self.meta.lock().cached_count = n;
        n
    }

    pub fn status(&self) -> Value {
        let enabled = self.enabled();
        let (trusted, fresh, mut games) = {
            let meta = self.meta.lock();
            (meta.trusted, meta.signature.is_some(), meta.cached_count)
        };
        if enabled
            && games == 0
            && let Some(mut conn_guard) = self.db.try_lock()
            && let Ok(conn) = Self::ensure_conn(&mut conn_guard, &self.db_path)
            && let Ok(n) = conn.query_row("SELECT COUNT(*) FROM games", [], |r| r.get::<_, i64>(0))
        {
            games = n.max(0) as usize;
            drop(conn_guard);
            self.meta.lock().cached_count = games;
        }
        let (pending, rebuilding) = {
            let (lock, _) = &*self.rebuild_queue;
            match lock.lock() {
                Ok(q) => (q.pending.is_some(), q.rebuilding),
                Err(_) => (false, false),
            }
        };
        json!({
            "enabled": enabled,
            "trusted": trusted,
            "fresh": fresh,
            "pending": pending,
            "rebuilding": rebuilding,
            "games": games,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Barrier;

    #[test]
    fn search_matches_hyphenated_and_apostrophe_titles_and_genres() {
        let dir = tempfile::tempdir().unwrap();
        let rm = SqliteReadModel::new(dir.path().join("sqlite_readmodel.db"));
        rm.set_enabled(true);
        let state = json!({
            "games": [
                {
                    "game_id": "g1",
                    "name": "Half-Life 2",
                    "title": "Half-Life 2",
                    "genre": "Sci-Fi",
                    "developer": "Valve",
                },
                {
                    "game_id": "g2",
                    "name": "Baldur's Gate 3",
                    "title": "Baldur's Gate 3",
                    "genre": "RPG",
                    "developer": "Larian Studios",
                },
                {
                    "game_id": "g3",
                    "name": "Spider-Man",
                    "title": "Spider-Man",
                    "genre": "Action",
                },
            ]
        });
        rm.rebuild(&state, None).unwrap();
        let ids = |rows: Vec<Value>| -> Vec<String> {
            rows.iter()
                .map(|g| g["game_id"].as_str().unwrap_or("").to_owned())
                .collect()
        };
        assert_eq!(ids(rm.search("Half-Life", 10)), vec!["g1".to_owned()]);
        assert_eq!(ids(rm.search("Baldur's Gate", 10)), vec!["g2".to_owned()]);
        assert_eq!(ids(rm.search("Spider-Man", 10)), vec!["g3".to_owned()]);
        // Genres, developers and descriptions are searchable too.
        assert_eq!(ids(rm.search("Sci-Fi", 10)), vec!["g1".to_owned()]);
        assert_eq!(ids(rm.search("Larian", 10)), vec!["g2".to_owned()]);
        // Multi-word queries keep every term separate.
        assert_eq!(ids(rm.search("Half-Life Valve", 10)), vec!["g1".to_owned()]);
    }

    #[test]
    fn enabled_invalidate_is_fresh_status_and_schedule_do_not_block_during_rebuild() {
        let dir = tempfile::tempdir().unwrap();
        let rm = Arc::new(SqliteReadModel::new(dir.path().join("sqlite_readmodel.db")));
        rm.set_enabled(true);
        let sig1 = Some(FileSignature {
            mtime_ns: 100,
            size: 10,
            ino: 1,
        });
        let sig2 = Some(FileSignature {
            mtime_ns: 200,
            size: 20,
            ino: 2,
        });
        let state = Arc::new(json!({
            "games": [{"game_id": "g1", "name": "Chrono Trigger", "platform": "SNES"}]
        }));
        rm.rebuild(&state, sig1).unwrap();
        assert!(rm.is_fresh(sig1));

        // Simulate an in-flight heavy SQLite FTS5 rebuild holding `rm.db` lock.
        let entered = Arc::new(Barrier::new(2));
        let release = Arc::new(Barrier::new(2));
        let rm_bg = Arc::clone(&rm);
        let entered_bg = Arc::clone(&entered);
        let release_bg = Arc::clone(&release);
        let holder = std::thread::spawn(move || {
            let _guard = rm_bg.db.lock();
            entered_bg.wait();
            release_bg.wait();
        });
        entered.wait();

        // While the DB lock is held, all write-path and metadata operations must return immediately.
        let t0 = Instant::now();
        assert!(rm.enabled());
        assert!(rm.should_auto_enable(50_000));
        assert!(rm.is_fresh(sig1));
        rm.invalidate();
        assert!(!rm.is_fresh(sig1));
        let st = rm.status();
        assert_eq!(st["enabled"], json!(true));
        assert_eq!(st["fresh"], json!(false));
        assert_eq!(st["games"], json!(1));
        rm.schedule_rebuild(Arc::clone(&state), sig2);
        let elapsed = t0.elapsed();
        assert!(
            elapsed < Duration::from_millis(200),
            "write-path read_model calls blocked on db lock: {elapsed:?}"
        );

        // Start a rebuild using stale `sig1`, then invalidate mid-rebuild before releasing `db`.
        let rm_rebuild = Arc::clone(&rm);
        let state_rebuild = Arc::clone(&state);
        let start_gen_before = rm.meta.lock().generation;
        let rebuilder = std::thread::spawn(move || {
            let rows = SqliteReadModel::extract_rows(&state_rebuild);
            SqliteReadModel::write_rows(
                &rm_rebuild.db_path,
                &rm_rebuild.enabled,
                &rm_rebuild.meta,
                &rm_rebuild.db,
                rows,
                sig1,
                start_gen_before,
            )
            .unwrap();
        });
        // Bump generation while `rebuilder` is blocked waiting on `db`.
        rm.invalidate();
        release.wait();
        holder.join().unwrap();
        rebuilder.join().unwrap();
        // Stale rebuild must NOT mark `sig1` fresh because generation advanced mid-rebuild.
        assert!(!rm.is_fresh(sig1));
    }

    #[test]
    fn schedule_rebuild_from_store_does_not_pin_state_arc_and_populates_db() {
        let dir = tempfile::tempdir().unwrap();
        let store = Arc::new(JsonStateStore::new(dir.path().join("library.json")));
        let mut initial = openbox_core::default_state();
        initial["games"] = json!([
            {"game_id": "g-store-1", "name": "Super Metroid", "platform": "SNES"}
        ]);
        store.save(&initial).unwrap();

        let rm = SqliteReadModel::new(dir.path().join("sqlite_readmodel.db"));
        rm.set_enabled(true);
        rm.schedule_rebuild_from_store(Arc::clone(&store));

        // While debouncing, `store` cache remains unshared so an immediate write succeeds cleanly.
        let (updated, _) = store
            .update_with_result(|st| {
                st["games"][0]["favorite"] = json!(true);
                Ok(())
            })
            .unwrap();
        drop(updated);
        rm.schedule_rebuild_from_store(Arc::clone(&store));

        let expected_sig = store.signature();
        let deadline = Instant::now() + Duration::from_secs(5);
        while Instant::now() < deadline {
            if rm.is_fresh(expected_sig) {
                break;
            }
            std::thread::sleep(Duration::from_millis(25));
        }
        assert!(rm.is_fresh(expected_sig));
        let hits = rm.search("metroid", 10);
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0]["favorite"], json!(true));
    }
}

#[cfg(test)]
mod rc34_tests {
    use super::*;

    fn state_with_floats() -> Value {
        json!({
            "games": [
                {
                    "game_id": "g1",
                    "name": "Chrono Trigger",
                    "platform": "SNES",
                    "play_count": 7.0,
                    "playtime_seconds": 12345.0,
                },
                {
                    "game_id": "g2",
                    "name": "Quake II",
                    "platform": "PC",
                    "play_count": 3,
                    "playtime_seconds": 90,
                },
            ]
        })
    }

    // RC-34.4: `as_i64()` returns None for 120.0, so Python-written playtime was
    // silently indexed as 0.
    #[test]
    fn float_playtime_and_play_count_are_indexed() {
        let rows = SqliteReadModel::extract_rows(&state_with_floats());
        assert_eq!(rows[0].play_count, 7);
        assert_eq!(rows[0].playtime_seconds, 12345);
        assert_eq!(rows[1].play_count, 3);
        assert_eq!(rows[1].playtime_seconds, 90);
    }

    // RC-34.2: a failed write kept `trusted = true`.
    #[test]
    fn a_failed_rebuild_marks_the_index_untrusted() {
        let dir = tempfile::tempdir().unwrap();
        // The parent of the database path is a regular file, so SQLite cannot
        // open (or create) the database there.
        let blocker = dir.path().join("blocker");
        fs::write(&blocker, b"not a directory").unwrap();
        let rm = SqliteReadModel::new(blocker.join("readmodel.db"));
        rm.set_enabled(true);
        assert!(rm.rebuild(&state_with_floats(), None).is_err());
        let status = rm.status();
        assert_eq!(
            status["trusted"],
            json!(false),
            "a rebuild that never wrote the index must not report it as trusted"
        );
    }

    // RC-34.1: the worker thread outlived the read model forever.
    #[cfg(target_os = "linux")]
    #[test]
    fn dropping_the_read_model_stops_the_rebuild_worker() {
        /// Open file descriptors pointing at `needle`.
        fn open_handles(needle: &str) -> usize {
            let Ok(entries) = fs::read_dir("/proc/self/fd") else {
                return 0;
            };
            entries
                .flatten()
                .filter(|entry| {
                    fs::read_link(entry.path())
                        .map(|target| target.to_string_lossy().contains(needle))
                        .unwrap_or(false)
                })
                .count()
        }

        let dir = tempfile::tempdir().unwrap();
        let db_path = dir.path().join("sqlite_readmodel.db");
        let needle = db_path.to_string_lossy().into_owned();
        let rm = Arc::new(SqliteReadModel::new(&db_path));
        // The worker holds a strong clone of the queue, so the count reaching
        // zero is proof that it exited. Other tests in this binary run their own
        // read model, so only this instance's queue is observed.
        let queue = Arc::downgrade(&rm.rebuild_queue);
        rm.set_enabled(true);
        let state = Arc::new(state_with_floats());
        rm.schedule_rebuild(Arc::clone(&state), None);
        let deadline = Instant::now() + Duration::from_secs(10);
        assert!(queue.strong_count() > 1, "the rebuild worker never started");
        // Wait for the queued rebuild to finish so `drop` joins an idle worker.
        while rm.count() == 0 {
            assert!(Instant::now() < deadline, "the rebuild never wrote rows");
            std::thread::sleep(Duration::from_millis(5));
        }
        assert!(open_handles(&needle) > 0, "the database was never opened");
        drop(rm);
        while queue.strong_count() > 0 {
            assert!(
                Instant::now() < deadline,
                "the rebuild worker must be joined when the read model is dropped"
            );
            std::thread::sleep(Duration::from_millis(5));
        }
        // The connection is closed too, so no handle pins the database or its
        // WAL sidecars.
        assert_eq!(open_handles(&needle), 0, "the database handle was leaked");
        assert!(!db_path.with_extension("db-wal").exists());
    }
}
