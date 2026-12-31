//! Central `AppState` coordinating storage, caches, SSE, background jobs,
//! process registry, webhooks, media probe, and graceful shutdown.
//! Mirrors `webapp_state.py` + `openbox.py`.

use std::collections::{BTreeMap, HashSet, VecDeque};
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU16, Ordering};

use openbox_platform::resolved_data_dir;
use openbox_store::{
    JsonStateStore, OperationService, PRIMARY_NAME, SqliteReadModel, StateError,
    normalize_game_ids_in_place,
};
use parking_lot::Mutex;
use rand::RngCore;
use serde_json::Value;
use sha2::{Digest, Sha256};
use tokio::sync::Notify;

fn generate_token_hex() -> String {
    let mut buf = [0u8; 32];
    rand::thread_rng().fill_bytes(&mut buf);
    hex::encode(buf)
}

use crate::cache::CacheCoordinator;
use crate::job_manager::JobManager;
use crate::media_probe::MediaProbeService;
use crate::notifications::{NotificationSpec, add_notification};
use crate::registry::ProcessRegistry;
use crate::sse::SseHub;
use crate::webhooks::{WebhookDispatcher, build_event};

pub type CaptureBeforeHook = Arc<dyn Fn(&Value) -> Option<Value> + Send + Sync>;
pub type PostCommitHook = Arc<dyn Fn(&Value, &mut Value) + Send + Sync>;
pub type CacheInvalidateHook = Arc<dyn Fn() + Send + Sync>;

/// Upper bound on retained install-status entries before finished ones are evicted.
const INSTALL_STATUS_MAX: usize = 64;

/// Classification of how a supervised game session ended.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SessionExitKind {
    /// Direct child process exited cleanly with exit status 0.
    Clean,
    /// A newly observed tracked game process (wrapper/opener/folder/name/reattached)
    /// ran and subsequently closed.
    TrackedClose,
    /// Process exited with a non-zero exit code.
    Failed,
    /// Process was terminated by an OS signal (e.g. SIGTERM / SIGKILL).
    Signaled,
    /// Opener/wrapper exited and no newly spawned game process was observed
    /// before discovery timeout expired.
    NotObserved,
    /// Bounded tracking timeout elapsed while process tracking remained unresolved.
    TimedOut,
    /// Ambiguous or unverified exit (missing exit code, opener launch without
    /// install directory, watcher failure, or unverified identity).
    Ambiguous,
    /// Session terminated/reaped during OpenBox server shutdown.
    Shutdown,
}

impl SessionExitKind {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Clean => "clean",
            Self::TrackedClose => "tracked_close",
            Self::Failed => "failed",
            Self::Signaled => "signaled",
            Self::NotObserved => "not_observed",
            Self::TimedOut => "timed_out",
            Self::Ambiguous => "ambiguous",
            Self::Shutdown => "shutdown",
        }
    }
}

/// Truthful outcome of a finalized game session.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SessionExitOutcome {
    pub kind: SessionExitKind,
    /// OS exit code when available from a direct child exit (`None` for signaled,
    /// missing exit code, detached/reattached close, timeout, or ambiguous exits).
    pub exit_code: Option<i32>,
    /// OS signal number on Unix when terminated by a signal.
    pub signal: Option<i32>,
    /// True when discovery or bounded tracking timeout fired.
    pub timed_out: bool,
    /// True when a real game process was confirmed observed running.
    pub observed_game: bool,
    /// Optional human-readable explanation for non-clean / unreliable exits.
    pub reason: Option<String>,
}

impl SessionExitOutcome {
    pub fn clean() -> Self {
        Self {
            kind: SessionExitKind::Clean,
            exit_code: Some(0),
            signal: None,
            timed_out: false,
            observed_game: true,
            reason: None,
        }
    }

    pub fn tracked_close() -> Self {
        Self {
            kind: SessionExitKind::TrackedClose,
            exit_code: None,
            signal: None,
            timed_out: false,
            observed_game: true,
            reason: None,
        }
    }

    pub fn failed(code: i32) -> Self {
        let nonzero = if code == 0 { -1 } else { code };
        Self {
            kind: SessionExitKind::Failed,
            exit_code: Some(nonzero),
            signal: None,
            timed_out: false,
            observed_game: true,
            reason: Some(format!("Process exited with code {nonzero}.")),
        }
    }

    pub fn signaled(sig: Option<i32>) -> Self {
        let reason = match sig {
            Some(s) => format!("Process was terminated by signal {s}."),
            None => "Process was terminated by a signal.".to_owned(),
        };
        Self {
            kind: SessionExitKind::Signaled,
            exit_code: None,
            signal: sig,
            timed_out: false,
            observed_game: true,
            reason: Some(reason),
        }
    }

    pub fn not_observed(reason: impl Into<String>) -> Self {
        Self {
            kind: SessionExitKind::NotObserved,
            exit_code: None,
            signal: None,
            timed_out: true,
            observed_game: false,
            reason: Some(reason.into()),
        }
    }

    pub fn timed_out(reason: impl Into<String>) -> Self {
        Self {
            kind: SessionExitKind::TimedOut,
            exit_code: None,
            signal: None,
            timed_out: true,
            observed_game: true,
            reason: Some(reason.into()),
        }
    }

    pub fn ambiguous(reason: impl Into<String>) -> Self {
        Self {
            kind: SessionExitKind::Ambiguous,
            exit_code: None,
            signal: None,
            timed_out: false,
            observed_game: false,
            reason: Some(reason.into()),
        }
    }

    pub fn shutdown(reason: impl Into<String>) -> Self {
        Self {
            kind: SessionExitKind::Shutdown,
            exit_code: None,
            signal: None,
            timed_out: false,
            observed_game: true,
            reason: Some(reason.into()),
        }
    }

    /// True only when the game closed cleanly (direct exit 0 or confirmed tracked game close).
    pub fn is_clean(&self) -> bool {
        matches!(
            self.kind,
            SessionExitKind::Clean | SessionExitKind::TrackedClose
        )
    }

    /// True when the exit is ambiguous, timed out, not observed, or forced by shutdown.
    /// Unreliable exits MUST NOT trigger automatic save backups, checkpoint promotion,
    /// store-client close, or success claims.
    pub fn is_unreliable(&self) -> bool {
        matches!(
            self.kind,
            SessionExitKind::NotObserved
                | SessionExitKind::TimedOut
                | SessionExitKind::Ambiguous
                | SessionExitKind::Shutdown
        )
    }

    /// True when a concrete game process exit was observed (clean, tracked close, failed, or signaled).
    pub fn is_confirmed_exit(&self) -> bool {
        !self.is_unreliable()
    }

    /// Scalar integer exit code for legacy history/event fields.
    /// Never maps a missing exit code or unreliable exit to 0.
    pub fn reported_exit_code(&self) -> i32 {
        match self.kind {
            SessionExitKind::Clean | SessionExitKind::TrackedClose => 0,
            SessionExitKind::Failed => self.exit_code.filter(|&c| c != 0).unwrap_or(-1),
            SessionExitKind::Signaled => self.signal.map(|s| -s).unwrap_or(-1),
            SessionExitKind::NotObserved
            | SessionExitKind::TimedOut
            | SessionExitKind::Ambiguous
            | SessionExitKind::Shutdown => -1,
        }
    }
}

/// Immutable post-session context delivered to the registered `PostSessionHook`.
#[derive(Debug, Clone)]
pub struct PostSessionEvent {
    pub game_id: String,
    pub launch_id: String,
    pub game_name: String,
    pub platform: String,
    pub started_at: String,
    pub stopped_at: String,
    pub seconds: i64,
    pub outcome: SessionExitOutcome,
    pub history_enabled: bool,
    pub recap_enabled: bool,
    /// Deterministic SHA-256 fingerprint of the game's `save_paths` captured at launch time.
    pub save_paths_fingerprint: Option<String>,
}

/// Deterministic SHA-256 fingerprint of a game's configured `save_paths`.
/// Shared between session launch (`openbox-emulators`) and post-session backups (`openbox-sync`)
/// to detect save-mapping edits made while a session is running.
pub fn save_paths_fingerprint(game: &Value) -> String {
    let mut paths: Vec<String> = game
        .get("save_paths")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_owned)
                .collect()
        })
        .unwrap_or_default();
    paths.sort();
    paths.dedup();
    let mut hasher = Sha256::new();
    for p in paths {
        hasher.update(p.as_bytes());
        hasher.update(b"\0");
    }
    hex::encode(hasher.finalize())
}

/// Narrow post-session callback registered at CLI bootstrap (e.g. for Save Vault / ZIP on-close).
/// Runs outside all process and state locks after session commit and performance restore,
/// immediately before `session.recap` is cached/broadcast. Returning `Some(Value::Object(map))`
/// merges additive outcome fields (e.g. `vault`, `zip_backup`) into the recap payload when
/// recaps are enabled.
pub type PostSessionHook =
    Arc<dyn Fn(&Arc<AppState>, &PostSessionEvent) -> Option<Value> + Send + Sync>;

const FINALIZED_LAUNCH_CAP: usize = 512;

#[derive(Default)]
struct SessionFinalizerTracker {
    finalizing: HashSet<String>,
    finalized: VecDeque<String>,
    finalized_set: HashSet<String>,
}

impl SessionFinalizerTracker {
    fn claim(&mut self, launch_id: &str) -> bool {
        if launch_id.is_empty()
            || self.finalizing.contains(launch_id)
            || self.finalized_set.contains(launch_id)
        {
            return false;
        }
        self.finalizing.insert(launch_id.to_owned());
        true
    }

    fn mark_finalized(&mut self, launch_id: &str) {
        if launch_id.is_empty() {
            return;
        }
        self.finalizing.remove(launch_id);
        if self.finalized_set.insert(launch_id.to_owned()) {
            self.finalized.push_back(launch_id.to_owned());
            while self.finalized.len() > FINALIZED_LAUNCH_CAP {
                if let Some(evicted) = self.finalized.pop_front() {
                    self.finalized_set.remove(&evicted);
                }
            }
        }
    }

    fn is_claimed_or_done(&self, launch_id: &str) -> bool {
        self.finalizing.contains(launch_id) || self.finalized_set.contains(launch_id)
    }

    fn is_done(&self, launch_id: &str) -> bool {
        self.finalized_set.contains(launch_id)
    }
}

pub struct AppState {
    pub data_dir: PathBuf,
    pub root_dir: PathBuf,
    pub token: String,
    pub store: Arc<JsonStateStore>,
    pub read_model: Arc<SqliteReadModel>,
    pub operations: Arc<OperationService>,
    pub jobs: Arc<JobManager>,
    pub sse: Arc<SseHub>,
    pub registry: Arc<ProcessRegistry>,
    pub cache: Arc<CacheCoordinator>,
    pub media_probe: Arc<MediaProbeService>,
    pub webhooks: Mutex<Option<WebhookDispatcher>>,
    /// Handle captured at startup so webhook deliveries can be spawned from
    /// OS threads that have no Tokio runtime context of their own (RC-09).
    rt_handle: Mutex<Option<tokio::runtime::Handle>>,
    pub startup_errors: Mutex<Vec<String>>,
    pub bound_port: AtomicU16,
    /// Whether the shell is in Big Box mode. Per-instance so two servers (or two
    /// tests) in one process cannot observe each other's mode (RH-25).
    bigbox_entered: AtomicBool,
    pub shutdown_notify: Arc<Notify>,
    capture_before_hook: Mutex<Option<CaptureBeforeHook>>,
    sync_hook: Mutex<Option<PostCommitHook>>,
    post_session_hook: Mutex<Option<PostSessionHook>>,
    cache_invalidate_hooks: Mutex<BTreeMap<&'static str, CacheInvalidateHook>>,
    session_finalizers: Mutex<SessionFinalizerTracker>,
    /// Install status per job key (Gameyfin installs). Per-instance so two servers
    /// (or two tests) in one process cannot observe each other's installs, and
    /// bounded so terminal entries never accumulate process-wide (RH-98).
    install_status: Mutex<BTreeMap<String, Value>>,
}

impl AppState {
    pub fn new(data_dir: Option<PathBuf>, root_dir: PathBuf, token: Option<String>) -> Arc<Self> {
        let data_dir = data_dir.unwrap_or_else(resolved_data_dir);
        let _ = std::fs::create_dir_all(&data_dir);
        let token = token.unwrap_or_else(generate_token_hex);
        let store = Arc::new(JsonStateStore::new(data_dir.join(PRIMARY_NAME)));
        let read_model = Arc::new(SqliteReadModel::new(data_dir.join("sqlite_readmodel.db")));
        let operations = Arc::new(OperationService::new(&data_dir));
        let sse = Arc::new(SseHub::new());
        {
            let sse_obs = Arc::clone(&sse);
            operations.set_observer(Arc::new(move |event_name, payload| {
                sse_obs.broadcast_event(event_name, payload);
            }));
        }
        let jobs = JobManager::new(Arc::clone(&operations));
        let registry = Arc::new(ProcessRegistry::new());
        let cache = Arc::new(CacheCoordinator::new());
        let media_probe = Arc::new(MediaProbeService::new(&data_dir));

        Arc::new(Self {
            data_dir,
            root_dir,
            token,
            store,
            read_model,
            operations,
            jobs,
            sse,
            registry,
            cache,
            media_probe,
            webhooks: Mutex::new(None),
            rt_handle: Mutex::new(tokio::runtime::Handle::try_current().ok()),
            startup_errors: Mutex::new(Vec::new()),
            bound_port: AtomicU16::new(0),
            bigbox_entered: AtomicBool::new(false),
            shutdown_notify: Arc::new(Notify::new()),
            capture_before_hook: Mutex::new(None),
            sync_hook: Mutex::new(None),
            post_session_hook: Mutex::new(None),
            cache_invalidate_hooks: Mutex::new(BTreeMap::new()),
            session_finalizers: Mutex::new(SessionFinalizerTracker::default()),
            install_status: Mutex::new(BTreeMap::new()),
        })
    }

    pub fn set_sync_hook(&self, hook: PostCommitHook) {
        *self.sync_hook.lock() = Some(hook);
    }

    /// Record the server's Tokio runtime so webhooks work from any thread.
    pub fn set_runtime_handle(&self, handle: tokio::runtime::Handle) {
        *self.rt_handle.lock() = Some(handle);
    }

    /// The runtime handle used to drive webhook deliveries, if one is known.
    pub fn runtime_handle(&self) -> Option<tokio::runtime::Handle> {
        self.rt_handle
            .lock()
            .clone()
            .or_else(|| tokio::runtime::Handle::try_current().ok())
    }

    pub fn set_sync_hooks(&self, capture_before: CaptureBeforeHook, post_commit: PostCommitHook) {
        *self.capture_before_hook.lock() = Some(capture_before);
        *self.sync_hook.lock() = Some(post_commit);
    }

    pub fn set_post_session_hook(&self, hook: PostSessionHook) {
        *self.post_session_hook.lock() = Some(hook);
    }

    pub fn clear_post_session_hook(&self) {
        *self.post_session_hook.lock() = None;
    }

    pub fn register_cache_invalidate_hook(&self, name: &'static str, hook: CacheInvalidateHook) {
        self.cache_invalidate_hooks.lock().insert(name, hook);
    }

    /// Invoke the registered post-session hook outside all locks. Panics inside the
    /// hook are caught and logged so session finalization always completes cleanly.
    pub fn invoke_post_session_hook(self: &Arc<Self>, event: &PostSessionEvent) -> Option<Value> {
        let hook = self.post_session_hook.lock().clone()?;
        match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| hook(self, event))) {
            Ok(res) => res,
            Err(_) => {
                tracing::error!(
                    launch_id = %event.launch_id,
                    game_id = %event.game_id,
                    "post-session hook panicked; continuing finalization"
                );
                None
            }
        }
    }

    /// Atomically claim single-finalizer ownership for `launch_id`.
    /// Returns `true` for at most one owner per `launch_id`.
    pub fn claim_session_finalizer(&self, launch_id: &str) -> bool {
        self.session_finalizers.lock().claim(launch_id)
    }

    /// Mark `launch_id` as completely finalized.
    pub fn mark_session_finalized(&self, launch_id: &str) {
        self.session_finalizers.lock().mark_finalized(launch_id);
    }

    /// True if `launch_id` is currently being finalized or has already been finalized.
    pub fn is_session_finalized_or_finalizing(&self, launch_id: &str) -> bool {
        self.session_finalizers.lock().is_claimed_or_done(launch_id)
    }

    /// True ONLY after `launch_id` has completed full finalization (state commit, perf restore,
    /// post-session hook, recap publish, and `stopped` event).
    pub fn is_session_finalized(&self, launch_id: &str) -> bool {
        self.session_finalizers.lock().is_done(launch_id)
    }

    fn maybe_invalidate_recap_for_state(&self, state: &Value) {
        let settings = state.get("settings");
        let track = settings
            .and_then(|s| s.get("track_session_history"))
            .and_then(Value::as_bool)
            .unwrap_or(true);
        let recap_on = settings
            .and_then(|s| s.get("session_recap_enabled"))
            .and_then(Value::as_bool)
            .unwrap_or(true);
        if !track || !recap_on {
            self.sse.clear_session_recap();
        }
    }

    pub fn load_state(&self) -> Result<Value, StateError> {
        self.store.load()
    }

    pub fn load_state_view(&self) -> Result<Arc<Value>, StateError> {
        self.store.load_readonly()
    }

    pub fn invalidate_caches(&self) {
        self.cache.invalidate_all();
        self.media_probe.clear_caches();
        let hooks: Vec<CacheInvalidateHook> = self
            .cache_invalidate_hooks
            .lock()
            .values()
            .cloned()
            .collect();
        for hook in hooks {
            hook();
        }
    }

    pub fn bump_media_epoch(&self) {
        self.cache.bump_media_epoch();
        self.media_probe.clear_caches();
    }

    pub fn transact_state<T, F>(&self, mutator: F) -> Result<(Arc<Value>, T), StateError>
    where
        F: FnOnce(&mut Value) -> Result<T, StateError>,
    {
        let capture = self.capture_before_hook.lock().clone();
        let hook = self.sync_hook.lock().clone();
        let mut out_slot: Option<T> = None;
        let state = self.store.update(|current| {
            let before = if hook.is_some() {
                if let Some(ref cap) = capture {
                    cap(current)
                } else {
                    Some(current.clone())
                }
            } else {
                None
            };
            let out = mutator(current)?;
            if hook.is_some() {
                // Transaction hooks must observe canonical identities; the store assigns
                // them only after this closure returns.
                normalize_game_ids_in_place(current);
            }
            if let Some(h) = &hook {
                // Pass `Value::Null` when capture returned `None` so enabling
                // sync/journal triggers bootstrap_local_catalog (RC-04).
                let sentinel = Value::Null;
                let prev = before.as_ref().unwrap_or(&sentinel);
                h(prev, current);
            }
            out_slot = Some(out);
            Ok(())
        })?;
        self.invalidate_caches();
        self.maybe_invalidate_recap_for_state(&state);
        let game_count = state
            .get("games")
            .and_then(Value::as_array)
            .map(Vec::len)
            .unwrap_or(0);
        if self.read_model.enabled() || self.read_model.should_auto_enable(game_count) {
            self.read_model
                .schedule_rebuild_from_store(Arc::clone(&self.store));
        }
        Ok((
            state,
            out_slot.expect("mutator succeeded and populated output"),
        ))
    }

    /// Transactional mutation for local-only state fields (e.g., favorites, queue, notifications,
    /// settings, profiles) that cannot alter shared catalog fields. Mirrors Python's
    /// `openbox.local_only_mutation` so no catalog snapshot is taken before/after the write.
    pub fn transact_local_state<T, F>(&self, mutator: F) -> Result<(Arc<Value>, T), StateError>
    where
        F: FnOnce(&mut Value) -> Result<T, StateError>,
    {
        let (state, out) = self.store.update_with_result(mutator)?;
        self.invalidate_caches();
        self.maybe_invalidate_recap_for_state(&state);
        let game_count = state
            .get("games")
            .and_then(Value::as_array)
            .map(Vec::len)
            .unwrap_or(0);
        if self.read_model.enabled() || self.read_model.should_auto_enable(game_count) {
            self.read_model
                .schedule_rebuild_from_store(Arc::clone(&self.store));
        }
        Ok((state, out))
    }

    pub fn emit_notification(&self, spec: NotificationSpec<'_>) {
        let _ = self.transact_state(|state| {
            add_notification(state, spec);
            Ok(())
        });
    }

    pub fn publish_webhook_event(self: &Arc<Self>, event: &str, data: &Value) -> String {
        let Ok(envelope) = build_event(event, data, None, None) else {
            return String::new();
        };
        let event_id = envelope
            .get("id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let configs = self
            .load_state_view()
            .ok()
            .and_then(|s| s.get("settings")?.get("webhooks")?.as_array().cloned())
            .unwrap_or_default();
        if configs.is_empty() {
            return event_id;
        }
        // Without a runtime handle the delivery loop would be dropped on the
        // floor, so never cache a dispatcher in that case: a later event from
        // a thread that does have a runtime must still be delivered (RC-09).
        let Some(handle) = self.runtime_handle() else {
            tracing::debug!(
                event = %event,
                "webhook event skipped: no Tokio runtime handle for deliveries"
            );
            return event_id;
        };
        let mut guard = self.webhooks.lock();
        let dispatcher = guard.get_or_insert_with(|| {
            let app = Arc::clone(self);
            let port_app = Arc::clone(self);
            WebhookDispatcher::spawn_with_port_fn(
                Arc::new(
                    move |webhook_id, _ev_id, status, error, sent_at, terminal| {
                        let app = Arc::clone(&app);
                        // Recording the outcome transacts the state store: a
                        // cross-process file lock plus fsync. Never run that on a
                        // Tokio worker thread.
                        // Fire-and-forget; the join handle is intentionally unused.
                        let _join = tokio::task::spawn_blocking(move || {
                            let _ = app.transact_local_state(|st| {
                                if let Some(hooks) = st
                                    .get_mut("settings")
                                    .and_then(|s| s.get_mut("webhooks"))
                                    .and_then(Value::as_array_mut)
                                {
                                    for hook in hooks {
                                        if hook.get("id").and_then(Value::as_str)
                                            == Some(webhook_id.as_str())
                                            && let Some(obj) = hook.as_object_mut()
                                        {
                                            obj.insert(
                                                "last_status".into(),
                                                status.map(Value::from).unwrap_or(Value::Null),
                                            );
                                            obj.insert(
                                                "last_error".into(),
                                                Value::String(error.clone()),
                                            );
                                            if !sent_at.is_empty() {
                                                obj.insert(
                                                    "last_sent_at".into(),
                                                    Value::String(sent_at.clone()),
                                                );
                                            }
                                            if terminal {
                                                obj.insert(
                                                    "last_delivery_at".into(),
                                                    Value::String(if sent_at.is_empty() {
                                                        jiff::Timestamp::now().to_string()
                                                    } else {
                                                        sent_at.clone()
                                                    }),
                                                );
                                            }
                                            break;
                                        }
                                    }
                                }
                                Ok(())
                            });
                        });
                    },
                ),
                &handle,
                Arc::new(move || {
                    let p = port_app.port();
                    (p != 0).then_some(p)
                }),
            )
        });
        dispatcher.enqueue(&configs, &envelope);
        event_id
    }

    pub fn request_shutdown(&self) {
        self.sse.shutdown();
        self.jobs.shutdown();
        self.shutdown_notify.notify_waiters();
    }

    pub async fn shutdown_webhooks(&self, timeout: std::time::Duration) {
        let dispatcher = self.webhooks.lock().take();
        if let Some(d) = dispatcher {
            d.shutdown(timeout).await;
        }
    }

    pub fn port(&self) -> u16 {
        self.bound_port.load(Ordering::Acquire)
    }

    pub fn set_port(&self, port: u16) {
        self.bound_port.store(port, Ordering::Release);
    }

    /// Enter Big Box mode, returning the previous state.
    pub fn enter_bigbox(&self) -> bool {
        self.bigbox_entered.swap(true, Ordering::AcqRel)
    }

    /// Leave Big Box mode. Returns `true` only for the traversal that actually
    /// entered it, so `bigbox_shutdown_commands` never run for a client that never
    /// entered (RH-25).
    pub fn leave_bigbox(&self) -> bool {
        self.bigbox_entered.swap(false, Ordering::AcqRel)
    }

    /// Read the install status recorded for `key` (RH-98).
    pub fn install_status(&self, key: &str) -> Option<Value> {
        self.install_status.lock().get(key).cloned()
    }

    /// Claim the install slot for `key`. Returns `false` when an install is already
    /// in flight, so the caller can answer `installing` instead of queueing a
    /// second worker (RH-98).
    pub fn begin_install(&self, key: &str, value: Value) -> bool {
        let mut map = self.install_status.lock();
        if map
            .get(key)
            .and_then(|job| job.get("state"))
            .and_then(Value::as_str)
            == Some("installing")
        {
            return false;
        }
        if map.len() >= INSTALL_STATUS_MAX {
            map.retain(|_, job| {
                matches!(job.get("state").and_then(Value::as_str), Some("installing"))
            });
        }
        map.insert(key.to_owned(), value);
        true
    }

    /// Record the terminal status of an install (RH-98).
    pub fn finish_install(&self, key: &str, value: Value) {
        self.install_status.lock().insert(key.to_owned(), value);
    }

    /// Drop an install slot, e.g. when the background job could not be queued.
    /// Without this a failed submit left `state: installing` behind forever, which
    /// permanently rejected every retry for that game (RH-98).
    pub fn cancel_install(&self, key: &str) {
        self.install_status.lock().remove(key);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn test_app(dir: &std::path::Path) -> Arc<AppState> {
        AppState::new(Some(dir.join("data")), dir.to_path_buf(), None)
    }

    /// RH-98: install slots belong to the instance, and a slot released after a failed
    /// submit can be claimed again.
    #[test]
    fn install_status_is_per_instance_and_cancellable() {
        let dir = tempfile::tempdir().unwrap();
        let first = test_app(dir.path());
        let second = test_app(dir.path());

        assert!(
            first.begin_install("gameyfin:42", json!({"state": "installing"})),
            "first claim succeeds"
        );
        assert!(
            !first.begin_install("gameyfin:42", json!({"state": "installing"})),
            "a second claim sees the in-flight install"
        );
        // A different instance starts empty: two servers in one process never share
        // install state.
        assert!(second.install_status("gameyfin:42").is_none());
        assert!(second.begin_install("gameyfin:42", json!({"state": "installing"})));

        // Releasing the slot (failed `jobs.submit`) allows a retry.
        first.cancel_install("gameyfin:42");
        assert!(first.install_status("gameyfin:42").is_none());
        assert!(first.begin_install("gameyfin:42", json!({"state": "installing"})));

        first.finish_install("gameyfin:42", json!({"state": "done"}));
        assert_eq!(
            first.install_status("gameyfin:42"),
            Some(json!({"state": "done"}))
        );
        // A finished entry no longer blocks a fresh install.
        assert!(first.begin_install("gameyfin:42", json!({"state": "installing"})));
    }

    /// RH-98: terminal entries are evicted instead of accumulating process-wide.
    #[test]
    fn install_status_evicts_finished_entries() {
        let dir = tempfile::tempdir().unwrap();
        let app = test_app(dir.path());
        for i in 0..(INSTALL_STATUS_MAX + 8) {
            app.finish_install(&format!("gameyfin:{i}"), json!({"state": "done"}));
        }
        app.begin_install("gameyfin:active", json!({"state": "installing"}));
        assert!(
            app.install_status("gameyfin:active").is_some(),
            "an in-flight install is never evicted"
        );
        assert!(
            app.install_status("gameyfin:0").is_none(),
            "finished entries are evicted once the map is full"
        );
    }
}
