//! Bounded, observable background work manager backed by `OperationService`.
//! Mirrors `job_manager.py`.

use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use openbox_core::MACHINES;
use openbox_store::OperationService;
use parking_lot::Mutex;
use serde_json::{Map, Value, json};
use tokio::sync::Semaphore;

pub const MAX_ERROR_LENGTH: usize = 800;
pub const DEFAULT_MAX_WORKERS: usize = 4;
pub const DEFAULT_MAX_JOBS: usize = 128;
pub const MAX_JOB_NAME_LENGTH: usize = 128;
pub const MAX_JOB_RESULT_BYTES: usize = 64 * 1024;
pub const HISTORY_LIMIT: usize = 50;

pub fn operation_type_for_name(name: &str) -> &'static str {
    match name {
        "emulator-install-all" => "emulator.install",
        "emulator-update-all" => "emulator.update",
        "media-bulk" => "media.bulk_download",
        "memories-import" => "media.memories_import",
        "metadata" => "metadata.db_sync",
        "metadata-match" => "metadata.apply",
        "library-backup" => "library.backup",
        "library-restore" => "library.restore",
        "library-export" => "library.export",
        "screenscraper-match" => "screenscraper.match",
        "screenscraper-apply" => "screenscraper.apply",
        "steamgrid-match" => "steamgrid.match",
        "steamgrid-apply" => "steamgrid.apply",
        "auto-import" => "storefront.auto_import",
        "import-folder" | "import-watch" | "import-redo" => "import.scan",
        "storefront-scan" => "storefront.scan",
        "cloud-sync" => "cloud.sync",
        "updater-install" => "updater.install",
        "saves-scan" => "saves.scan",
        "saves-backup" | "save-vault-auto" => "saves.backup",
        "saves-restore" => "saves.restore",
        "trail-refresh" | "trail-rebuild" => "metadata.apply",
        "dna-index-rebuild" => "library.dna_rebuild",
        "library-health-scan" => "library.health_scan",
        "deals-refresh" => "storefront.scan",
        "itinerary-plan" => "setup.scan",
        other => {
            if other.starts_with("emulator-install:") {
                "emulator.install"
            } else if other.starts_with("update:") {
                "emulator.update"
            } else if other.starts_with("gameyfin:") {
                "gameyfin.install"
            } else if other.starts_with("saves-backup:")
                || other.starts_with("save-vault-snapshot:")
            {
                "saves.backup"
            } else if other.starts_with("saves-restore:")
                || other.starts_with("save-vault-restore:")
            {
                "saves.restore"
            } else if other.starts_with("setup-scan:") {
                "setup.scan"
            } else if other.starts_with("setup-revalidate:") {
                "setup.revalidate"
            } else if other.starts_with("setup-commit:") {
                "setup.commit"
            } else if other.starts_with("reel:") {
                "clips.reel"
            } else if other.starts_with("metadata-match-preview:") {
                "metadata.match_preview"
            } else if other.starts_with("metadata-match-apply:") {
                "metadata.apply"
            } else {
                "setup.scan"
            }
        }
    }
}

pub fn operation_title_for_name(name: &str) -> String {
    match name {
        "emulator-install-all" => "Install all emulators".to_owned(),
        "emulator-update-all" => "Update all emulators".to_owned(),
        "media-bulk" => "Bulk media download".to_owned(),
        "memories-import" => "Memory roots import".to_owned(),
        "dna-index-rebuild" => "Rebuild Game DNA index".to_owned(),
        "metadata" => "Metadata database sync".to_owned(),
        "metadata-match" => "Metadata auto-match".to_owned(),
        "library-backup" => "Library backup".to_owned(),
        "library-restore" => "Library restore".to_owned(),
        "cloud-sync" => "Cloud sync".to_owned(),
        "updater-install" => "Install update".to_owned(),
        "saves-scan" => "Save path scan".to_owned(),
        "saves-backup" => "Save backup".to_owned(),
        "saves-restore" => "Save restore".to_owned(),
        "storefront-scan" => "Storefront scan".to_owned(),
        "import-folder" => "Import folder".to_owned(),
        "import-watch" => "Scan watch folders".to_owned(),
        "import-redo" => "Redo library imports".to_owned(),
        "save-vault-auto" => "Scheduled Save Vault snapshot".to_owned(),
        "trail-refresh" => "Refresh RetroAchievements Trail".to_owned(),
        "trail-rebuild" => "Rebuild Achievement Trail cache".to_owned(),
        "deals-refresh" => "Refresh Deal Radar prices".to_owned(),
        "itinerary-plan" => "Build Backlog Itinerary".to_owned(),
        other => {
            if let Some(rest) = other.strip_prefix("emulator-install:") {
                format!("Install emulator {rest}")
            } else if let Some(rest) = other.strip_prefix("update:") {
                format!("Update emulator {rest}")
            } else if let Some(rest) = other.strip_prefix("gameyfin:") {
                format!("Install Gameyfin game {rest}")
            } else if other.starts_with("saves-backup:") {
                "Save backup".to_owned()
            } else if other.starts_with("saves-restore:") {
                "Save restore".to_owned()
            } else if other.starts_with("save-vault-snapshot:") {
                "Save Vault snapshot".to_owned()
            } else if other.starts_with("save-vault-restore:") {
                "Save Vault restore".to_owned()
            } else {
                let base = other.split(':').next().unwrap_or("").replace('-', " ");
                let trimmed = base.trim();
                if trimmed.is_empty() {
                    "Background job".to_owned()
                } else {
                    trimmed
                        .split_whitespace()
                        .map(|w| {
                            let mut c = w.chars();
                            match c.next() {
                                Some(first) => {
                                    format!("{}{}", first.to_uppercase(), c.as_str())
                                }
                                None => String::new(),
                            }
                        })
                        .collect::<Vec<_>>()
                        .join(" ")
                }
            }
        }
    }
}

/// Best-effort text for a caught panic payload (`&str` or `String`).
fn panic_payload_message(payload: &Box<dyn std::any::Any + Send>) -> String {
    if let Some(text) = payload.downcast_ref::<&str>() {
        return (*text).to_owned();
    }
    if let Some(text) = payload.downcast_ref::<String>() {
        return text.clone();
    }
    "unknown panic".to_owned()
}

fn now_iso() -> String {
    jiff::Timestamp::now().to_string()
}

pub const MAX_FAILURE_SAMPLE_ITEMS: usize = 25;
pub const MAX_FAILURE_SAMPLE_STR_LEN: usize = 240;

fn truncate_str(s: &str, max_chars: usize) -> String {
    if s.chars().count() <= max_chars {
        s.to_owned()
    } else {
        let mut out: String = s.chars().take(max_chars.saturating_sub(1)).collect();
        out.push('…');
        out
    }
}

fn compact_counts(val: &Value) -> Option<Value> {
    let obj = val.as_object()?;
    let mut cleaned = Map::new();
    for (k, v) in obj {
        if let Some(n) = v.as_i64() {
            cleaned.insert(k.clone(), Value::from(n));
        } else if let Some(u) = v.as_u64() {
            cleaned.insert(k.clone(), Value::from(u));
        }
    }
    if cleaned.is_empty() {
        None
    } else {
        Some(Value::Object(cleaned))
    }
}

fn extract_failure_sample(obj: &Map<String, Value>) -> Vec<Value> {
    let mut sample = Vec::new();
    if let Some(existing) = obj.get("failure_sample").and_then(Value::as_array) {
        for item in existing.iter().take(MAX_FAILURE_SAMPLE_ITEMS) {
            match item {
                Value::Object(m) => {
                    let mut clean = Map::new();
                    for k in ["path", "relpath", "error", "status"] {
                        if let Some(s) = m.get(k).and_then(Value::as_str) {
                            clean.insert(
                                k.into(),
                                Value::String(truncate_str(s, MAX_FAILURE_SAMPLE_STR_LEN)),
                            );
                        }
                    }
                    if !clean.is_empty() {
                        sample.push(Value::Object(clean));
                    }
                }
                Value::String(s) => {
                    sample.push(Value::String(truncate_str(s, MAX_FAILURE_SAMPLE_STR_LEN)));
                }
                _ => {}
            }
        }
        if !sample.is_empty() {
            return sample;
        }
    }
    if let Some(files) = obj.get("files").and_then(Value::as_array) {
        for item in files {
            if sample.len() >= MAX_FAILURE_SAMPLE_ITEMS {
                break;
            }
            if item.get("status").and_then(Value::as_str) == Some("error") {
                let mut clean = Map::new();
                for k in ["path", "relpath", "error"] {
                    if let Some(s) = item.get(k).and_then(Value::as_str) {
                        clean.insert(
                            k.into(),
                            Value::String(truncate_str(s, MAX_FAILURE_SAMPLE_STR_LEN)),
                        );
                    }
                }
                if !clean.is_empty() {
                    sample.push(Value::Object(clean));
                }
            }
        }
        if !sample.is_empty() {
            return sample;
        }
    }
    if let Some(errors) = obj.get("errors").and_then(Value::as_array) {
        for err in errors.iter().take(MAX_FAILURE_SAMPLE_ITEMS) {
            if let Some(s) = err.as_str() {
                sample.push(Value::String(truncate_str(s, MAX_FAILURE_SAMPLE_STR_LEN)));
            } else if let Some(m) = err.as_object() {
                let mut clean = Map::new();
                for k in ["path", "relpath", "code", "message", "error"] {
                    if let Some(s) = m.get(k).and_then(Value::as_str) {
                        clean.insert(
                            k.into(),
                            Value::String(truncate_str(s, MAX_FAILURE_SAMPLE_STR_LEN)),
                        );
                    }
                }
                if !clean.is_empty() {
                    sample.push(Value::Object(clean));
                }
            }
        }
    }
    sample
}

pub fn bounded_result(result: Value) -> Map<String, Value> {
    let Some(obj) = result.as_object() else {
        return Map::new();
    };
    let size = serde_json::to_vec(obj).map(|b| b.len()).unwrap_or(0);
    if size <= MAX_JOB_RESULT_BYTES {
        return obj.clone();
    }

    let mut out = Map::new();
    out.insert("truncated".into(), Value::Bool(true));
    out.insert("result_truncated".into(), Value::Bool(true));

    let has_counts = if let Some(c) = obj.get("counts").and_then(compact_counts) {
        out.insert("counts".into(), c);
        true
    } else {
        false
    };

    if let Some(safety) = obj.get("safety_snapshot_id") {
        match safety {
            Value::Null => {
                out.insert("safety_snapshot_id".into(), Value::Null);
            }
            Value::String(s) => {
                out.insert(
                    "safety_snapshot_id".into(),
                    Value::String(truncate_str(s, MAX_FAILURE_SAMPLE_STR_LEN)),
                );
            }
            _ => {}
        }
    }

    for key in [
        "snapshot_id",
        // The Artwork Doctor undo handle: truncating it away made a large
        // hygiene fix permanently un-undoable.
        "batch_id",
        "game_id",
        "launch_id",
        "created_at",
        "trigger",
        "backup",
        "reason",
    ] {
        if let Some(s) = obj.get(key).and_then(Value::as_str) {
            out.insert(
                key.into(),
                Value::String(truncate_str(s, MAX_FAILURE_SAMPLE_STR_LEN)),
            );
        }
    }
    for key in [
        "dry_run",
        "no_saves",
        "precheck_failed",
        "partial_failure",
        "cancelled",
    ] {
        if let Some(b) = obj.get(key).and_then(Value::as_bool) {
            out.insert(key.into(), Value::Bool(b));
        }
    }
    for key in [
        "added",
        "merged",
        "skipped",
        "excluded",
        "failed",
        "completed",
        "downloaded",
        "updated",
        "bytes",
        "pruned",
        "trimmed",
    ] {
        if let Some(n) = obj.get(key).and_then(Value::as_i64) {
            out.insert(key.into(), Value::from(n));
        } else if let Some(u) = obj.get(key).and_then(Value::as_u64) {
            out.insert(key.into(), Value::from(u));
        }
    }
    if let Some(n) = obj.get("files").and_then(Value::as_u64) {
        out.insert("files".into(), Value::from(n));
    }

    if let Some(err) = obj.get("error") {
        if let Some(s) = err.as_str().filter(|s| !s.is_empty()) {
            out.insert(
                "error".into(),
                Value::String(truncate_str(s, MAX_ERROR_LENGTH)),
            );
        } else if err.is_object() {
            out.insert("error".into(), err.clone());
        }
    } else if !has_counts {
        out.insert(
            "error".into(),
            Value::String("Job result exceeded the size limit.".to_owned()),
        );
    }

    let mut sample = extract_failure_sample(obj);
    if !sample.is_empty() {
        out.insert("failure_sample".into(), Value::Array(sample.clone()));
    }

    // Guarantee final serialized payload strictly fits inside MAX_JOB_RESULT_BYTES
    while serde_json::to_vec(&out).map(|b| b.len()).unwrap_or(0) > MAX_JOB_RESULT_BYTES {
        if !sample.is_empty() {
            sample.pop();
            if sample.is_empty() {
                out.remove("failure_sample");
            } else {
                out.insert("failure_sample".into(), Value::Array(sample.clone()));
            }
        } else {
            out.remove("error");
            out.remove("reason");
            break;
        }
    }
    out
}

pub fn legacy_snapshot_fields(job: &Value, operation: Option<&Value>) -> Value {
    let mut snap = job.as_object().cloned().unwrap_or_default();
    if let Some(op) = operation.and_then(Value::as_object) {
        for key in [
            "type",
            "phase",
            "current",
            "total",
            "message",
            "can_cancel",
            "can_retry",
            "can_resume",
            "result",
        ] {
            if let Some(val) = op.get(key)
                && !val.is_null()
            {
                snap.insert(key.into(), val.clone());
            }
        }
        for key in ["job_id", "started_at", "finished_at"] {
            if let Some(val) = op.get(key)
                && val.as_str().is_some_and(|s| !s.is_empty())
            {
                snap.insert(key.into(), val.clone());
            }
        }
        let job_state = snap.get("state").and_then(Value::as_str).unwrap_or("");
        let is_terminal = MACHINES["legacy_job"].terminal.contains(job_state);
        if let Some(op_state) = op.get("state").and_then(Value::as_str)
            && !(is_terminal && op_state == "cancelling")
        {
            snap.insert("state".into(), Value::String(op_state.to_owned()));
        }
        if let Some(err) = op.get("error")
            && !err.is_null()
        {
            snap.insert("error".into(), err.clone());
        }
    }
    Value::Object(snap)
}

#[derive(Clone)]
pub struct JobContext {
    pub job_name: String,
    pub job_id: String,
    cancelled: Arc<AtomicBool>,
    manager: Arc<JobManager>,
}

impl JobContext {
    pub fn is_cancelled(&self) -> bool {
        self.cancelled.load(Ordering::Acquire)
    }

    pub fn cancel_flag(&self) -> &AtomicBool {
        &self.cancelled
    }

    pub fn progress(&self, patch: Value) -> Value {
        // Route by job id: a superseded job keeps running while it winds down
        // and would otherwise write its progress into the replacement job that
        // inherited the name (RC-13).
        self.manager.update_progress_by_id(&self.job_id, patch)
    }
}

struct Inner {
    jobs: HashMap<String, Map<String, Value>>,
    names_by_id: HashMap<String, String>,
    cancel_flags: HashMap<String, Arc<AtomicBool>>,
    inflight: HashSet<String>,
    history: Vec<Value>,
}

pub struct JobManager {
    operations: Arc<OperationService>,
    semaphore: Arc<Semaphore>,
    rt_handle: Mutex<Option<tokio::runtime::Handle>>,
    inner: Mutex<Inner>,
}

impl JobManager {
    pub fn new(operations: Arc<OperationService>) -> Arc<Self> {
        Arc::new(Self {
            operations,
            semaphore: Arc::new(Semaphore::new(DEFAULT_MAX_WORKERS)),
            rt_handle: Mutex::new(tokio::runtime::Handle::try_current().ok()),
            inner: Mutex::new(Inner {
                jobs: HashMap::new(),
                names_by_id: HashMap::new(),
                cancel_flags: HashMap::new(),
                inflight: HashSet::new(),
                history: Vec::new(),
            }),
        })
    }

    pub fn get_operation_id(&self, name: &str) -> Option<String> {
        self.inner
            .lock()
            .jobs
            .get(name)
            .and_then(|j| j.get("job_id"))
            .and_then(Value::as_str)
            .map(str::to_owned)
    }

    pub fn name_for_operation_id(&self, job_id: &str) -> Option<String> {
        self.inner.lock().names_by_id.get(job_id).cloned()
    }

    pub fn cancel_by_id(&self, job_id: &str) -> bool {
        match self.name_for_operation_id(job_id) {
            Some(name) => self.cancel(&name),
            None => false,
        }
    }

    pub fn snapshot(&self, name: &str) -> Value {
        let job = {
            let guard = self.inner.lock();
            guard
                .jobs
                .get(name)
                .cloned()
                .map(Value::Object)
                .unwrap_or_else(|| json!({}))
        };
        if let Some(jid) = job.get("job_id").and_then(Value::as_str) {
            let op = self.operations.get(jid);
            return legacy_snapshot_fields(&job, op.as_ref());
        }
        job
    }

    pub fn snapshots(&self) -> Map<String, Value> {
        let names: Vec<String> = self.inner.lock().jobs.keys().cloned().collect();
        let mut out = Map::new();
        for name in names {
            out.insert(name.clone(), self.snapshot(&name));
        }
        out
    }

    pub fn history(&self, limit: usize) -> Vec<Value> {
        let clamped = limit.clamp(1, 200);
        let items: Vec<Value> = {
            let guard = self.inner.lock();
            guard.history.iter().rev().take(clamped).cloned().collect()
        };
        items
            .into_iter()
            .map(|job| {
                let op = job
                    .get("job_id")
                    .and_then(Value::as_str)
                    .and_then(|jid| self.operations.get(jid));
                legacy_snapshot_fields(&job, op.as_ref())
            })
            .collect()
    }

    fn push_progress_to_operations(&self, job_id: &str, patch_obj: &Map<String, Value>) {
        if job_id.is_empty() {
            return;
        }
        let phase = patch_obj.get("phase").and_then(Value::as_str);
        let current = patch_obj.get("current").and_then(Value::as_i64);
        let total = patch_obj.get("total").and_then(Value::as_i64);
        let message = patch_obj.get("message").and_then(Value::as_str);
        let _ = self
            .operations
            .update_progress(job_id, phase, current, total, message);
    }

    pub fn update_progress(&self, name: &str, patch: Value) -> Value {
        let Some(patch_obj) = patch.as_object() else {
            return json!({});
        };
        let (job_id, snapshot) = {
            let mut guard = self.inner.lock();
            let current = if guard.jobs.contains_key(name) {
                guard.jobs.get_mut(name)
            } else {
                guard
                    .jobs
                    .values_mut()
                    .find(|j| j.get("job_id").and_then(Value::as_str) == Some(name))
            };
            let Some(cur) = current else {
                return json!({});
            };
            let st = cur.get("state").and_then(Value::as_str).unwrap_or("");
            if st != "queued" && st != "running" {
                return json!({});
            }
            for (k, v) in patch_obj {
                cur.insert(k.clone(), v.clone());
            }
            let jid = cur
                .get("job_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            (jid, Value::Object(cur.clone()))
        };
        self.push_progress_to_operations(&job_id, patch_obj);
        snapshot
    }

    /// Apply a progress patch to the job that owns `job_id`, and only that job.
    ///
    /// Names are reusable: `submit(name, replace = true, ..)` swaps the running
    /// job for a new one under the same name while the old worker finishes.
    /// Looking the job up by name would then overwrite the replacement's
    /// progress and emit its SSE events (RC-13).
    pub fn update_progress_by_id(&self, job_id: &str, patch: Value) -> Value {
        if job_id.is_empty() {
            return json!({});
        }
        let Some(patch_obj) = patch.as_object() else {
            return json!({});
        };
        let (jid, snapshot) = {
            let mut guard = self.inner.lock();
            let Some(cur) = guard
                .jobs
                .values_mut()
                .find(|j| j.get("job_id").and_then(Value::as_str) == Some(job_id))
            else {
                return json!({});
            };
            let st = cur.get("state").and_then(Value::as_str).unwrap_or("");
            if st != "queued" && st != "running" {
                return json!({});
            }
            for (k, v) in patch_obj {
                cur.insert(k.clone(), v.clone());
            }
            let jid = cur
                .get("job_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            (jid, Value::Object(cur.clone()))
        };
        self.push_progress_to_operations(&jid, patch_obj);
        snapshot
    }

    pub fn cancel(&self, name: &str) -> bool {
        let (cancelled_job, job_id_to_cancel) = {
            let mut guard = self.inner.lock();
            let (st, job_id) = match guard.jobs.get(name) {
                Some(job) => (
                    job.get("state")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned(),
                    job.get("job_id")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_owned(),
                ),
                None => return false,
            };
            if st != "queued" && st != "running" {
                return false;
            }
            if let Some(flag) = guard.cancel_flags.get(&job_id) {
                flag.store(true, Ordering::Release);
            }
            if st == "queued" {
                let finished = if let Some(job) = guard.jobs.get_mut(name) {
                    job.insert("state".into(), Value::String("cancelled".to_owned()));
                    job.insert("finished_at".into(), Value::String(now_iso()));
                    Value::Object(job.clone())
                } else {
                    return false;
                };
                guard.names_by_id.remove(&job_id);
                guard.cancel_flags.remove(&job_id);
                guard.inflight.remove(&job_id);
                guard.history.push(finished.clone());
                if guard.history.len() > HISTORY_LIMIT {
                    let drop_n = guard.history.len() - HISTORY_LIMIT;
                    guard.history.drain(..drop_n);
                }
                (Some(finished), None)
            } else {
                (None, Some(job_id))
            }
        };
        if let Some(job) = cancelled_job {
            self.sync_finish(&job);
        } else if let Some(jid) = job_id_to_cancel {
            let _ = self.operations.request_cancel(&jid);
        }
        true
    }

    pub fn submit<F>(
        self: &Arc<Self>,
        name: &str,
        replace: bool,
        operation_type: Option<&str>,
        input_data: Option<&Value>,
        worker: F,
    ) -> Result<Value, String>
    where
        F: FnOnce(JobContext) -> Result<Value, String> + Send + 'static,
    {
        let clean_name = name.trim();
        if clean_name.is_empty() {
            return Err("A job name is required.".to_owned());
        }
        if clean_name.len() > MAX_JOB_NAME_LENGTH {
            return Err("Job name is too long.".to_owned());
        }
        if clean_name.bytes().any(|b| b < 0x20) {
            return Err("Job name contains control characters.".to_owned());
        }

        let (superseded, job_id, job_val, cancel_flag) = {
            let mut guard = self.inner.lock();
            let mut superseded = None;
            if let Some(existing) = guard.jobs.get(clean_name).cloned() {
                let st = existing.get("state").and_then(Value::as_str).unwrap_or("");
                if (st == "queued" || st == "running") && !replace {
                    return Ok(Value::Object(existing));
                }
                if replace && let Some(old_id) = existing.get("job_id").and_then(Value::as_str) {
                    if let Some(flag) = guard.cancel_flags.get(old_id) {
                        flag.store(true, Ordering::Release);
                    }
                    if st == "queued" || st == "running" {
                        let mut sup = existing.clone();
                        sup.insert("state".into(), Value::String("cancelled".to_owned()));
                        sup.insert("finished_at".into(), Value::String(now_iso()));
                        guard.names_by_id.remove(old_id);
                        guard.cancel_flags.remove(old_id);
                        guard.inflight.remove(old_id);
                        let sup_val = Value::Object(sup);
                        guard.history.push(sup_val.clone());
                        if guard.history.len() > HISTORY_LIMIT {
                            let drop_n = guard.history.len() - HISTORY_LIMIT;
                            guard.history.drain(..drop_n);
                        }
                        superseded = Some(sup_val);
                    }
                }
            }
            guard.jobs.remove(clean_name);
            if guard.inflight.len() >= DEFAULT_MAX_JOBS {
                return Err("The background job queue is full.".to_owned());
            }
            let op_type = operation_type.unwrap_or_else(|| operation_type_for_name(clean_name));
            let title = operation_title_for_name(clean_name);
            let op = self.operations.create(op_type, &title, input_data);
            let job_id = op["job_id"].as_str().unwrap_or("").to_owned();
            let mut job = Map::new();
            job.insert("job_id".into(), Value::String(job_id.clone()));
            job.insert("name".into(), Value::String(clean_name.to_owned()));
            job.insert("state".into(), Value::String("queued".to_owned()));
            job.insert("type".into(), Value::String(op_type.to_owned()));
            job.insert("started_at".into(), Value::String(String::new()));
            job.insert("finished_at".into(), Value::String(String::new()));
            job.insert("created_at".into(), Value::String(now_iso()));
            job.insert("error".into(), Value::String(String::new()));
            job.insert("attempt".into(), Value::from(0));
            job.insert("max_attempts".into(), Value::from(1));
            job.insert("duration_seconds".into(), Value::from(0));
            job.insert(
                "can_cancel".into(),
                op.get("can_cancel").cloned().unwrap_or(Value::Bool(true)),
            );
            job.insert(
                "can_retry".into(),
                op.get("can_retry").cloned().unwrap_or(Value::Bool(false)),
            );
            job.insert(
                "can_resume".into(),
                op.get("can_resume").cloned().unwrap_or(Value::Bool(false)),
            );
            let flag = Arc::new(AtomicBool::new(false));
            guard.jobs.insert(clean_name.to_owned(), job.clone());
            guard
                .names_by_id
                .insert(job_id.clone(), clean_name.to_owned());
            guard.cancel_flags.insert(job_id.clone(), Arc::clone(&flag));
            guard.inflight.insert(job_id.clone());
            (superseded, job_id, Value::Object(job), flag)
        };

        if let Some(sup) = superseded {
            self.sync_finish(&sup);
        }

        let mgr = Arc::clone(self);
        let jname = clean_name.to_owned();
        let jid = job_id.clone();
        let sem = Arc::clone(&self.semaphore);
        let ctx = JobContext {
            job_name: jname.clone(),
            job_id: jid.clone(),
            cancelled: Arc::clone(&cancel_flag),
            manager: Arc::clone(self),
        };

        let maybe_handle = tokio::runtime::Handle::try_current()
            .ok()
            .or_else(|| self.rt_handle.lock().clone());
        if let Ok(cur) = tokio::runtime::Handle::try_current() {
            *self.rt_handle.lock() = Some(cur);
        }

        let is_daemon = jname == "auto-import";
        if let Some(handle) = maybe_handle {
            handle.spawn(async move {
                // Continuous daemon jobs must not pin foreground worker permits.
                let _permit = if is_daemon {
                    None
                } else {
                    Some(sem.acquire_owned().await)
                };
                let started = Instant::now();
                let should_run = {
                    let mut guard = mgr.inner.lock();
                    let matches_current = guard
                        .jobs
                        .get(&jname)
                        .and_then(|cur| cur.get("job_id"))
                        .and_then(Value::as_str)
                        == Some(jid.as_str());
                    if !matches_current {
                        guard.names_by_id.remove(&jid);
                        guard.cancel_flags.remove(&jid);
                        guard.inflight.remove(&jid);
                        return;
                    }
                    let cur = guard.jobs.get_mut(&jname).expect("checked");
                    if cancel_flag.load(Ordering::Acquire) {
                        cur.insert("state".into(), Value::String("cancelled".to_owned()));
                        cur.insert("finished_at".into(), Value::String(now_iso()));
                        let finished = Value::Object(cur.clone());
                        guard.names_by_id.remove(&jid);
                        guard.cancel_flags.remove(&jid);
                        guard.inflight.remove(&jid);
                        guard.history.push(finished.clone());
                        drop(guard);
                        mgr.sync_finish(&finished);
                        false
                    } else {
                        cur.insert("state".into(), Value::String("running".to_owned()));
                        cur.insert("started_at".into(), Value::String(now_iso()));
                        cur.insert("attempt".into(), Value::from(1));
                        true
                    }
                };
                if !should_run {
                    return;
                }
                let _ = mgr.operations.mark_running(&jid, "");
                let run_res = tokio::task::spawn_blocking(move || worker(ctx)).await;
                let elapsed = (started.elapsed().as_secs_f64() * 1000.0).round() / 1000.0;
                mgr.complete_job(
                    &jname,
                    &jid,
                    &cancel_flag,
                    run_res.map_err(|e| e.to_string()),
                    elapsed,
                );
            });
        } else {
            // The non-Tokio fallback owns the whole job lifecycle, so a panic in
            // `worker` (or a thread that never starts) used to leave the job
            // "queued"/"running" forever and leak its `inflight` slot.
            let err_name = jname.clone();
            let err_id = jid.clone();
            let err_flag = Arc::clone(&cancel_flag);
            let spawned = std::thread::Builder::new()
                .name(format!("openbox-job-{clean_name}"))
                .spawn(move || {
                    let started = Instant::now();
                    let should_run = {
                        let mut guard = mgr.inner.lock();
                        let matches_current = guard
                            .jobs
                            .get(&jname)
                            .and_then(|cur| cur.get("job_id"))
                            .and_then(Value::as_str)
                            == Some(jid.as_str());
                        if !matches_current {
                            guard.names_by_id.remove(&jid);
                            guard.cancel_flags.remove(&jid);
                            guard.inflight.remove(&jid);
                            return;
                        }
                        let cur = guard.jobs.get_mut(&jname).expect("checked");
                        if cancel_flag.load(Ordering::Acquire) {
                            cur.insert("state".into(), Value::String("cancelled".to_owned()));
                            cur.insert("finished_at".into(), Value::String(now_iso()));
                            let finished = Value::Object(cur.clone());
                            guard.names_by_id.remove(&jid);
                            guard.cancel_flags.remove(&jid);
                            guard.inflight.remove(&jid);
                            guard.history.push(finished.clone());
                            drop(guard);
                            mgr.sync_finish(&finished);
                            false
                        } else {
                            cur.insert("state".into(), Value::String("running".to_owned()));
                            cur.insert("started_at".into(), Value::String(now_iso()));
                            cur.insert("attempt".into(), Value::from(1));
                            true
                        }
                    };
                    if !should_run {
                        return;
                    }
                    let _ = mgr.operations.mark_running(&jid, "");
                    let run_res =
                        std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| worker(ctx)))
                            .map_err(|payload| {
                                format!("Job worker panicked: {}", panic_payload_message(&payload))
                            });
                    let elapsed = (started.elapsed().as_secs_f64() * 1000.0).round() / 1000.0;
                    mgr.complete_job(&jname, &jid, &cancel_flag, run_res, elapsed);
                });
            if let Err(err) = spawned {
                self.complete_job(
                    &err_name,
                    &err_id,
                    &err_flag,
                    Err(format!("Job worker could not start: {err}")),
                    0.0,
                );
            }
        }

        Ok(job_val)
    }

    fn complete_job(
        &self,
        jname: &str,
        jid: &str,
        cancel_flag: &AtomicBool,
        run_res: Result<Result<Value, String>, String>,
        elapsed: f64,
    ) {
        let finished_val = {
            let mut guard = self.inner.lock();
            let out = if let Some(cur) = guard.jobs.get_mut(jname)
                && cur.get("job_id").and_then(Value::as_str) == Some(jid)
            {
                match run_res {
                    Ok(Ok(val)) => {
                        for (k, v) in bounded_result(val) {
                            cur.insert(k, v);
                        }
                        if cancel_flag.load(Ordering::Acquire) {
                            cur.insert("cancelled".into(), Value::Bool(true));
                            cur.insert("state".into(), Value::String("cancelled".to_owned()));
                        } else {
                            cur.insert("state".into(), Value::String("done".to_owned()));
                        }
                    }
                    Ok(Err(err)) => {
                        cur.insert(
                            "state".into(),
                            Value::String(
                                if cancel_flag.load(Ordering::Acquire) {
                                    "cancelled"
                                } else {
                                    "error"
                                }
                                .to_owned(),
                            ),
                        );
                        let truncated: String = err.chars().take(MAX_ERROR_LENGTH).collect();
                        cur.insert("error".into(), Value::String(truncated));
                    }
                    Err(join_err) => {
                        cur.insert("state".into(), Value::String("error".to_owned()));
                        cur.insert("error".into(), Value::String(join_err));
                    }
                }
                cur.insert("finished_at".into(), Value::String(now_iso()));
                cur.insert("duration_seconds".into(), Value::from(elapsed));
                let fin = Value::Object(cur.clone());
                guard.history.push(fin.clone());
                if guard.history.len() > HISTORY_LIMIT {
                    let drop_n = guard.history.len() - HISTORY_LIMIT;
                    guard.history.drain(..drop_n);
                }
                Some(fin)
            } else {
                None
            };
            guard.inflight.remove(jid);
            guard.cancel_flags.remove(jid);
            guard.names_by_id.remove(jid);
            out
        };
        if let Some(fin) = finished_val {
            self.sync_finish(&fin);
        }
    }

    fn sync_finish(&self, job: &Value) {
        let Some(jid) = job.get("job_id").and_then(Value::as_str) else {
            return;
        };
        let state = job.get("state").and_then(Value::as_str).unwrap_or("done");
        let count_errors = job
            .get("counts")
            .and_then(|c| c.get("error"))
            .and_then(|v| v.as_u64().or_else(|| v.as_i64().map(|n| n.max(0) as u64)))
            .unwrap_or(0);
        let has_errors_array = job
            .get("errors")
            .and_then(Value::as_array)
            .is_some_and(|a| !a.is_empty());
        let is_partial_flag = job
            .get("partial_failure")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let op_state =
            if state == "done" && (has_errors_array || count_errors > 0 || is_partial_flag) {
                "partial"
            } else {
                state
            };
        let mut res_map = Map::new();
        for key in [
            "added",
            "merged",
            "skipped",
            "excluded",
            "failed",
            "completed",
            "downloaded",
            "updated",
            "bytes",
            "pruned",
            "trimmed",
        ] {
            if let Some(n) = job.get(key).and_then(Value::as_i64) {
                res_map.insert(key.into(), Value::from(n));
            } else if let Some(u) = job.get(key).and_then(Value::as_u64) {
                res_map.insert(key.into(), Value::from(u));
            }
        }
        if let Some(n) = job.get("files").and_then(Value::as_u64) {
            res_map.insert("files".into(), Value::from(n));
        }
        if let Some(counts) = job.get("counts").and_then(compact_counts) {
            res_map.insert("counts".into(), counts);
        }
        if let Some(safety) = job.get("safety_snapshot_id")
            && (safety.is_string() || safety.is_null())
        {
            res_map.insert("safety_snapshot_id".into(), safety.clone());
        }
        for key in [
            "snapshot_id",
            "game_id",
            "launch_id",
            "created_at",
            "trigger",
            "backup",
            "reason",
        ] {
            if let Some(s) = job.get(key).and_then(Value::as_str) {
                res_map.insert(
                    key.into(),
                    Value::String(truncate_str(s, MAX_FAILURE_SAMPLE_STR_LEN)),
                );
            }
        }
        for key in [
            "dry_run",
            "no_saves",
            "precheck_failed",
            "partial_failure",
            "cancelled",
            "truncated",
            "result_truncated",
        ] {
            if let Some(b) = job.get(key).and_then(Value::as_bool) {
                res_map.insert(key.into(), Value::Bool(b));
            }
        }
        if let Some(obj) = job.as_object() {
            let sample = extract_failure_sample(obj);
            if !sample.is_empty() {
                res_map.insert("failure_sample".into(), Value::Array(sample));
            }
        }
        let result = if res_map.is_empty() {
            None
        } else {
            let bounded = bounded_result(Value::Object(res_map));
            if bounded.is_empty() {
                None
            } else {
                Some(Value::Object(bounded))
            }
        };
        let error = if op_state == "error" {
            let raw = job.get("error").cloned().unwrap_or(Value::Null);
            Some(if raw.is_object() {
                raw
            } else {
                json!({"code": "INTERNAL_ERROR", "message": raw.as_str().unwrap_or(""), "request_id": ""})
            })
        } else {
            None
        };
        let message = job.get("message").and_then(Value::as_str);
        let _ = self
            .operations
            .finish(jid, op_state, result, error, message);
    }

    pub fn shutdown(&self) {
        let flags: Vec<Arc<AtomicBool>> =
            self.inner.lock().cancel_flags.values().cloned().collect();
        for flag in flags {
            flag.store(true, Ordering::Release);
        }
    }

    /// Wait until every in-flight job has left the worker set, or `timeout`
    /// elapses. Returns `true` when the queue drained.
    ///
    /// [`shutdown`](Self::shutdown) only flips the cancel flags. A job that is
    /// already inside a `spawn_blocking` body (a save-vault snapshot, a backup
    /// restore) keeps writing files until it polls the flag, so exiting the
    /// runtime immediately abandons it mid-write and leaves its locks behind.
    pub async fn drain(&self, timeout: Duration) -> bool {
        let deadline = tokio::time::Instant::now() + timeout;
        loop {
            if self.inner.lock().inflight.is_empty() {
                return true;
            }
            if tokio::time::Instant::now() >= deadline {
                return false;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::registry::ProcessRegistry;

    #[test]
    fn bounded_result_over_64kib_preserves_counts_failure_sample_safety_id_and_truncated() {
        let mut files = Vec::new();
        for i in 0..1500 {
            if i % 50 == 0 {
                files.push(json!({
                    "path": format!("/saves/very/long/path/slot_{i:04}.sav"),
                    "relpath": format!("slot_{i:04}.sav"),
                    "status": "error",
                    "error": format!("No space left on device writing file {i}"),
                }));
            } else {
                files.push(json!({
                    "path": format!("/saves/very/long/path/slot_{i:04}.sav"),
                    "relpath": format!("slot_{i:04}.sav"),
                    "status": "restored",
                }));
            }
        }
        let raw = json!({
            "snapshot_id": "snap-1234",
            "safety_snapshot_id": "snap-safety-9999",
            "dry_run": false,
            "partial_failure": true,
            "files": files,
            "counts": {"restored": 1470, "unchanged": 0, "removed": 0, "error": 30},
        });
        assert!(serde_json::to_vec(&raw).unwrap().len() > MAX_JOB_RESULT_BYTES);

        let bounded = bounded_result(raw);
        let serialized_len = serde_json::to_vec(&bounded).unwrap().len();
        assert!(
            serialized_len <= MAX_JOB_RESULT_BYTES,
            "bounded result must fit in 64 KiB, got {serialized_len}"
        );
        assert_eq!(bounded.get("truncated"), Some(&Value::Bool(true)));
        assert_eq!(bounded.get("result_truncated"), Some(&Value::Bool(true)));
        assert_eq!(
            bounded.get("safety_snapshot_id"),
            Some(&json!("snap-safety-9999"))
        );
        assert_eq!(bounded.get("snapshot_id"), Some(&json!("snap-1234")));
        assert_eq!(
            bounded.get("counts"),
            Some(&json!({"restored": 1470, "unchanged": 0, "removed": 0, "error": 30}))
        );
        let sample = bounded
            .get("failure_sample")
            .and_then(Value::as_array)
            .expect("failure_sample preserved");
        assert_eq!(sample.len(), MAX_FAILURE_SAMPLE_ITEMS);
        assert!(bounded.get("files").is_none());
    }

    #[test]
    fn bounded_result_unstructured_huge_payload_has_no_counts() {
        let huge = json!({"blob": "x".repeat(70 * 1024)});
        let bounded = bounded_result(huge);
        assert_eq!(bounded.get("truncated"), Some(&Value::Bool(true)));
        assert_eq!(bounded.get("result_truncated"), Some(&Value::Bool(true)));
        assert!(bounded.get("counts").is_none());
        assert!(bounded.get("error").is_some());
    }

    // RC-43: the non-Tokio fallback ran `worker` without `catch_unwind`, so a
    // panicking job killed its thread before `complete_job` ran, leaving the job
    // stuck "running" and its `inflight` slot leaked forever.
    #[test]
    fn a_panicking_worker_in_the_thread_fallback_fails_the_job() {
        let dir = tempfile::tempdir().unwrap();
        let ops = Arc::new(OperationService::new(dir.path()));
        // A plain (non-`#[tokio::test]`) test has no current runtime handle, so
        // `submit` takes the `std::thread` fallback branch.
        let jm = JobManager::new(Arc::clone(&ops));
        let submitted = jm
            .submit(
                "panicking-job",
                false,
                None,
                None,
                |_ctx| -> Result<Value, String> { panic!("worker exploded") },
            )
            .expect("submit");
        let jid = submitted["job_id"].as_str().expect("job id").to_owned();

        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        let mut finished = None;
        while std::time::Instant::now() < deadline {
            let row = jm.snapshot("panicking-job");
            if row.get("state").and_then(Value::as_str) == Some("error") {
                finished = Some(row);
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
        let finished = finished.expect("a panicking worker must finish the job as an error");
        assert!(
            finished["error"].to_string().contains("panicked"),
            "unexpected error text: {finished}"
        );
        assert!(
            !jm.inner.lock().inflight.contains(&jid),
            "the job must not leak its inflight slot"
        );
        assert!(
            jm.history(10)
                .iter()
                .any(|row| row["job_id"].as_str() == Some(jid.as_str())),
            "the finished job must be recorded in history"
        );
        // The operation row must not stay queued either.
        let op = ops.get(&jid).expect("operation");
        assert_eq!(op["state"], json!("error"));
    }

    // RC-31: `shutdown()` only flipped the cancel flags, so `main` exited the
    // runtime while a save/backup job was still writing files.
    #[tokio::test]
    async fn drain_waits_for_an_in_flight_job() {
        let dir = tempfile::tempdir().unwrap();
        let ops = Arc::new(OperationService::new(dir.path()));
        let jm = JobManager::new(Arc::clone(&ops));
        assert!(
            jm.drain(std::time::Duration::from_secs(1)).await,
            "an idle manager drains immediately"
        );

        let started = Arc::new(tokio::sync::Notify::new());
        let started_w = Arc::clone(&started);
        jm.submit("slow-shutdown-job", false, None, None, move |ctx| {
            started_w.notify_one();
            let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
            while !ctx.is_cancelled() && std::time::Instant::now() < deadline {
                std::thread::sleep(std::time::Duration::from_millis(5));
            }
            Ok(json!({"ok": true}))
        })
        .unwrap();
        started.notified().await;

        jm.shutdown();
        assert!(
            jm.drain(std::time::Duration::from_secs(10)).await,
            "drain must wait for the running job to leave the worker set"
        );
        assert!(
            jm.inner.lock().inflight.is_empty(),
            "the job must be gone from `inflight` once drain returns"
        );
    }

    #[tokio::test]
    async fn job_manager_marks_counts_error_partial_and_preserves_operation_result() {
        let dir = tempfile::tempdir().unwrap();
        let ops = Arc::new(OperationService::new(dir.path()));
        let jm = JobManager::new(Arc::clone(&ops));

        let submitted = jm
            .submit("save-vault-restore:g-1", false, None, None, |_ctx| {
                let mut files = Vec::new();
                for i in 0..1200 {
                    files.push(json!({
                        "path": format!("/saves/dir/file_{i:04}.sav"),
                        "relpath": format!("file_{i:04}.sav"),
                        "status": if i == 1199 { "error" } else { "restored" },
                        "error": if i == 1199 { "ENOSPC" } else { "" },
                    }));
                }
                Ok(json!({
                    "snapshot_id": "snap-orig",
                    "safety_snapshot_id": "snap-safe",
                    "partial_failure": true,
                    "files": files,
                    "counts": {"restored": 1199, "unchanged": 0, "removed": 0, "error": 1},
                }))
            })
            .unwrap();
        let jid = submitted["job_id"].as_str().unwrap().to_owned();

        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        let op = loop {
            let op = ops.get(&jid).unwrap();
            if !matches!(
                op["state"].as_str().unwrap_or(""),
                "queued" | "running" | "cancelling"
            ) {
                break op;
            }
            assert!(std::time::Instant::now() < deadline);
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        };
        assert_eq!(op["state"], json!("partial"));
        assert_eq!(op["result"]["counts"]["error"], json!(1));
        assert_eq!(op["result"]["counts"]["restored"], json!(1199));
        assert_eq!(op["result"]["safety_snapshot_id"], json!("snap-safe"));
        assert_eq!(op["result"]["truncated"], json!(true));
        assert_eq!(
            op["result"]["failure_sample"][0]["relpath"],
            json!("file_1199.sav")
        );
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn superseded_job_progress_never_reaches_its_replacement() {
        let dir = tempfile::tempdir().unwrap();
        let ops = Arc::new(OperationService::new(dir.path()));
        let jm = JobManager::new(Arc::clone(&ops));

        let (started_tx, started_rx) = std::sync::mpsc::channel::<()>();
        let (release_tx, release_rx) = std::sync::mpsc::channel::<()>();
        let (report_tx, report_rx) = std::sync::mpsc::channel::<String>();

        jm.submit("scan", false, None, None, move |ctx| {
            let _ = started_tx.send(());
            // Pause inside the job so it can be superseded mid-flight.
            let _ = release_rx.recv();
            let snapshot = ctx.progress(json!({"phase": "stale", "current": 1, "total": 10}));
            let _ = report_tx.send(snapshot.to_string());
            Ok(json!({}))
        })
        .unwrap();

        started_rx
            .recv_timeout(std::time::Duration::from_secs(10))
            .expect("the first job never started");
        let replacement = jm
            .submit("scan", true, None, None, |_ctx| Ok(json!({})))
            .unwrap();
        assert!(!replacement["job_id"].as_str().unwrap_or("").is_empty());

        let _ = release_tx.send(());

        let reported = report_rx
            .recv_timeout(std::time::Duration::from_secs(10))
            .expect("the superseded worker never reported progress");
        assert_eq!(
            reported, "{}",
            "a superseded job's progress must not touch the job that replaced it"
        );
        let snapshot = jm.snapshot("scan");
        assert_ne!(snapshot.get("phase").and_then(Value::as_str), Some("stale"));
    }

    #[test]
    fn interrupted_save_backup_and_restore_cannot_resume_after_restart() {
        let dir = tempfile::tempdir().unwrap();
        let ops = OperationService::new(dir.path());
        let backup = ops.create("saves.backup", "Save Vault snapshot", None);
        let restore = ops.create("saves.restore", "Save Vault restore", None);
        let b_id = backup["job_id"].as_str().unwrap().to_owned();
        let r_id = restore["job_id"].as_str().unwrap().to_owned();
        ops.mark_running(&b_id, "Backing up").unwrap();
        ops.mark_running(&r_id, "Restoring").unwrap();
        drop(ops);

        // Reload simulates server restart while jobs were active.
        let reloaded = OperationService::new(dir.path());
        let b_after = reloaded.get(&b_id).unwrap();
        let r_after = reloaded.get(&r_id).unwrap();
        assert_eq!(b_after["state"], json!("interrupted"));
        assert_eq!(b_after["can_resume"], json!(false));
        assert_eq!(r_after["state"], json!("interrupted"));
        assert_eq!(r_after["can_resume"], json!(false));
    }

    #[test]
    fn per_game_save_reservation_isolates_games_and_releases_on_drop() {
        let reg = Arc::new(ProcessRegistry::new());
        let g1 = reg
            .try_reserve_save_op(
                "g-1",
                "finalizing_backup",
                "lid-1",
                "Finishing backup",
                true,
                None,
            )
            .expect("reserve g-1");
        g1.attach_job("job-1");
        assert!(reg.active_save_op("g-1").is_some());
        assert_eq!(reg.active_save_op("g-1").unwrap().job_ids, vec!["job-1"]);

        // Same game blocked
        assert!(
            reg.try_reserve_save_op("g-1", "restoring_saves", "", "Restoring saves", true, None)
                .is_err()
        );
        // Different game allowed freely
        let g2 = reg
            .try_reserve_save_op("g-2", "restoring_saves", "", "Restoring saves", true, None)
            .expect("g-2 must not be blocked by g-1");
        drop(g2);
        assert!(reg.active_save_op("g-2").is_none());

        drop(g1);
        assert!(reg.active_save_op("g-1").is_none());
        // Now g-1 can be reserved again
        let _g1_again = reg
            .try_reserve_save_op("g-1", "restoring_saves", "", "Restoring saves", true, None)
            .expect("g-1 released after drop");
    }

    #[tokio::test]
    async fn cancelled_mid_write_restore_preserves_safety_snapshot_counts_and_failure_sample() {
        let dir = tempfile::tempdir().unwrap();
        let ops = Arc::new(OperationService::new(dir.path()));
        let jm = JobManager::new(Arc::clone(&ops));
        let started = Arc::new(tokio::sync::Notify::new());
        let started_w = Arc::clone(&started);

        let submitted = jm
            .submit(
                "save-vault-restore:g-cancel-mid",
                false,
                Some("saves.restore"),
                None,
                move |ctx| {
                    started_w.notify_one();
                    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(3);
                    while !ctx.is_cancelled() && std::time::Instant::now() < deadline {
                        std::thread::sleep(std::time::Duration::from_millis(5));
                    }
                    Ok(json!({
                        "snapshot_id": "snap-1",
                        "safety_snapshot_id": "snap-safe-cancel",
                        "cancelled": true,
                        "counts": {"restored": 2, "unchanged": 0, "removed": 0, "error": 1},
                        "failure_sample": [{"relpath": "slot2.sav", "error": "write interrupted"}],
                    }))
                },
            )
            .unwrap();
        let jid = submitted["job_id"].as_str().unwrap().to_owned();
        started.notified().await;
        assert!(jm.cancel_by_id(&jid));

        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        let op = loop {
            if let Some(op) = ops.get(&jid)
                && op["state"] == "cancelled"
            {
                break op;
            }
            assert!(std::time::Instant::now() < deadline);
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        };
        assert_eq!(op["state"], json!("cancelled"));
        assert_eq!(op["result"]["cancelled"], json!(true));
        assert_eq!(
            op["result"]["safety_snapshot_id"],
            json!("snap-safe-cancel")
        );
        assert_eq!(op["result"]["counts"]["restored"], json!(2));
        assert_eq!(op["result"]["counts"]["error"], json!(1));
        assert_eq!(
            op["result"]["failure_sample"][0]["relpath"],
            json!("slot2.sav")
        );
    }
}
