//! Process registry — single source of truth for active game session globals
//! and per-game save-operation reservations (ADR 0007 lock-order safe).
//! Mirrors `pkg/state/registry.py`.

use std::collections::HashMap;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use parking_lot::Mutex;
use serde::{Deserialize, Serialize};
use serde_json::Value;

pub const SESSION_EVENTS_CAP: usize = 100;

static SAVE_OP_TOKEN_SEQ: AtomicU64 = AtomicU64::new(1);

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SessionInfo {
    pub launch_id: String,
    pub stable_game_id: String,
    pub pid: u32,
    pub pgid: i32,
    pub proc_start_time: f64,
    pub cmd_fingerprint: String,
    pub game_name: String,
}

/// Per-game active save operation (close-time finalization, real restore, scheduled/manual backup).
/// Never held as a mutex across I/O; tracked inside `ProcessRegistry` via short-lived lock ops
/// and released automatically by `SaveReservationGuard::drop`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SaveOperationReservation {
    pub token_id: u64,
    pub game_id: String,
    pub kind: String,
    pub launch_id: String,
    pub label: String,
    pub job_ids: Vec<String>,
    pub started_at: String,
}

#[derive(Debug, Clone)]
pub enum SaveOperationConflict {
    GameRunning { game_id: String },
    ActiveSaveOp(Box<SaveOperationReservation>),
}

impl SaveOperationConflict {
    pub fn message(&self) -> String {
        match self {
            SaveOperationConflict::GameRunning { .. } => {
                "Cannot modify saves while this game is running.".to_owned()
            }
            SaveOperationConflict::ActiveSaveOp(op) => {
                if op.kind == "finalizing_backup" {
                    "Finishing backup for this game. Wait a moment or cancel the backup first."
                        .to_owned()
                } else if op.kind == "restoring_saves" {
                    "A save restore is already in progress for this game.".to_owned()
                } else {
                    "Another save operation is already in progress for this game.".to_owned()
                }
            }
        }
    }
}

/// RAII guard that releases a per-game save reservation on completion, cancellation, error, or shutdown.
pub struct SaveReservationGuard {
    registry: Arc<ProcessRegistry>,
    game_id: String,
    token_id: u64,
}

impl SaveReservationGuard {
    pub fn game_id(&self) -> &str {
        &self.game_id
    }

    pub fn token_id(&self) -> u64 {
        self.token_id
    }

    pub fn attach_job(&self, job_id: &str) {
        self.registry
            .attach_save_op_job(&self.game_id, self.token_id, job_id);
    }
}

impl Drop for SaveReservationGuard {
    fn drop(&mut self) {
        self.registry.release_save_op(&self.game_id, self.token_id);
    }
}

#[derive(Debug, Default)]
pub struct RegistryState {
    pub running: HashMap<String, Value>,
    pub pending_launches: HashMap<String, Value>,
    pub save_operations: HashMap<String, SaveOperationReservation>,
    pub session_events: Vec<Value>,
    pub event_sequence: u64,
}

pub struct ProcessRegistry {
    inner: Mutex<RegistryState>,
}

impl Default for ProcessRegistry {
    fn default() -> Self {
        Self::new()
    }
}

impl ProcessRegistry {
    pub fn new() -> Self {
        Self {
            inner: Mutex::new(RegistryState::default()),
        }
    }

    pub fn lock(&self) -> parking_lot::MutexGuard<'_, RegistryState> {
        self.inner.lock()
    }

    pub fn is_empty(&self) -> bool {
        self.inner.lock().running.is_empty()
    }

    pub fn running_snapshot(&self) -> HashMap<String, Value> {
        self.inner.lock().running.clone()
    }

    pub fn events_snapshot(&self) -> Vec<Value> {
        self.inner.lock().session_events.clone()
    }

    fn running_matches_game(
        guard: &RegistryState,
        game_id: &str,
        exclude_launch_id: Option<&str>,
    ) -> bool {
        if game_id.is_empty() {
            return false;
        }
        let in_running = guard.running.iter().any(|(lid, entry)| {
            if exclude_launch_id.is_some_and(|ex| !ex.is_empty() && lid == ex) {
                return false;
            }
            entry.get("stable_game_id").and_then(Value::as_str) == Some(game_id)
                || entry.get("game_id").and_then(Value::as_str) == Some(game_id)
        });
        if in_running {
            return true;
        }
        guard.pending_launches.contains_key(game_id)
    }

    /// Check whether `game_id` currently has an active or pending launch session.
    pub fn is_game_running(&self, game_id: &str, exclude_launch_id: Option<&str>) -> bool {
        let guard = self.inner.lock();
        Self::running_matches_game(&guard, game_id, exclude_launch_id)
    }

    /// Atomically acquire a per-game save-operation reservation (never global).
    /// Lock ordering (ADR 0007): acquires `self.inner` briefly, checks/inserts, and releases
    /// before any disk I/O, state transaction, or job wait.
    pub fn try_reserve_save_op(
        self: &Arc<Self>,
        game_id: &str,
        kind: &str,
        launch_id: &str,
        label: &str,
        block_if_running: bool,
        exclude_launch_id: Option<&str>,
    ) -> Result<SaveReservationGuard, SaveOperationConflict> {
        let gid = game_id.trim();
        let token_id = SAVE_OP_TOKEN_SEQ.fetch_add(1, Ordering::Relaxed);
        let mut guard = self.inner.lock();
        if block_if_running && Self::running_matches_game(&guard, gid, exclude_launch_id) {
            return Err(SaveOperationConflict::GameRunning {
                game_id: gid.to_owned(),
            });
        }
        if let Some(existing) = guard.save_operations.get(gid) {
            return Err(SaveOperationConflict::ActiveSaveOp(Box::new(
                existing.clone(),
            )));
        }
        guard.save_operations.insert(
            gid.to_owned(),
            SaveOperationReservation {
                token_id,
                game_id: gid.to_owned(),
                kind: kind.to_owned(),
                launch_id: launch_id.to_owned(),
                label: label.to_owned(),
                job_ids: Vec::new(),
                started_at: jiff::Timestamp::now().to_string(),
            },
        );
        drop(guard);
        Ok(SaveReservationGuard {
            registry: Arc::clone(self),
            game_id: gid.to_owned(),
            token_id,
        })
    }

    pub fn attach_save_op_job(&self, game_id: &str, token_id: u64, job_id: &str) {
        if job_id.is_empty() {
            return;
        }
        let mut guard = self.inner.lock();
        if let Some(op) = guard.save_operations.get_mut(game_id)
            && op.token_id == token_id
            && !op.job_ids.iter().any(|j| j == job_id)
        {
            op.job_ids.push(job_id.to_owned());
        }
    }

    pub fn release_save_op(&self, game_id: &str, token_id: u64) {
        let mut guard = self.inner.lock();
        if guard
            .save_operations
            .get(game_id)
            .is_some_and(|op| op.token_id == token_id)
        {
            guard.save_operations.remove(game_id);
        }
    }

    pub fn active_save_op(&self, game_id: &str) -> Option<SaveOperationReservation> {
        if game_id.trim().is_empty() {
            return None;
        }
        self.inner
            .lock()
            .save_operations
            .get(game_id.trim())
            .cloned()
    }

    pub fn all_active_save_ops(&self) -> Vec<SaveOperationReservation> {
        self.inner
            .lock()
            .save_operations
            .values()
            .cloned()
            .collect()
    }

    pub fn clear_save_ops(&self) {
        self.inner.lock().save_operations.clear();
    }

    pub fn record_event(&self, mut event: serde_json::Map<String, Value>) -> Value {
        let mut guard = self.inner.lock();
        guard.event_sequence += 1;
        event.insert("id".into(), Value::from(guard.event_sequence));
        let val = Value::Object(event);
        guard.session_events.push(val.clone());
        if guard.session_events.len() > SESSION_EVENTS_CAP {
            let drain = guard.session_events.len() - SESSION_EVENTS_CAP;
            guard.session_events.drain(..drain);
        }
        val
    }
}
