//! Authoritative durable operation service (`operations.json` + `operations_items/<job_id>.json`).
//! Mirrors `pkg/state/operations.py` (ADR 0011).

use std::collections::HashMap;
use std::fs;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use openbox_core::redact::is_redacted_key;
use openbox_core::{ApiError, MACHINES};
use openbox_io::{atomic_write_text, tokenize_home_paths};
use parking_lot::Mutex;
use serde_json::{Map, Value, json};
use uuid::Uuid;

pub const OPERATIONS_VERSION: u32 = 1;
pub const MAX_OPERATIONS: usize = 100;
pub const RETENTION_DAYS: i64 = 30;
pub const MAX_PROGRESS_PERSIST_INTERVAL: Duration = Duration::from_millis(500);
pub const DEFAULT_LIST_LIMIT: usize = 50;
pub const MAX_LIST_LIMIT: usize = 100;
pub const MAX_ITEMS_LIST_LIMIT: usize = 200;

pub const SSE_EVENT_QUEUED: &str = "job.queued";
pub const SSE_EVENT_PROGRESS: &str = "job.progress";
pub const SSE_EVENT_CANCELLING: &str = "job.cancelling";
pub const SSE_EVENT_FINISHED: &str = "job.finished";
pub const SSE_EVENT_INTERRUPTED: &str = "job.interrupted";

pub type OperationObserver = Arc<dyn Fn(&str, &Value) + Send + Sync>;

#[derive(Debug, Clone, Copy)]
struct OpPolicy {
    resume: &'static str, // "checkpoint" | "retry_only" | "failed_only"
    retry: bool,
    refuse_cancel_promote: bool,
}

fn policy_for(op_type: &str) -> OpPolicy {
    match op_type {
        "setup.scan"
        | "setup.revalidate"
        | "metadata.match_preview"
        | "media.cleanup"
        | "saves.scan" => OpPolicy {
            resume: "checkpoint",
            retry: true,
            refuse_cancel_promote: false,
        },
        "metadata.apply" => OpPolicy {
            resume: "checkpoint",
            retry: true,
            refuse_cancel_promote: true,
        },
        "media.bulk_download" => OpPolicy {
            resume: "checkpoint",
            retry: true,
            refuse_cancel_promote: false,
        },
        "media.memories_import" => OpPolicy {
            resume: "retry_only",
            retry: true,
            refuse_cancel_promote: false,
        },
        "setup.commit"
        | "metadata.db_sync"
        | "emulator.install"
        | "emulator.update"
        | "gameyfin.install"
        | "saves.backup"
        | "saves.restore"
        | "library.backup"
        | "library.restore"
        | "library.export"
        | "screenscraper.match"
        | "screenscraper.apply"
        | "steamgrid.match"
        | "steamgrid.apply"
        | "storefront.auto_import"
        | "clips.reel"
        | "cloud.sync"
        | "updater.install" => OpPolicy {
            resume: "retry_only",
            retry: true,
            refuse_cancel_promote: true,
        },
        _ => OpPolicy {
            resume: "retry_only",
            retry: true,
            refuse_cancel_promote: false,
        },
    }
}

fn now_iso() -> String {
    jiff::Timestamp::now().to_string()
}

pub fn sanitize_operation_input(input: &Value) -> Value {
    let Some(obj) = input.as_object() else {
        return json!({});
    };
    let mut cleaned = Map::new();
    for (k, v) in obj {
        if is_redacted_key(k) {
            continue;
        }
        cleaned.insert(k.clone(), tokenize_home_paths(v));
    }
    Value::Object(cleaned)
}

fn refresh_capabilities(doc: &mut Map<String, Value>, promoting: bool) {
    let op_type = doc.get("type").and_then(Value::as_str).unwrap_or("");
    let state = doc.get("state").and_then(Value::as_str).unwrap_or("queued");
    let policy = policy_for(op_type);
    let machine = &MACHINES["operation"];
    let is_active = machine.active.as_ref().is_some_and(|a| a.contains(state));
    let is_terminal = machine.terminal.contains(state);
    let has_checkpoint = doc
        .get("checkpoint")
        .and_then(Value::as_object)
        .is_some_and(|o| !o.is_empty());

    let can_retry = policy.retry && is_terminal;
    let can_resume = policy.resume == "checkpoint" && state == "interrupted" && has_checkpoint;
    let mut can_cancel = is_active;
    if promoting && policy.refuse_cancel_promote {
        can_cancel = false;
    }
    doc.insert("can_cancel".into(), Value::Bool(can_cancel));
    doc.insert("can_retry".into(), Value::Bool(can_retry));
    doc.insert("can_resume".into(), Value::Bool(can_resume));
}

struct Inner {
    operations: HashMap<String, Value>,
    order: Vec<String>,
    last_persist: HashMap<String, Instant>,
    observers: Vec<OperationObserver>,
}

/// Drop jobs past `RETENTION_DAYS` and trim the list to `MAX_OPERATIONS`.
///
/// Returns the ids that went away so their `operations_items/<id>.json` files
/// and per-job persist timers can be cleaned up too.
fn prune_locked(guard: &mut Inner) -> Vec<String> {
    let cutoff = jiff::Timestamp::now().as_second() - RETENTION_DAYS * 86_400;
    let terminal = &MACHINES["operation"].terminal;
    let mut kept: Vec<String> = Vec::with_capacity(guard.order.len());
    let mut dropped: Vec<String> = Vec::new();
    for id in std::mem::take(&mut guard.order) {
        let Some(doc) = guard.operations.get(&id) else {
            dropped.push(id);
            continue;
        };
        let expired = terminal.contains(doc["state"].as_str().unwrap_or(""))
            && doc["finished_at"]
                .as_str()
                .and_then(|s| s.parse::<jiff::Timestamp>().ok())
                .is_some_and(|finished| finished.as_second() < cutoff);
        if expired {
            guard.operations.remove(&id);
            dropped.push(id);
            continue;
        }
        kept.push(id);
    }
    // `order` is newest first, so the tail is the oldest.
    let overflow = if kept.len() > MAX_OPERATIONS {
        kept.split_off(MAX_OPERATIONS)
    } else {
        Vec::new()
    };
    for id in &overflow {
        guard.operations.remove(id);
    }
    dropped.extend(overflow);
    guard.order = kept;
    for id in &dropped {
        guard.last_persist.remove(id);
    }
    dropped
}

pub struct OperationService {
    data_dir: PathBuf,
    path: PathBuf,
    inner: Mutex<Inner>,
    /// Serializes the disk write. `persist` takes the snapshot and writes it
    /// while holding this lock, so two callers can never put an older snapshot
    /// on disk after a newer one (a finished job reappearing as "interrupted").
    persist_lock: Mutex<()>,
}

impl OperationService {
    pub fn new(data_dir: impl Into<PathBuf>) -> Self {
        let data_dir = data_dir.into();
        let path = data_dir.join("operations.json");
        let svc = Self {
            data_dir,
            path,
            inner: Mutex::new(Inner {
                operations: HashMap::new(),
                order: Vec::new(),
                last_persist: HashMap::new(),
                observers: Vec::new(),
            }),
            persist_lock: Mutex::new(()),
        };
        svc.load_from_disk();
        svc
    }

    pub fn set_observer(&self, observer: OperationObserver) {
        self.inner.lock().observers.push(observer);
    }

    fn emit(&self, event_name: &str, payload: &Value) {
        let observers = self.inner.lock().observers.clone();
        for obs in observers {
            obs(event_name, payload);
        }
    }

    fn load_from_disk(&self) {
        let Ok(raw) = fs::read_to_string(&self.path) else {
            return;
        };
        let Ok(val) = serde_json::from_str::<Value>(&raw) else {
            return;
        };
        let Some(entries) = val.get("operations").and_then(Value::as_array) else {
            return;
        };
        let active = MACHINES["operation"].active.as_ref();
        let mut interrupted_any = false;
        let mut guard = self.inner.lock();
        guard.operations.clear();
        guard.order.clear();
        for entry in entries {
            let Some(mut obj) = entry.as_object().cloned() else {
                continue;
            };
            let Some(job_id) = obj
                .get("job_id")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .map(ToOwned::to_owned)
            else {
                continue;
            };
            let st = obj
                .get("state")
                .and_then(Value::as_str)
                .unwrap_or("queued")
                .to_owned();
            if active.is_some_and(|a| a.contains(st.as_str())) {
                interrupted_any = true;
                let now = now_iso();
                obj.insert("state".into(), Value::String("interrupted".to_owned()));
                if obj
                    .get("message")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .is_empty()
                {
                    obj.insert(
                        "message".into(),
                        Value::String("Interrupted by shutdown.".to_owned()),
                    );
                }
                obj.insert("updated_at".into(), Value::String(now.clone()));
                if obj.get("finished_at").is_none_or(Value::is_null) {
                    obj.insert("finished_at".into(), Value::String(now));
                }
            }
            refresh_capabilities(&mut obj, false);
            guard.operations.insert(job_id.clone(), Value::Object(obj));
            guard.order.push(job_id);
        }
        let Inner {
            operations, order, ..
        } = &mut *guard;
        order.sort_by(|a, b| {
            let ua = operations
                .get(a)
                .and_then(|v| v.get("updated_at"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let ub = operations
                .get(b)
                .and_then(|v| v.get("updated_at"))
                .and_then(Value::as_str)
                .unwrap_or("");
            ub.cmp(ua)
        });
        drop(guard);
        if interrupted_any {
            // Write the transition back once. Leaving it only in memory makes
            // every restart re-derive "interrupted" from the same "running"
            // record and overwrite `finished_at` again.
            self.persist();
        }
    }

    pub fn persist(&self) {
        // Hold the write lock across "snapshot + write": without it two callers
        // can reorder disk writes so that an older "running" snapshot lands
        // after the "done" one, and a finished job comes back as interrupted.
        let _write = self.persist_lock.lock();
        let dropped = {
            let mut guard = self.inner.lock();
            let dropped = prune_locked(&mut guard);
            let ops: Vec<Value> = guard
                .order
                .iter()
                .filter_map(|id| guard.operations.get(id).cloned())
                .collect();
            let payload = json!({
                "version": OPERATIONS_VERSION,
                "operations": ops,
            });
            let text = format!(
                "{}\n",
                serde_json::to_string_pretty(&payload).unwrap_or_else(|_| "{}".to_owned())
            );
            let _ = atomic_write_text(&self.path, &text, 0o600);
            dropped
        };
        for id in dropped {
            if let Some(path) = self.item_path(&id) {
                let _ = fs::remove_file(path);
            }
        }
    }

    /// Path of the bounded item list belonging to `job_id`.
    fn item_path(&self, job_id: &str) -> Option<PathBuf> {
        openbox_platform::safe_identifier(job_id, "job_id")
            .ok()
            .map(|clean| {
                self.data_dir
                    .join("operations_items")
                    .join(format!("{clean}.json"))
            })
    }

    pub fn create(&self, operation_type: &str, title: &str, input: Option<&Value>) -> Value {
        self.insert_new(operation_type, title, input, None, None, None)
    }

    /// Insert a brand-new job, with every linked field already set, then
    /// persist and announce it.
    ///
    /// The linked fields are built before `job.queued` is emitted: a client
    /// that reacts to the event and immediately reads the job must never see
    /// `root_job_id` pointing at the job itself.
    fn insert_new(
        &self,
        operation_type: &str,
        title: &str,
        input: Option<&Value>,
        root_job_id: Option<&str>,
        retry_of: Option<&str>,
        resume_of: Option<&str>,
    ) -> Value {
        let job_id = Uuid::new_v4().simple().to_string();
        let now = now_iso();
        let mut doc = Map::new();
        doc.insert("job_id".into(), Value::String(job_id.clone()));
        doc.insert(
            "root_job_id".into(),
            Value::String(root_job_id.unwrap_or(job_id.as_str()).to_owned()),
        );
        doc.insert(
            "retry_of".into(),
            retry_of.map_or(Value::Null, |v| Value::String(v.to_owned())),
        );
        doc.insert(
            "resume_of".into(),
            resume_of.map_or(Value::Null, |v| Value::String(v.to_owned())),
        );
        doc.insert("type".into(), Value::String(operation_type.to_owned()));
        doc.insert("title".into(), Value::String(title.to_owned()));
        doc.insert("state".into(), Value::String("queued".to_owned()));
        doc.insert("phase".into(), Value::Null);
        doc.insert("current".into(), json!(0));
        doc.insert("total".into(), Value::Null);
        doc.insert("message".into(), Value::String(String::new()));
        doc.insert("created_at".into(), Value::String(now.clone()));
        doc.insert("updated_at".into(), Value::String(now));
        doc.insert("started_at".into(), Value::Null);
        doc.insert("finished_at".into(), Value::Null);
        doc.insert(
            "input".into(),
            sanitize_operation_input(input.unwrap_or(&json!({}))),
        );
        doc.insert("checkpoint".into(), Value::Null);
        doc.insert("result".into(), Value::Null);
        doc.insert("error".into(), Value::Null);
        refresh_capabilities(&mut doc, false);
        let val = Value::Object(doc);
        {
            let mut guard = self.inner.lock();
            guard.operations.insert(job_id.clone(), val.clone());
            guard.order.insert(0, job_id);
        }
        self.persist();
        self.emit(
            SSE_EVENT_QUEUED,
            &json!({
                "job_id": val["job_id"],
                "type": val["type"],
                "title": val["title"],
                "state": val["state"],
            }),
        );
        val
    }

    pub fn get(&self, job_id: &str) -> Option<Value> {
        self.inner.lock().operations.get(job_id).cloned()
    }

    pub fn list_jobs(
        &self,
        cursor: Option<&str>,
        limit: usize,
        type_filter: Option<&str>,
        state_filter: Option<&str>,
        root_job_id: Option<&str>,
    ) -> Value {
        let lim = limit.clamp(1, MAX_LIST_LIMIT);
        let ordered: Vec<Value> = {
            let guard = self.inner.lock();
            guard
                .order
                .iter()
                .filter_map(|id| guard.operations.get(id).cloned())
                .filter(|doc| {
                    type_filter.is_none_or(|t| doc.get("type").and_then(Value::as_str) == Some(t))
                        && state_filter
                            .is_none_or(|s| doc.get("state").and_then(Value::as_str) == Some(s))
                        && root_job_id.is_none_or(|r| {
                            doc.get("root_job_id").and_then(Value::as_str) == Some(r)
                        })
                })
                .collect()
        };
        let start = cursor
            .and_then(|c| {
                ordered
                    .iter()
                    .position(|d| d.get("job_id").and_then(Value::as_str) == Some(c))
                    .map(|i| i + 1)
            })
            .unwrap_or(0);
        let end = (start + lim).min(ordered.len());
        let page = ordered[start..end].to_vec();
        let next_cursor = if page.len() == lim && end < ordered.len() {
            page.last()
                .and_then(|d| d.get("job_id"))
                .and_then(Value::as_str)
                .map(|s| Value::String(s.to_owned()))
                .unwrap_or(Value::Null)
        } else {
            Value::Null
        };
        json!({
            "cursor": cursor,
            "next_cursor": next_cursor,
            "jobs": page,
        })
    }

    pub fn mark_running(&self, job_id: &str, message: &str) -> Result<Value, ApiError> {
        let updated = {
            let mut guard = self.inner.lock();
            let Some(Value::Object(obj)) = guard.operations.get_mut(job_id) else {
                return Err(ApiError::job_state_conflict(format!(
                    "Operation {job_id} is not runnable."
                )));
            };
            let current = obj.get("state").and_then(Value::as_str).unwrap_or("");
            if !MACHINES["operation"].allows("start", Some(current), Some("running")) {
                return Err(ApiError::job_state_conflict(format!(
                    "Operation {job_id} is not runnable."
                )));
            }
            let now = now_iso();
            obj.insert("state".into(), Value::String("running".to_owned()));
            if obj.get("started_at").is_none_or(Value::is_null) {
                obj.insert("started_at".into(), Value::String(now.clone()));
            }
            obj.insert("updated_at".into(), Value::String(now));
            if !message.is_empty() {
                obj.insert("message".into(), Value::String(message.to_owned()));
            }
            refresh_capabilities(obj, false);
            Value::Object(obj.clone())
        };
        self.persist();
        Ok(updated)
    }

    pub fn update_progress(
        &self,
        job_id: &str,
        phase: Option<&str>,
        current: Option<i64>,
        total: Option<i64>,
        message: Option<&str>,
    ) -> Result<Value, ApiError> {
        let (updated, should_persist) = {
            let mut guard = self.inner.lock();
            let Some(Value::Object(obj)) = guard.operations.get_mut(job_id) else {
                return Err(ApiError::job_state_conflict(format!(
                    "Operation {job_id} is not active."
                )));
            };
            // `progress` only has self-edges for the active states, so a late
            // progress event can never rewrite a finished job.
            let state_now = obj.get("state").and_then(Value::as_str).unwrap_or("");
            if !MACHINES["operation"].allows("progress", Some(state_now), Some(state_now)) {
                return Err(ApiError::job_state_conflict(format!(
                    "Operation {job_id} is not active."
                )));
            }
            if let Some(p) = phase {
                obj.insert("phase".into(), Value::String(p.to_owned()));
            }
            if let Some(c) = current {
                obj.insert("current".into(), json!(c));
            }
            if let Some(t) = total {
                obj.insert("total".into(), json!(t));
            }
            if let Some(m) = message {
                obj.insert("message".into(), Value::String(m.to_owned()));
            }
            obj.insert("updated_at".into(), Value::String(now_iso()));
            refresh_capabilities(obj, false);
            let snap = Value::Object(obj.clone());
            let now = Instant::now();
            let persist_now = phase.is_some()
                || guard
                    .last_persist
                    .get(job_id)
                    .is_none_or(|t| now.duration_since(*t) >= MAX_PROGRESS_PERSIST_INTERVAL);
            if persist_now {
                guard.last_persist.insert(job_id.to_owned(), now);
            }
            (snap, persist_now)
        };
        if should_persist {
            self.persist();
            self.emit(
                SSE_EVENT_PROGRESS,
                &json!({
                    "job_id": updated["job_id"],
                    "type": updated["type"],
                    "state": updated["state"],
                    "phase": updated["phase"],
                    "current": updated["current"],
                    "total": updated["total"],
                    "message": updated["message"],
                    "can_cancel": updated["can_cancel"],
                    "can_retry": updated["can_retry"],
                    "can_resume": updated["can_resume"],
                    "started_at": updated["started_at"],
                    "finished_at": updated["finished_at"],
                }),
            );
        }
        Ok(updated)
    }

    pub fn request_cancel(&self, job_id: &str) -> Result<Value, ApiError> {
        let updated = {
            let mut guard = self.inner.lock();
            let Some(Value::Object(obj)) = guard.operations.get_mut(job_id) else {
                return Err(ApiError::job_not_cancellable(format!(
                    "Operation {job_id} cannot be cancelled."
                )));
            };
            let cur = obj.get("state").and_then(Value::as_str).unwrap_or("");
            if !MACHINES["operation"].allows("cancel", Some(cur), Some("cancelling")) {
                return Err(ApiError::job_not_cancellable(format!(
                    "Operation {job_id} cannot be cancelled."
                )));
            }
            obj.insert("state".into(), Value::String("cancelling".to_owned()));
            obj.insert("updated_at".into(), Value::String(now_iso()));
            refresh_capabilities(obj, false);
            Value::Object(obj.clone())
        };
        self.persist();
        self.emit(
            SSE_EVENT_CANCELLING,
            &json!({
                "job_id": updated["job_id"],
                "type": updated["type"],
                "state": updated["state"],
                "message": updated["message"],
                "can_cancel": updated["can_cancel"],
                "can_retry": updated["can_retry"],
                "can_resume": updated["can_resume"],
                "started_at": updated["started_at"],
                "finished_at": updated["finished_at"],
            }),
        );
        Ok(updated)
    }

    pub fn finish(
        &self,
        job_id: &str,
        terminal_state: &str,
        result: Option<Value>,
        error: Option<Value>,
        message: Option<&str>,
    ) -> Result<Value, ApiError> {
        let updated = {
            let mut guard = self.inner.lock();
            let Some(Value::Object(obj)) = guard.operations.get_mut(job_id) else {
                return Err(ApiError::job_state_conflict(format!(
                    "Unknown operation {job_id}"
                )));
            };
            let current = obj.get("state").and_then(Value::as_str).unwrap_or("");
            if MACHINES["operation"].terminal.contains(current)
                || !MACHINES["operation"].allows("finish", Some(current), Some(terminal_state))
            {
                return Err(ApiError::job_state_conflict(format!(
                    "Operation {job_id} cannot finish with state {terminal_state}."
                )));
            }
            let now = now_iso();
            obj.insert("state".into(), Value::String(terminal_state.to_owned()));
            obj.insert("updated_at".into(), Value::String(now.clone()));
            obj.insert("finished_at".into(), Value::String(now));
            if let Some(r) = result {
                obj.insert("result".into(), r);
            }
            if let Some(e) = error {
                obj.insert("error".into(), e);
            }
            if let Some(m) = message {
                obj.insert("message".into(), Value::String(m.to_owned()));
            }
            refresh_capabilities(obj, false);
            let snapshot = Value::Object(obj.clone());
            // The job never reports progress again, so stop tracking its timer.
            guard.last_persist.remove(job_id);
            snapshot
        };
        self.persist();
        let ev = if terminal_state == "interrupted" {
            SSE_EVENT_INTERRUPTED
        } else {
            SSE_EVENT_FINISHED
        };
        self.emit(
            ev,
            &json!({
                "job_id": updated["job_id"],
                "type": updated["type"],
                "state": updated["state"],
                "result": updated["result"],
                "error": updated["error"],
                "message": updated["message"],
                "can_cancel": updated["can_cancel"],
                "can_retry": updated["can_retry"],
                "can_resume": updated["can_resume"],
                "started_at": updated["started_at"],
                "finished_at": updated["finished_at"],
            }),
        );
        Ok(updated)
    }

    pub fn get_items(&self, job_id: &str, offset: usize, limit: usize) -> Value {
        let lim = limit.clamp(1, MAX_ITEMS_LIST_LIMIT);
        let Some(path) = self.item_path(job_id) else {
            return json!({ "job_id": job_id, "items": [], "total": 0, "offset": offset, "limit": lim });
        };
        let items: Vec<Value> = fs::read_to_string(&path)
            .ok()
            .and_then(|s| serde_json::from_str::<Value>(&s).ok())
            .and_then(|v| v.as_array().cloned())
            .unwrap_or_default();
        let total = items.len();
        let start = offset.min(total);
        let end = (start + lim).min(total);
        json!({
            "job_id": job_id,
            "items": items[start..end],
            "total": total,
            "offset": offset,
            "limit": lim,
        })
    }

    pub fn list_items(&self, job_id: &str, cursor: Option<&str>, limit: usize) -> Value {
        let offset = cursor.and_then(|c| c.parse::<usize>().ok()).unwrap_or(0);
        let lim = limit.clamp(1, MAX_ITEMS_LIST_LIMIT);
        let res = self.get_items(job_id, offset, lim);
        let total = res["total"].as_u64().unwrap_or(0) as usize;
        let count = res["items"].as_array().map(|a| a.len()).unwrap_or(0);
        let next_cursor = if offset + count < total {
            Value::String((offset + count).to_string())
        } else {
            Value::Null
        };
        json!({
            "job_id": job_id,
            "cursor": cursor,
            "next_cursor": next_cursor,
            "items": res["items"],
            "total": total,
        })
    }

    pub fn create_linked(
        &self,
        op_type: &str,
        title: &str,
        input_data: Option<&Value>,
        root_job_id: Option<&str>,
        retry_of: Option<&str>,
        resume_of: Option<&str>,
    ) -> Value {
        self.insert_new(op_type, title, input_data, root_job_id, retry_of, resume_of)
    }

    pub fn retry(&self, job_id: &str) -> Result<Value, ApiError> {
        let orig = self.get(job_id).ok_or_else(|| {
            ApiError::job_state_conflict(format!("Operation {job_id} does not exist."))
        })?;
        if !orig
            .get("can_retry")
            .and_then(Value::as_bool)
            .unwrap_or(false)
        {
            return Err(ApiError::job_state_conflict(format!(
                "Operation {job_id} cannot be retried."
            )));
        }
        Ok(self.create_linked(
            orig["type"].as_str().unwrap_or("setup.scan"),
            orig["title"].as_str().unwrap_or("Retry"),
            orig.get("input"),
            orig["root_job_id"].as_str(),
            Some(job_id),
            None,
        ))
    }

    pub fn resume(&self, job_id: &str) -> Result<Value, ApiError> {
        let orig = self.get(job_id).ok_or_else(|| {
            ApiError::job_state_conflict(format!("Operation {job_id} does not exist."))
        })?;
        if !orig
            .get("can_resume")
            .and_then(Value::as_bool)
            .unwrap_or(false)
        {
            return Err(ApiError::job_not_resumable(format!(
                "Operation {job_id} cannot be resumed."
            )));
        }
        Ok(self.create_linked(
            orig["type"].as_str().unwrap_or("setup.scan"),
            orig["title"].as_str().unwrap_or("Resume"),
            orig.get("input"),
            orig["root_job_id"].as_str(),
            None,
            Some(job_id),
        ))
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;
    use std::sync::atomic::{AtomicBool, Ordering};

    use super::*;

    fn job_id_of(doc: &Value) -> String {
        doc["job_id"].as_str().unwrap_or("").to_owned()
    }

    // RC-23.3: `update_progress`/`finish` accepted any state, so progress on a
    // finished job rewrote it and an unknown terminal state was stored verbatim.
    #[test]
    fn late_progress_cannot_overwrite_a_finished_job() {
        let dir = tempfile::tempdir().unwrap();
        let svc = OperationService::new(dir.path());
        let job = svc.create("setup.scan", "Scan", None);
        let jid = job_id_of(&job);
        svc.mark_running(&jid, "Working").unwrap();
        svc.finish(&jid, "done", Some(json!({"games": 3})), None, None)
            .unwrap();

        let err = svc
            .update_progress(&jid, None, Some(1), None, None)
            .expect_err("progress on a finished job must be refused");
        assert!(err.to_string().contains("not active"), "unexpected: {err}");
        assert_eq!(svc.get(&jid).unwrap()["state"], json!("done"));
        assert!(
            svc.finish(&jid, "exploded", None, None, None).is_err(),
            "an unknown terminal state must be refused"
        );
    }

    // RC-23.1: `persist` snapshotted under the lock and wrote outside it, so an
    // older "running" snapshot could land after the "done" one.
    #[test]
    fn a_finished_job_stays_finished_while_progress_is_in_flight() {
        let dir = tempfile::tempdir().unwrap();
        let svc = Arc::new(OperationService::new(dir.path()));
        let job = svc.create("setup.scan", "Scan", None);
        let jid = job_id_of(&job);
        svc.mark_running(&jid, "Working").unwrap();

        let stop = Arc::new(AtomicBool::new(false));
        let mut workers = Vec::new();
        for worker in 0..6i64 {
            let svc = Arc::clone(&svc);
            let jid = jid.clone();
            let stop = Arc::clone(&stop);
            workers.push(std::thread::spawn(move || {
                let mut n = 0i64;
                while !stop.load(Ordering::Relaxed) {
                    // Refused once the job is terminal; that is the point.
                    let _ = svc.update_progress(&jid, None, Some(worker * 1_000 + n), None, None);
                    n += 1;
                }
            }));
        }
        std::thread::sleep(Duration::from_millis(30));
        svc.finish(&jid, "done", None, None, None).unwrap();
        stop.store(true, Ordering::Relaxed);
        for worker in workers {
            worker.join().unwrap();
        }
        assert_eq!(svc.get(&jid).unwrap()["state"], json!("done"));

        let reloaded = OperationService::new(dir.path());
        let doc = reloaded.get(&jid).unwrap();
        assert_eq!(
            doc["state"],
            json!("done"),
            "a stale progress snapshot overwrote the finished job on disk"
        );
        assert!(doc["finished_at"].is_string());
    }

    // RC-23.2: the interrupted transition lived only in memory, so every restart
    // re-derived it from the same on-disk "running" record.
    #[test]
    fn restart_persists_the_interrupted_transition_once() {
        let dir = tempfile::tempdir().unwrap();
        let svc = OperationService::new(dir.path());
        let job = svc.create("saves.backup", "Backup", None);
        let jid = job_id_of(&job);
        svc.mark_running(&jid, "Backing up").unwrap();
        drop(svc);

        let first = OperationService::new(dir.path());
        let after = first.get(&jid).unwrap();
        assert_eq!(after["state"], json!("interrupted"));
        let finished_at = after["finished_at"].clone();
        assert!(finished_at.is_string());
        drop(first);

        let second = OperationService::new(dir.path());
        assert_eq!(
            second.get(&jid).unwrap()["finished_at"],
            finished_at,
            "a restart rewrote finished_at for an already-interrupted job"
        );
    }

    // RC-23.4: expired jobs and their item files were never cleaned up.
    #[test]
    fn persist_drops_expired_jobs_and_their_item_files() {
        let dir = tempfile::tempdir().unwrap();
        let svc = OperationService::new(dir.path());
        let job = svc.create("setup.scan", "Old scan", None);
        let jid = job_id_of(&job);
        svc.mark_running(&jid, "Working").unwrap();
        svc.finish(&jid, "done", None, None, None).unwrap();
        drop(svc);

        // Age the record past RETENTION_DAYS, as a long-lived install would be.
        let path = dir.path().join("operations.json");
        let mut doc: Value = serde_json::from_str(&fs::read_to_string(&path).unwrap()).unwrap();
        doc["operations"][0]["finished_at"] = json!("2020-01-01T00:00:00Z");
        fs::write(&path, doc.to_string()).unwrap();
        let items_dir = dir.path().join("operations_items");
        fs::create_dir_all(&items_dir).unwrap();
        let item_file = items_dir.join(format!("{jid}.json"));
        fs::write(&item_file, "[]").unwrap();

        let svc = OperationService::new(dir.path());
        assert!(svc.get(&jid).is_some());
        svc.persist();
        assert!(svc.get(&jid).is_none(), "an expired job must not be kept");
        assert!(
            !item_file.exists(),
            "the item file must be deleted with its job"
        );
    }

    // RC-23.5: `create_linked` announced a self-rooted job and patched the
    // links afterwards.
    #[test]
    fn linked_creation_sets_the_root_before_announcing_the_job() {
        let dir = tempfile::tempdir().unwrap();
        let svc = Arc::new(OperationService::new(dir.path()));
        let seen: Arc<Mutex<Vec<Value>>> = Arc::new(Mutex::new(Vec::new()));
        let weak = Arc::downgrade(&svc);
        let seen_obs = Arc::clone(&seen);
        svc.set_observer(Arc::new(move |event: &str, payload: &Value| {
            if event != SSE_EVENT_QUEUED {
                return;
            }
            let Some(svc) = weak.upgrade() else {
                return;
            };
            let jid = payload["job_id"].as_str().unwrap_or("");
            if let Some(doc) = svc.get(jid) {
                seen_obs.lock().push(doc["root_job_id"].clone());
            }
        }));

        let root = svc.create("setup.scan", "Scan", None);
        let root_id = job_id_of(&root);
        let retry = svc.create_linked(
            "setup.scan",
            "Scan again",
            None,
            Some(&root_id),
            Some(&root_id),
            None,
        );
        assert_eq!(retry["root_job_id"], json!(root_id));
        assert_eq!(retry["retry_of"], json!(root_id));

        let observed = seen.lock();
        assert_eq!(observed.len(), 2);
        assert_eq!(
            observed[1],
            json!(root_id),
            "job.queued must not announce a retry that is still rooted at itself"
        );
    }
}
