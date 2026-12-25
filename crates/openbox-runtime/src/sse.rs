//! Server-Sent Events (SSE) hub, bounded subscriber cap (`503 SSE_BUSY`),
//! and session recap state. Mirrors `pkg/state/sse.py`.

use std::collections::{HashMap, VecDeque};
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use parking_lot::Mutex;
use serde_json::{Map, Value, json};
use tokio::sync::mpsc;

use crate::registry::ProcessRegistry;

pub const SSE_MAX_SUBSCRIBERS: usize = 16;
pub const SSE_QUEUE_SIZE: usize = 128;
pub const SSE_MAX_EVENT_BYTES: usize = 64 * 1024;
pub const SSE_BUSY_RETRY_AFTER: u64 = 5;
pub const SESSION_RA_BASELINE_LIMIT: usize = 64;
const DEDUPE_LAUNCH_LIMIT: usize = 256;

#[derive(Debug, Clone)]
pub struct SseMessage {
    pub kind: String,
    pub data: String,
}

pub struct SseSubscription {
    id: u64,
    pub rx: mpsc::Receiver<SseMessage>,
    hub: Arc<SseHub>,
}

impl Drop for SseSubscription {
    fn drop(&mut self) {
        self.hub.unregister(self.id);
    }
}

pub struct SseHub {
    next_id: AtomicU64,
    subscribers: Mutex<HashMap<u64, mpsc::Sender<SseMessage>>>,
    last_recap: Mutex<Option<Value>>,
    pending_recap_fields: Mutex<Vec<(String, String, Value)>>,
    /// Most recent stopped session in this process: `(launch_id, recap_eligible)`.
    /// Prevents polling recovery from returning an older game's recap for a newer stop.
    last_stopped: Mutex<Option<(String, bool)>>,
    /// Bounded set of launch_ids whose `session.recap` SSE has already been broadcast.
    published_recaps: Mutex<VecDeque<String>>,
    /// Bounded set of launch_ids whose recap was explicitly suppressed (privacy/toggle off).
    suppressed_recaps: Mutex<VecDeque<String>>,
    /// Bounded set of launch_ids whose `stopped` session event has already been emitted.
    emitted_stopped: Mutex<VecDeque<String>>,
    ra_baselines: Mutex<Vec<(String, Value)>>,
}

impl Default for SseHub {
    fn default() -> Self {
        Self::new()
    }
}

#[derive(Debug, Clone)]
pub struct SessionEventParams<'a> {
    pub kind: &'a str,
    pub launch_id: &'a str,
    pub game_name: &'a str,
    pub exit_code: Option<i32>,
    pub seconds: Option<i64>,
    pub timed_out: Option<bool>,
}

impl SseHub {
    pub fn new() -> Self {
        Self {
            next_id: AtomicU64::new(1),
            subscribers: Mutex::new(HashMap::new()),
            last_recap: Mutex::new(None),
            pending_recap_fields: Mutex::new(Vec::new()),
            last_stopped: Mutex::new(None),
            published_recaps: Mutex::new(VecDeque::new()),
            suppressed_recaps: Mutex::new(VecDeque::new()),
            emitted_stopped: Mutex::new(VecDeque::new()),
            ra_baselines: Mutex::new(Vec::new()),
        }
    }

    pub fn subscribe(self: &Arc<Self>) -> Option<SseSubscription> {
        let mut guard = self.subscribers.lock();
        if guard.len() >= SSE_MAX_SUBSCRIBERS {
            return None;
        }
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let (tx, rx) = mpsc::channel(SSE_QUEUE_SIZE);
        guard.insert(id, tx);
        Some(SseSubscription {
            id,
            rx,
            hub: Arc::clone(self),
        })
    }

    fn unregister(&self, id: u64) {
        self.subscribers.lock().remove(&id);
    }

    pub fn subscriber_count(&self) -> usize {
        self.subscribers.lock().len()
    }

    /// Close all active SSE streams immediately (used during graceful server shutdown).
    pub fn shutdown(&self) {
        self.subscribers.lock().clear();
    }

    pub fn broadcast_event(&self, kind: &str, payload: &Value) {
        let Ok(mut data) = serde_json::to_string(payload) else {
            return;
        };
        if data.contains('\r') || data.contains('\n') {
            data = data.replace(['\r', '\n'], " ");
        }
        if data.len() > SSE_MAX_EVENT_BYTES {
            data = format!(r#"{{"truncated":true,"bytes":{}}}"#, data.len());
        }
        let clean_kind: String = kind
            .chars()
            .filter(|c| *c != '\r' && *c != '\n')
            .take(64)
            .collect();
        let msg = SseMessage {
            kind: clean_kind,
            data,
        };
        let mut dead = Vec::new();
        {
            let guard = self.subscribers.lock();
            for (&id, tx) in guard.iter() {
                // Only evict genuinely closed receivers; slow clients drop the single burst message.
                if let Err(mpsc::error::TrySendError::Closed(_)) = tx.try_send(msg.clone()) {
                    dead.push(id);
                }
            }
        }
        if !dead.is_empty() {
            let mut guard = self.subscribers.lock();
            for id in dead {
                guard.remove(&id);
            }
        }
    }

    pub fn session_event(
        &self,
        registry: &ProcessRegistry,
        data_dir: &Path,
        params: SessionEventParams<'_>,
    ) {
        if params.kind == "stopped" && !params.launch_id.is_empty() {
            let mut emitted = self.emitted_stopped.lock();
            if emitted.iter().any(|id| id == params.launch_id) {
                return;
            }
            emitted.push_back(params.launch_id.to_owned());
            while emitted.len() > DEDUPE_LAUNCH_LIMIT {
                emitted.pop_front();
            }
        }
        let mut ev = Map::new();
        ev.insert("kind".into(), Value::String(params.kind.to_owned()));
        ev.insert(
            "launch_id".into(),
            Value::String(params.launch_id.to_owned()),
        );
        ev.insert("game".into(), Value::String(params.game_name.to_owned()));
        ev.insert(
            "time".into(),
            Value::String(
                jiff::Timestamp::now()
                    .to_string()
                    .chars()
                    .take(19)
                    .collect(),
            ),
        );
        if let Some(code) = params.exit_code {
            ev.insert("exit_code".into(), Value::from(code));
        }
        if let Some(t) = params.timed_out {
            ev.insert("timed_out".into(), Value::Bool(t));
        }
        if let Some(s) = params.seconds {
            ev.insert("seconds".into(), Value::from(s));
        }
        let event = registry.record_event(ev);
        if params.kind == "started" {
            let stable_gid = registry
                .lock()
                .running
                .get(params.launch_id)
                .and_then(|v| v.get("stable_game_id"))
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            if !stable_gid.is_empty() {
                self.capture_ra_baseline(data_dir, params.launch_id, &stable_gid);
            }
        }
        self.broadcast_event(params.kind, &event);
    }

    pub fn capture_ra_baseline(&self, data_dir: &Path, launch_id: &str, game_id: &str) {
        if launch_id.is_empty() {
            return;
        }
        let snap = ra_cache_snapshot(data_dir, game_id);
        let mut guard = self.ra_baselines.lock();
        guard.retain(|(k, _)| k != launch_id);
        guard.push((launch_id.to_owned(), snap));
        while guard.len() > SESSION_RA_BASELINE_LIMIT {
            guard.remove(0);
        }
    }

    pub fn pop_ra_baseline(&self, launch_id: &str) -> Option<Value> {
        let mut guard = self.ra_baselines.lock();
        guard
            .iter()
            .position(|(k, _)| k == launch_id)
            .map(|idx| guard.remove(idx).1)
    }

    pub fn store_session_recap(&self, payload: Value) {
        let _ = self.store_session_recap_merged(payload);
    }

    fn store_session_recap_merged(&self, mut payload: Value) -> Value {
        let mut guard = self.last_recap.lock();
        let lid = payload
            .get("launch_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        if !lid.is_empty() {
            let mut pending = self.pending_recap_fields.lock();
            if let Some(obj) = payload.as_object_mut() {
                for (p_lid, key, val) in pending.iter() {
                    if p_lid == &lid {
                        obj.insert(key.clone(), val.clone());
                    }
                }
            }
            pending.retain(|(p_lid, _, _)| p_lid != &lid);
        }
        *guard = Some(payload.clone());
        payload
    }

    pub fn last_session_recap(&self) -> Option<Value> {
        self.last_recap.lock().clone()
    }

    pub fn clear_session_recap(&self) {
        let mut guard = self.last_recap.lock();
        *guard = None;
        self.pending_recap_fields.lock().clear();
    }

    /// Record the most recent stopped session in this process.
    /// If `recap_eligible` is false (e.g. privacy disabled), any cached recap is cleared
    /// and `launch_id` is recorded as recap-suppressed so subsequent `?launch_id=` polls
    /// never fall back to `history` for a launch whose recap was suppressed.
    pub fn record_stopped_launch(&self, launch_id: &str, recap_eligible: bool) {
        if !launch_id.is_empty() {
            *self.last_stopped.lock() = Some((launch_id.to_owned(), recap_eligible));
            if !recap_eligible {
                let mut suppressed = self.suppressed_recaps.lock();
                if !suppressed.iter().any(|id| id == launch_id) {
                    suppressed.push_back(launch_id.to_owned());
                    while suppressed.len() > DEDUPE_LAUNCH_LIMIT {
                        suppressed.pop_front();
                    }
                }
            }
        }
        if !recap_eligible {
            self.clear_session_recap();
        }
    }

    /// True if `launch_id` finished while recaps or history tracking were disabled.
    pub fn is_recap_suppressed(&self, launch_id: &str) -> bool {
        if launch_id.is_empty() {
            return false;
        }
        self.suppressed_recaps
            .lock()
            .iter()
            .any(|id| id == launch_id)
    }

    /// Return `(launch_id, recap_eligible)` for the most recent stopped session in this process.
    pub fn last_stopped_launch(&self) -> Option<(String, bool)> {
        self.last_stopped.lock().clone()
    }

    /// Store and broadcast `session.recap` at most once per `launch_id`.
    /// Returns `true` if published, `false` if deduplicated.
    pub fn publish_session_recap_once(&self, payload: Value) -> bool {
        let launch_id = payload
            .get("launch_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_owned();
        if !launch_id.is_empty() {
            let mut seen = self.published_recaps.lock();
            if seen.iter().any(|id| id == &launch_id) {
                return false;
            }
            seen.push_back(launch_id);
            while seen.len() > DEDUPE_LAUNCH_LIMIT {
                seen.pop_front();
            }
        }
        let stored = self.store_session_recap_merged(payload);
        self.broadcast_event("session.recap", &stored);
        true
    }

    /// Atomically update the cached session recap ONLY if it still belongs to `launch_id`.
    /// Returns `true` if updated, `false` if empty, cleared, or replaced by a newer launch.
    pub fn update_session_recap_for_launch<F>(&self, launch_id: &str, updater: F) -> bool
    where
        F: FnOnce(&mut Value),
    {
        if launch_id.is_empty() {
            return false;
        }
        let mut guard = self.last_recap.lock();
        if let Some(recap) = guard.as_mut()
            && recap.get("launch_id").and_then(Value::as_str) == Some(launch_id)
        {
            updater(recap);
            return true;
        }
        false
    }

    /// Set a single top-level field on the cached recap for `launch_id`, or stash it
    /// atomically if the background job completed before `store_session_recap` ran.
    pub fn patch_session_recap_field(&self, launch_id: &str, key: &str, value: Value) -> bool {
        if launch_id.is_empty() || key.is_empty() {
            return false;
        }
        let mut guard = self.last_recap.lock();
        if let Some(recap) = guard.as_mut()
            && recap.get("launch_id").and_then(Value::as_str) == Some(launch_id)
        {
            if let Some(obj) = recap.as_object_mut() {
                obj.insert(key.to_owned(), value);
                return true;
            }
            return false;
        }
        let mut pending = self.pending_recap_fields.lock();
        pending.retain(|(p_lid, p_key, _)| !(p_lid == launch_id && p_key == key));
        pending.push((launch_id.to_owned(), key.to_owned(), value));
        while pending.len() > SESSION_RA_BASELINE_LIMIT {
            pending.remove(0);
        }
        false
    }
}

pub fn ra_cache_snapshot(data_dir: &Path, game_id: &str) -> Value {
    let gid = game_id.trim();
    if gid.is_empty() || openbox_platform::safe_identifier(gid, "game_id").is_err() {
        return json!({});
    }
    let path = data_dir
        .join("cache")
        .join("retroachievements")
        .join(format!("{gid}.json"));
    std::fs::read_to_string(&path)
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .filter(Value::is_object)
        .unwrap_or_else(|| json!({}))
}
