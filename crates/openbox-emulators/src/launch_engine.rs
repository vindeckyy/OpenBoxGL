//! Game launch supervision, process tree control (pause/resume/stop/kill/restart),
//! persisted `active_sessions` lifecycle, crash-restart reconciliation, and shutdown reaping.
//! Mirrors and hardens `pkg/state/launch.py`.

use std::collections::{HashMap, HashSet};
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, LazyLock};
use std::time::{Duration, Instant};

use openbox_core::{ApiError, SESSION_ABANDONED, SESSION_ACTIVE, SESSION_STOPPING};
use openbox_platform::{
    apply_scrubbed_env, process_alive, process_command_argv, process_command_line,
    process_group_id, process_is_zombie, process_start_token, resume_process_tree,
    suspend_process_tree, terminate_process_tree,
};
use openbox_runtime::{
    AppState, PostSessionEvent, SessionEventParams, SessionExitKind, SessionExitOutcome,
    sse::ra_cache_snapshot,
};
use openbox_store::StateError;
use parking_lot::{Condvar, Mutex};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use uuid::Uuid;

use crate::defs::{effective_launch_inputs, load_adapters, resolve_launch};
use crate::gamescope::wrap_launch_command;
use crate::perf::{apply_perf_profile, effective_profile_name, restore_perf_profile};
use crate::resume::{
    ArmedResumeLaunch, CaptureLimits, ResumeRequest, arm_resume_launch, cleanup_aborted_staging,
    collect_resume_capture, is_pre_armed_resume_extra_args, merge_pre_armed_extra_args,
    resume_status,
};
use crate::tracking::{
    TrackingPolicy, WaitControl, close_store_client, prepare_tracking, wait_for_session_exit,
};

/// Optional tuning hooks for `start_game_with_options` (used by tests to pass deterministic
/// tracking bounds without changing production defaults).
#[derive(Debug, Clone, Default)]
pub struct LaunchOptions {
    pub extra_args: Vec<String>,
    pub tracking_policy: Option<TrackingPolicy>,
}

#[derive(Default)]
struct PauseTracker {
    paused_at: Option<Instant>,
    accumulated: Duration,
}

static PAUSE_TRACKERS: LazyLock<Mutex<HashMap<String, PauseTracker>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

#[derive(Clone)]
struct SessionRuntimeHandle {
    control: Arc<WaitControl>,
    done: Arc<(Mutex<bool>, Condvar)>,
}

static SESSION_CONTROLS: LazyLock<Mutex<HashMap<String, SessionRuntimeHandle>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

fn pause_tracker_set_paused(launch_id: &str, paused: bool) {
    let mut guard = PAUSE_TRACKERS.lock();
    let entry = guard.entry(launch_id.to_owned()).or_default();
    if paused {
        entry.paused_at.get_or_insert_with(Instant::now);
    } else if let Some(since) = entry.paused_at.take() {
        entry.accumulated += since.elapsed();
    }
}

fn pause_tracker_take_duration(launch_id: &str) -> Duration {
    let Some(mut tracker) = PAUSE_TRACKERS.lock().remove(launch_id) else {
        return Duration::ZERO;
    };
    if let Some(since) = tracker.paused_at.take() {
        tracker.accumulated += since.elapsed();
    }
    tracker.accumulated
}

fn register_session_control(
    launch_id: &str,
    control: Arc<WaitControl>,
) -> Arc<(Mutex<bool>, Condvar)> {
    let done = Arc::new((Mutex::new(false), Condvar::new()));
    SESSION_CONTROLS.lock().insert(
        launch_id.to_owned(),
        SessionRuntimeHandle {
            control,
            done: Arc::clone(&done),
        },
    );
    done
}

fn get_session_control(launch_id: &str) -> Option<SessionRuntimeHandle> {
    SESSION_CONTROLS.lock().get(launch_id).cloned()
}

fn remove_session_control(launch_id: &str) -> Option<SessionRuntimeHandle> {
    SESSION_CONTROLS.lock().remove(launch_id)
}

fn mark_done(done: &(Mutex<bool>, Condvar)) {
    let mut finished = done.0.lock();
    *finished = true;
    done.1.notify_all();
}

fn wait_done(done: &(Mutex<bool>, Condvar), timeout: Duration) -> bool {
    let mut finished = done.0.lock();
    if *finished {
        return true;
    }
    let _ = done.1.wait_for(&mut finished, timeout);
    *finished
}

/// Idempotent performance-profile lease ensuring performance settings are restored
/// exactly once across every error, cancellation, crash, reattach, and shutdown path.
struct PerfLease {
    profile_name: String,
    applied: bool,
    restored: AtomicBool,
}

impl PerfLease {
    fn new(profile_name: String, applied: bool) -> Self {
        Self {
            profile_name,
            applied,
            restored: AtomicBool::new(false),
        }
    }

    fn restore(&self, app: &Arc<AppState>, state_hint: Option<&Value>) {
        if !self.applied || self.profile_name.is_empty() {
            return;
        }
        if self.restored.swap(true, Ordering::AcqRel) {
            return;
        }
        if let Some(st) = state_hint {
            let _ = restore_perf_profile(&self.profile_name, st);
        } else if let Ok(st) = app.load_state_view() {
            let _ = restore_perf_profile(&self.profile_name, &st);
        }
    }
}

/// Synchronizes supervisor thread startup with state persistence and `running` registration
/// so an immediate child exit can never publish completion before start is committed.
#[derive(Clone, Copy, PartialEq, Eq)]
enum StartGateState {
    Pending,
    Ready,
    Aborted,
}

struct StartGate {
    state: Mutex<StartGateState>,
    cv: Condvar,
}

impl StartGate {
    fn new() -> Self {
        Self {
            state: Mutex::new(StartGateState::Pending),
            cv: Condvar::new(),
        }
    }

    fn wait(&self) -> StartGateState {
        let mut st = self.state.lock();
        while *st == StartGateState::Pending {
            self.cv.wait(&mut st);
        }
        *st
    }

    fn signal_ready(&self) {
        let mut st = self.state.lock();
        *st = StartGateState::Ready;
        self.cv.notify_all();
    }

    fn signal_abort(&self) {
        let mut st = self.state.lock();
        *st = StartGateState::Aborted;
        self.cv.notify_all();
    }
}

/// RAII guard holding the stable-ID pending reservation in `ProcessRegistry::pending_launches`
/// through launch preparation and releasing it on any failure path.
struct PendingLaunchGuard<'a> {
    app: &'a Arc<AppState>,
    stable_game_id: String,
    launch_id: String,
    armed: bool,
}

impl<'a> PendingLaunchGuard<'a> {
    fn new(app: &'a Arc<AppState>, stable_game_id: &str, launch_id: &str) -> Self {
        Self {
            app,
            stable_game_id: stable_game_id.to_owned(),
            launch_id: launch_id.to_owned(),
            armed: !stable_game_id.is_empty(),
        }
    }

    fn disarm(&mut self) {
        self.armed = false;
    }
}

impl Drop for PendingLaunchGuard<'_> {
    fn drop(&mut self) {
        if !self.armed || self.stable_game_id.is_empty() {
            return;
        }
        // lock ordering (ADR 0007): PROCESS lock only, no I/O or state transaction.
        let mut reg = self.app.registry.lock();
        let matches = reg
            .pending_launches
            .get(&self.stable_game_id)
            .and_then(|v| v.get("launch_id"))
            .and_then(Value::as_str)
            == Some(self.launch_id.as_str());
        if matches {
            reg.pending_launches.remove(&self.stable_game_id);
        }
    }
}

fn stable_id_matches_game(game: &Value, stable_id: &str) -> bool {
    if stable_id.is_empty() {
        return false;
    }
    if game.get("game_id").and_then(Value::as_str) == Some(stable_id) {
        return true;
    }
    game.get("legacy_game_ids")
        .and_then(Value::as_array)
        .is_some_and(|arr| arr.iter().any(|v| v.as_str() == Some(stable_id)))
}

fn game_screenshots_set(game: &Value) -> HashSet<String> {
    game.get("screenshots")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_owned)
                .collect()
        })
        .unwrap_or_default()
}

fn ra_int(snapshot: Option<&Value>, key: &str) -> i64 {
    snapshot
        .and_then(|s| s.get(key))
        .and_then(|v| {
            v.as_i64()
                .or_else(|| v.as_u64().map(|u| u as i64))
                .or_else(|| v.as_str().and_then(|st| st.trim().parse().ok()))
        })
        .unwrap_or(0)
}

fn build_ra_recap_block(game: Option<&Value>, baseline: Option<&Value>, current: &Value) -> Value {
    let tracked = game
        .and_then(|g| g.get("ra_game_id"))
        .and_then(Value::as_str)
        .is_some_and(|s| !s.trim().is_empty());
    let available = current.as_object().is_some_and(|o| !o.is_empty());
    let earned = ra_int(Some(current), "earned");
    let earned_hardcore = ra_int(Some(current), "earned_hardcore");
    let progress_pct = if available {
        current
            .get("progress_pct")
            .and_then(Value::as_f64)
            .unwrap_or(0.0)
    } else {
        0.0
    };
    let (earned_delta, earned_hardcore_delta) = match baseline {
        None => (0, 0),
        Some(base) => (
            (earned - ra_int(Some(base), "earned")).max(0),
            (earned_hardcore - ra_int(Some(base), "earned_hardcore")).max(0),
        ),
    };
    json!({
        "tracked": tracked,
        "available": available,
        "baseline": baseline.is_some(),
        "earned": earned,
        "earned_hardcore": earned_hardcore,
        "total": ra_int(Some(current), "total"),
        "progress_pct": progress_pct,
        "mastered": available && current.get("mastered").and_then(Value::as_bool).unwrap_or(false),
        "earned_delta": earned_delta,
        "earned_hardcore_delta": earned_hardcore_delta,
    })
}

fn build_recap_resume_state(
    root_dir: &Path,
    data_dir: &Path,
    state_opt: Option<&Value>,
    game_opt: Option<&Value>,
    game_id: &str,
    launch_id: &str,
    clean_exit: bool,
) -> (bool, Value) {
    let settings = state_opt
        .and_then(|s| s.get("settings"))
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    if !settings
        .get("quick_resume_enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true)
    {
        return (
            false,
            json!({
                "status": "off",
                "job_id": Value::Null,
                "snapshot_id": Value::Null,
                "capture_id": Value::Null,
                "reason": "Quick Resume is disabled.",
                "captured_at": Value::Null,
                "from_this_launch": false,
            }),
        );
    }
    let Some(game) = game_opt.filter(|_| !game_id.trim().is_empty()) else {
        return (
            false,
            json!({
                "status": "skipped",
                "job_id": Value::Null,
                "snapshot_id": Value::Null,
                "capture_id": Value::Null,
                "reason": "",
                "captured_at": Value::Null,
                "from_this_launch": false,
            }),
        );
    };
    let profiles = state_opt
        .and_then(|s| s.get("profiles"))
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    let adapters = load_adapters(root_dir, Some(data_dir));
    let status = resume_status(game, &settings, &profiles, &adapters, data_dir);
    let enabled = status
        .get("enabled")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let capable = status
        .get("capable")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let available = status
        .get("available")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let stale = status
        .get("stale")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let corrupt = status
        .get("corrupt")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let hardcore = status
        .get("hardcore_restricted")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let unsafe_tpl = status
        .get("unsafe_template")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let verified_avail =
        enabled && capable && available && !stale && !corrupt && !hardcore && !unsafe_tpl;
    let resume_avail = clean_exit && verified_avail;
    let reason = status.get("reason").and_then(Value::as_str).unwrap_or("");
    if !capable {
        return (
            resume_avail,
            json!({
                "status": "off",
                "job_id": Value::Null,
                "snapshot_id": Value::Null,
                "capture_id": Value::Null,
                "reason": reason,
                "captured_at": Value::Null,
                "from_this_launch": false,
            }),
        );
    }
    let state_info = status.get("state").and_then(Value::as_object);
    let capture_id = state_info
        .and_then(|s| s.get("capture_id"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let captured_at = state_info
        .and_then(|s| s.get("captured_at"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let state_launch_id = state_info
        .and_then(|s| s.get("launch_id"))
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("");
    let lid = launch_id.trim();
    if verified_avail && !lid.is_empty() && state_launch_id == lid {
        return (
            resume_avail,
            json!({
                "status": "saved",
                "job_id": Value::Null,
                "snapshot_id": capture_id.map(Value::from).unwrap_or(Value::Null),
                "capture_id": capture_id.map(Value::from).unwrap_or(Value::Null),
                "reason": "",
                "captured_at": captured_at.map(Value::from).unwrap_or(Value::Null),
                "from_this_launch": true,
            }),
        );
    }
    if verified_avail {
        return (
            resume_avail,
            json!({
                "status": "skipped",
                "job_id": Value::Null,
                "snapshot_id": capture_id.map(Value::from).unwrap_or(Value::Null),
                "capture_id": capture_id.map(Value::from).unwrap_or(Value::Null),
                "reason": "Using an earlier checkpoint; this session did not produce a new one.",
                "captured_at": captured_at.map(Value::from).unwrap_or(Value::Null),
                "from_this_launch": false,
            }),
        );
    }
    (
        resume_avail,
        json!({
            "status": "no_saves",
            "job_id": Value::Null,
            "snapshot_id": Value::Null,
            "capture_id": Value::Null,
            "reason": reason,
            "captured_at": Value::Null,
            "from_this_launch": false,
        }),
    )
}

pub fn cmd_fingerprint(args: &[String]) -> String {
    let joined = args.join("\0");
    hex::encode(&Sha256::digest(joined.as_bytes())[..12])
}

pub fn resolve_game_from_payload(
    state: &Value,
    payload: &Map<String, Value>,
) -> Result<(usize, Value), ApiError> {
    let games = state
        .get("games")
        .and_then(Value::as_array)
        .ok_or_else(|| ApiError::game_not_found("Game not found"))?;
    if let Some(gid) = payload
        .get("game_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        for (idx, g) in games.iter().enumerate() {
            if stable_id_matches_game(g, gid) {
                return Ok((idx, g.clone()));
            }
        }
        return Err(ApiError::game_not_found("Game not found"));
    }
    let idx = payload
        .get("id")
        .or_else(|| payload.get("legacy_id"))
        .and_then(|v| {
            v.as_u64()
                .map(|n| n as usize)
                .or_else(|| v.as_str().and_then(|s| s.parse::<usize>().ok()))
        })
        .ok_or_else(|| ApiError::bad_request("missing or invalid game id"))?;
    let game = games
        .get(idx)
        .cloned()
        .ok_or_else(|| ApiError::game_not_found("Game not found"))?;
    Ok((idx, game))
}

pub fn start_game(
    app: &Arc<AppState>,
    index: usize,
    stable_game_id: &str,
) -> Result<Value, ApiError> {
    start_game_with_options(app, index, stable_game_id, LaunchOptions::default())
}

pub fn start_game_with_extra_args(
    app: &Arc<AppState>,
    index: usize,
    stable_game_id: &str,
    extra_args: &[String],
) -> Result<Value, ApiError> {
    start_game_with_options(
        app,
        index,
        stable_game_id,
        LaunchOptions {
            extra_args: extra_args.to_vec(),
            tracking_policy: None,
        },
    )
}

pub fn start_game_with_options(
    app: &Arc<AppState>,
    index: usize,
    stable_game_id: &str,
    options: LaunchOptions,
) -> Result<Value, ApiError> {
    start_game_internal(
        app,
        index,
        stable_game_id,
        ResumeRequest::CleanPlay,
        options,
    )
}

/// Unified single-launch entry point for explicit Quick Resume (`Latest`, `File`, `Moment`)
/// and Clean Play (`CleanPlay`). Revalidates and arms Quick Resume once under the atomic
/// launch reservation before Gamescope/wrappers, and promotes captures only on confirmed clean exit.
pub fn start_game_with_resume(
    app: &Arc<AppState>,
    index: usize,
    stable_game_id: &str,
    resume_request: ResumeRequest,
    options: LaunchOptions,
) -> Result<Value, ApiError> {
    start_game_internal(app, index, stable_game_id, resume_request, options)
}

/// Extract an archived game ROM when `extract_archive` is true, mirroring `app/openbox.py:build_launch`.
fn prepare_launch_game_path(game: &mut Value, data_dir: &Path) -> Result<(), String> {
    if !game
        .get("extract_archive")
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        return Ok(());
    }
    let raw_path = game
        .get("path")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    if raw_path.is_empty() {
        let name = game
            .get("name")
            .and_then(Value::as_str)
            .unwrap_or("This game");
        return Err(format!("{name} has no launch path."));
    }
    let archive = Path::new(&raw_path);
    if !archive.exists() {
        return Err(format!("The configured path no longer exists:\n{raw_path}"));
    }
    let member = game
        .get("archive_member")
        .and_then(Value::as_str)
        .unwrap_or("");
    let cache_root = data_dir.join("cache").join("archives");
    let extracted = openbox_io::archives::extract_game(archive, &cache_root, member)?;
    if let Some(obj) = game.as_object_mut() {
        obj.insert(
            "path".to_owned(),
            Value::String(extracted.to_string_lossy().into_owned()),
        );
    }
    Ok(())
}

fn start_game_internal(
    app: &Arc<AppState>,
    index: usize,
    stable_game_id: &str,
    resume_request: ResumeRequest,
    options: LaunchOptions,
) -> Result<Value, ApiError> {
    // Phase 1: Read-only target resolution (no PROCESS lock held).
    let state = app
        .load_state()
        .map_err(|e| ApiError::state_unavailable(e.to_string()))?;
    let games = state
        .get("games")
        .and_then(Value::as_array)
        .ok_or_else(|| ApiError::game_not_found("Game not found"))?;
    let game = if !stable_game_id.is_empty() {
        games
            .iter()
            .find(|g| stable_id_matches_game(g, stable_game_id))
            .cloned()
            .ok_or_else(|| ApiError::game_not_found("Game not found"))?
    } else {
        games
            .get(index)
            .cloned()
            .ok_or_else(|| ApiError::game_not_found("Game not found"))?
    };

    let gid = game
        .get("game_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(stable_game_id)
        .to_owned();
    let game_name = game
        .get("name")
        .and_then(Value::as_str)
        .unwrap_or("Untitled")
        .to_owned();
    let platform = game
        .get("platform")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();

    let launch_id = format!("run-{}", &Uuid::new_v4().simple().to_string()[..12]);
    let shots_before = game_screenshots_set(&game);
    let launch_save_paths_fp = openbox_runtime::save_paths_fingerprint(&game);

    // Phase 2: Atomically reserve the stable game ID before launch preparation.
    // Released automatically by `pending_guard` on any failure path.
    {
        // lock ordering (ADR 0007): PROCESS lock only, released before any I/O or state write.
        let mut reg = app.registry.lock();
        if !gid.is_empty() {
            if reg
                .running
                .values()
                .any(|s| s.get("stable_game_id").and_then(Value::as_str) == Some(gid.as_str()))
            {
                return Err(ApiError::conflict("This game is already running.")
                    .with_code("LAUNCH_ALREADY_ACTIVE")
                    .with_detail(json!({"stable_game_id": gid, "state": "running"})));
            }
            if reg.pending_launches.contains_key(&gid) {
                return Err(ApiError::conflict("This game is already launching.")
                    .with_code("LAUNCH_ALREADY_ACTIVE")
                    .with_detail(json!({"stable_game_id": gid, "state": "pending"})));
            }
            if let Some(save_op) = reg.save_operations.get(&gid)
                && matches!(
                    save_op.kind.as_str(),
                    "finalizing_backup" | "restoring_saves"
                )
            {
                let msg = if save_op.kind == "finalizing_backup" {
                    "Finishing backup for this game. Wait a moment or cancel the backup before launching."
                } else {
                    "Save restore is in progress for this game."
                };
                return Err(ApiError::conflict(msg)
                    .with_code("SAVE_OPERATION_IN_PROGRESS")
                    .with_detail(json!({
                        "kind": save_op.kind,
                        "label": save_op.label,
                        "job_ids": save_op.job_ids,
                        "game_id": gid,
                        "launch_id": save_op.launch_id,
                    })));
            }
            reg.pending_launches.insert(
                gid.clone(),
                json!({
                    "launch_id": launch_id,
                    "id": index,
                    "game_id": gid,
                    "stable_game_id": gid,
                    "game": game_name,
                    "platform": platform,
                    "status": "pending",
                }),
            );
        }
    }
    let mut pending_guard = PendingLaunchGuard::new(app, &gid, &launch_id);

    // Phase 3: Launch preparation, single-path Quick Resume arming/validation (under
    // reservation, BEFORE Gamescope/wrappers), and pre-launch tracking baseline (outside PROCESS lock).
    let profiles = state
        .get("profiles")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    let settings_map = state
        .get("settings")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    let settings = Value::Object(settings_map.clone());
    let is_explicit_resume = !matches!(resume_request, ResumeRequest::CleanPlay);
    if is_explicit_resume
        && !settings_map
            .get("quick_resume_enabled")
            .and_then(Value::as_bool)
            .unwrap_or(true)
    {
        return Err(ApiError::new(
            400,
            "QUICK_RESUME_DISABLED",
            "Quick Resume is disabled in Settings.",
        ));
    }

    let adapters = load_adapters(&app.root_dir, Some(&app.data_dir));
    let (mut eff_game, eff_profiles, extra_platform_args) =
        effective_launch_inputs(&game, &profiles, &settings_map);
    prepare_launch_game_path(&mut eff_game, &app.data_dir).map_err(|msg| {
        if is_explicit_resume {
            ApiError::new(400, "RESUME_PATH_MISSING", msg)
        } else {
            ApiError::bad_request(msg)
        }
    })?;
    let mut plan = resolve_launch(
        &eff_game,
        &eff_profiles,
        &adapters,
        &app.data_dir,
        Some(&state),
    )
    .map_err(|msg| {
        if is_explicit_resume {
            ApiError::new(400, "RESUME_PATH_MISSING", msg)
        } else {
            ApiError::bad_request(msg)
        }
    })?;
    if !extra_platform_args.is_empty() {
        plan.args.extend(extra_platform_args);
    }

    let pre_armed_resume =
        !is_explicit_resume && is_pre_armed_resume_extra_args(&options.extra_args, &app.data_dir);
    let (armed_launch, resumed_from_state, resumed_state_file, resumed_capture_id) =
        if pre_armed_resume {
            plan.args = merge_pre_armed_extra_args(&plan.args, &options.extra_args);
            (None, false, None, None)
        } else {
            let armed_res = arm_resume_launch(
                &plan,
                &eff_game,
                &settings_map,
                Some(&state),
                &app.data_dir,
                &launch_id,
                resume_request,
            )
            .map_err(|e| e.into_api_error())?;
            plan.args = armed_res.args;
            plan.warnings.extend(armed_res.warnings);
            if !options.extra_args.is_empty() {
                plan.args.extend(options.extra_args.iter().cloned());
            }
            (
                armed_res.armed,
                armed_res.resumed_from_state,
                armed_res.state_file,
                armed_res.capture_id,
            )
        };

    let final_args = wrap_launch_command(&plan.args, &eff_game, &settings);
    if final_args.is_empty() {
        if let Some(ref armed) = armed_launch {
            cleanup_aborted_staging(armed);
        }
        return Err(ApiError::bad_request("Empty launch command."));
    }

    let baseline = prepare_tracking(
        &eff_game,
        &settings,
        &final_args,
        &plan.cwd,
        options.tracking_policy,
    );
    let tracking_mode_name = baseline.config.mode.clone();

    let profile_name = effective_profile_name(&eff_game, &eff_profiles);
    let perf_applied = apply_perf_profile(&profile_name, &state);
    let lease = Arc::new(PerfLease::new(profile_name.clone(), perf_applied));

    // Phase 4: Spawn child process.
    let mut cmd = Command::new(&final_args[0]);
    cmd.args(&final_args[1..])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    // RH-07: games, Wine/Proton binaries, and third-party mods must not inherit the
    // server token or provider secrets. The child gets an explicit scrubbed
    // environment (PATH/HOME/DISPLAY/WAYLAND_DISPLAY/XDG_*/locale survive) instead
    // of an implicit copy of the launcher's.
    apply_scrubbed_env(&mut cmd);
    // RH-66: apply vetted per-game launch_env overrides after scrubbing server secrets.
    if let Some(env_map) = eff_game.get("launch_env").and_then(Value::as_object) {
        for (raw_k, raw_v) in env_map {
            let k = raw_k.trim();
            if k.is_empty()
                || k.contains('=')
                || k.contains('\0')
                || openbox_platform::is_secret_env_name(k)
            {
                continue;
            }
            let up = k.to_ascii_uppercase();
            if up.starts_with("LD_PRELOAD") || up.starts_with("LD_AUDIT") || up.starts_with("DYLD_")
            {
                continue;
            }
            if let Some(v) = raw_v.as_str()
                && !v.contains('\0')
            {
                cmd.env(k, v);
            }
        }
    }
    if !plan.cwd.is_empty() && Path::new(&plan.cwd).is_dir() {
        cmd.current_dir(&plan.cwd);
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        // Put the launched game into its own process group for clean tree stop/pause/resume.
        cmd.process_group(0);
    }

    let child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            if let Some(ref armed) = armed_launch {
                cleanup_aborted_staging(armed);
            }
            lease.restore(app, Some(&state));
            return Err(ApiError::bad_request(format!(
                "Could not launch {game_name}: {e}"
            )));
        }
    };

    let pid = child.id() as i32;
    let pgid = process_group_id(pid);
    let start_tok = process_start_token(pid).unwrap_or_default();
    // RH-72: capture the post-exec argv fingerprint when available so comparing
    // against `/proc/<pid>/cmdline` later does not falsely flag a recycled PID.
    let post_argv = process_command_argv(pid);
    let fp = if post_argv.is_empty() {
        cmd_fingerprint(&final_args)
    } else {
        cmd_fingerprint(&post_argv)
    };
    let cmdline_fp = process_command_line(pid);
    let started_iso = jiff::Timestamp::now().to_string();
    let started_instant = Instant::now();

    // Phase 5: Spawn supervisor thread paused at `StartGate` BEFORE mutating persisted state.
    // If thread creation fails, nothing has been persisted and we cleanly kill+reap the child.
    let start_gate = Arc::new(StartGate::new());
    let control = WaitControl::new();
    let done = register_session_control(&launch_id, Arc::clone(&control));
    let child_slot = Arc::new(Mutex::new(Some(child)));

    let app_sup = Arc::clone(app);
    let lid_sup = launch_id.clone();
    let gid_sup = gid.clone();
    let name_sup = game_name.clone();
    let plat_sup = platform.clone();
    let started_sup = started_iso.clone();
    let start_tok_sup = start_tok.clone();
    let shots_sup = shots_before;
    let save_fp_sup = launch_save_paths_fp.clone();
    let lease_sup = Arc::clone(&lease);
    let gate_sup = Arc::clone(&start_gate);
    let control_sup = Arc::clone(&control);
    let done_sup = Arc::clone(&done);
    let child_slot_sup = Arc::clone(&child_slot);
    let armed_for_abort = armed_launch.clone();
    let armed_sup = armed_launch;

    if let Err(err) = std::thread::Builder::new()
        .name(format!("openbox-session-{lid_sup}"))
        .spawn(move || {
            let mut child = child_slot_sup
                .lock()
                .take()
                .expect("supervisor owns spawned child");
            let gate_result = gate_sup.wait();
            if gate_result == StartGateState::Aborted {
                let _ = terminate_process_tree(pid, false, Some(pgid));
                let _ = terminate_process_tree(pid, true, Some(pgid));
                let _ = child.wait();
                if let Some(ref armed) = armed_sup {
                    cleanup_aborted_staging(armed);
                }
                lease_sup.restore(&app_sup, None);
                let _ = pause_tracker_take_duration(&lid_sup);
                remove_session_control(&lid_sup);
                mark_done(&done_sup);
                return;
            }

            let outcome =
                wait_for_session_exit(&mut child, &start_tok_sup, &baseline, &control_sup);
            let _ = child.try_wait();
            let paused_dur = pause_tracker_take_duration(&lid_sup);
            let seconds = started_instant
                .elapsed()
                .saturating_sub(paused_dur)
                .as_secs() as i64;
            finalize_session_once(FinalizeArgs {
                app: &app_sup,
                launch_id: &lid_sup,
                game_id: &gid_sup,
                game_name: &name_sup,
                platform: &plat_sup,
                started_at: &started_sup,
                outcome,
                seconds,
                lease: Some(&lease_sup),
                shots_before: &shots_sup,
                save_paths_fingerprint: Some(&save_fp_sup),
                armed_launch: armed_sup.as_ref(),
            });
            mark_done(&done_sup);
        })
    {
        remove_session_control(&launch_id);
        let _ = terminate_process_tree(pid, true, Some(pgid));
        if let Some(mut unspawned_child) = child_slot.lock().take() {
            let _ = unspawned_child.wait();
        }
        if let Some(ref armed) = armed_for_abort {
            cleanup_aborted_staging(armed);
        }
        lease.restore(app, Some(&state));
        return Err(ApiError::bad_request(format!(
            "Could not spawn session supervisor for {game_name}: {err}"
        )));
    }

    let session_info = json!({
        "launch_id": launch_id,
        "id": index,
        "game_id": gid,
        "stable_game_id": gid,
        "game": game_name,
        "platform": platform,
        "pid": pid,
        "pgid": pgid,
        "proc_start_time": start_tok,
        "cmd_fingerprint": fp,
        "command_fingerprint": cmdline_fp,
        "started": started_iso,
        "start_time": started_iso,
        "perf_profile": if perf_applied { profile_name.as_str() } else { "" },
        "tracking_mode": tracking_mode_name,
        "status": SESSION_ACTIVE,
        "paused": false,
        "precedence": plan.precedence,
        "save_paths_fingerprint": launch_save_paths_fp,
    });

    // Phase 6: Persist active session & first-play updates BEFORE registering `running`
    // and BEFORE releasing the supervisor gate. Check the result and roll back on error.
    let sess_persist = session_info.clone();
    let gid_for_persist = gid.clone();
    let started_for_persist = started_iso.clone();
    let persist_res = app.transact_state(move |st| {
        let game_exists = st
            .get("games")
            .and_then(Value::as_array)
            .is_some_and(|arr| {
                arr.iter()
                    .any(|g| stable_id_matches_game(g, &gid_for_persist))
            });
        if !gid_for_persist.is_empty() && !game_exists {
            return Err(StateError::Corrupt(
                "Game was removed while it was launching".to_owned(),
            ));
        }
        if let Some(arr) = st.get_mut("active_sessions").and_then(Value::as_array_mut) {
            arr.push(sess_persist);
        }
        let first_play = st
            .get("settings")
            .and_then(|s| s.get("progress_on_first_play"))
            .and_then(Value::as_str)
            .unwrap_or("Playing")
            .to_owned();
        if let Some(games_arr) = st.get_mut("games").and_then(Value::as_array_mut)
            && let Some(g) = games_arr
                .iter_mut()
                .find(|g| stable_id_matches_game(g, &gid_for_persist))
            && let Some(obj) = g.as_object_mut()
        {
            let prev = obj.get("play_count").and_then(Value::as_u64).unwrap_or(0);
            obj.insert("play_count".into(), Value::from(prev + 1));
            obj.insert("last_played".into(), Value::String(started_for_persist));
            let progress = obj.get("progress").and_then(Value::as_str).unwrap_or("");
            if (progress.is_empty() || progress == "Unplayed") && !first_play.is_empty() {
                obj.insert("progress".into(), Value::String(first_play));
            }
        }
        Ok(())
    });

    if let Err(err) = persist_res {
        start_gate.signal_abort();
        let _ = wait_done(&done, Duration::from_secs(3));
        lease.restore(app, Some(&state));
        let msg = err.to_string();
        if msg.contains("removed while it was launching") {
            return Err(ApiError::game_not_found(
                "Game was removed while it was launching.",
            ));
        }
        return Err(ApiError::state_unavailable(format!(
            "Could not persist active session: {msg}"
        )));
    }

    // Phase 7: Atomically hand off from `pending_launches` -> `running`, emit `started`
    // (which captures the RA baseline), and then release the supervisor `StartGate`.
    {
        // lock ordering (ADR 0007): PROCESS lock only, no I/O or state transaction.
        let mut reg = app.registry.lock();
        if !gid.is_empty() {
            reg.pending_launches.remove(&gid);
        }
        reg.running.insert(launch_id.clone(), session_info);
    }
    pending_guard.disarm();

    app.sse.session_event(
        &app.registry,
        &app.data_dir,
        SessionEventParams {
            kind: "started",
            launch_id: &launch_id,
            game_name: &game_name,
            exit_code: None,
            seconds: None,
            timed_out: None,
        },
    );
    app.publish_webhook_event(
        "session.started",
        &json!({
            "launch_id": launch_id,
            "game_id": gid,
            "name": game_name,
            "platform": platform,
            "started_at": started_iso,
        }),
    );

    // Supervisor may now observe child exit and publish completion strictly after start.
    start_gate.signal_ready();

    let mut resp = json!({
        "launch_id": launch_id,
        "pid": pid,
        "game_id": gid,
        "game": game_name,
        "precedence": plan.precedence,
        "tracking_mode": tracking_mode_name,
        "warnings": plan.warnings,
        "resumed_from_state": resumed_from_state,
    });
    if let Some(obj) = resp.as_object_mut() {
        if let Some(sf) = resumed_state_file {
            obj.insert("state_file".into(), Value::String(sf));
        }
        if let Some(cid) = resumed_capture_id {
            obj.insert("capture_id".into(), Value::String(cid));
        }
    }
    Ok(resp)
}

struct FinalizeArgs<'a> {
    app: &'a Arc<AppState>,
    launch_id: &'a str,
    game_id: &'a str,
    game_name: &'a str,
    platform: &'a str,
    started_at: &'a str,
    outcome: SessionExitOutcome,
    seconds: i64,
    lease: Option<&'a PerfLease>,
    shots_before: &'a HashSet<String>,
    save_paths_fingerprint: Option<&'a str>,
    armed_launch: Option<&'a ArmedResumeLaunch>,
}

/// Single-owner finalization path per `launch_id` shared by live supervisors,
/// reattached watchers, and graceful shutdown reaping.
fn finalize_session_once(args: FinalizeArgs<'_>) {
    let FinalizeArgs {
        app,
        launch_id,
        game_id,
        game_name,
        platform,
        started_at,
        outcome,
        seconds,
        lease,
        shots_before,
        save_paths_fingerprint,
        armed_launch,
    } = args;

    if !app.claim_session_finalizer(launch_id) {
        return;
    }

    let _ = pause_tracker_take_duration(launch_id);
    remove_session_control(launch_id);

    let (restart_requested, fallback_name) = {
        // lock ordering (ADR 0007): PROCESS lock only, released before any state transaction or I/O.
        let mut reg = app.registry.lock();
        let removed = reg.running.remove(launch_id);
        let restart = removed
            .as_ref()
            .and_then(|v| v.get("restart"))
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let rname = removed
            .as_ref()
            .and_then(|v| v.get("game"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        (restart, rname)
    };

    let stopped_at = jiff::Timestamp::now().to_string();
    // Never credit playtime when no real game process was ever observed
    // (e.g. NotObserved after discovery timeout, or Ambiguous opener without install_dir).
    // For observed sessions, match Python's `max(1, int(elapsed))` floor so real sub-second
    // runs (such as fast controlled scripts) record 1s instead of 0s.
    let elapsed_seconds = if outcome.observed_game {
        seconds.max(1)
    } else {
        0
    };
    let reported_code = outcome.reported_exit_code();
    let timed_out = outcome.timed_out;
    let outcome_kind = outcome.kind.as_str().to_owned();
    let display_name_initial = if !game_name.is_empty() {
        game_name.to_owned()
    } else if !fallback_name.is_empty() {
        fallback_name
    } else {
        "Untitled".to_owned()
    };

    let lid = launch_id.to_owned();
    let gid = game_id.to_owned();
    let gname_for_mut = display_name_initial.clone();
    let plat = platform.to_owned();
    let started = started_at.to_owned();
    let stopped = stopped_at.clone();

    let commit_res = app.transact_state(move |st| {
        if let Some(arr) = st.get_mut("active_sessions").and_then(Value::as_array_mut) {
            arr.retain(|s| s.get("launch_id").and_then(Value::as_str) != Some(lid.as_str()));
        }
        let mut resolved_name = gname_for_mut.clone();
        let mut game_found = false;
        if !gid.is_empty()
            && let Some(games) = st.get_mut("games").and_then(Value::as_array_mut)
            && let Some(g) = games.iter_mut().find(|g| stable_id_matches_game(g, &gid))
            && let Some(obj) = g.as_object_mut()
        {
            game_found = true;
            if let Some(n) = obj
                .get("name")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
            {
                resolved_name = n.to_owned();
            }
            let prev = obj
                .get("playtime_seconds")
                .and_then(Value::as_i64)
                .unwrap_or(0);
            obj.insert(
                "playtime_seconds".into(),
                Value::from(prev + elapsed_seconds),
            );
        }
        let track_history = st
            .get("settings")
            .and_then(|s| s.get("track_session_history"))
            .and_then(Value::as_bool)
            .unwrap_or(true);
        let recap_on = st
            .get("settings")
            .and_then(|s| s.get("session_recap_enabled"))
            .and_then(Value::as_bool)
            .unwrap_or(true);
        if track_history && let Some(hist) = st.get_mut("history").and_then(Value::as_array_mut) {
            hist.push(json!({
                "launch_id": lid,
                "game_id": gid,
                "game": resolved_name,
                "platform": plat,
                "started": started,
                "stopped": stopped,
                "seconds": elapsed_seconds,
                "exit_code": reported_code,
                "timed_out": timed_out,
                "outcome": outcome_kind,
                // A session that finished while recap was off must stay
                // un-recap-able after a restart, when the in-memory suppression
                // set is gone and the recap route falls back to this row (RH-124).
                "recap_suppressed": !recap_on,
            }));
            if hist.len() > 2000 {
                let drop_n = hist.len() - 2000;
                hist.drain(..drop_n);
            }
        }
        Ok((game_found, resolved_name, track_history, recap_on))
    });

    let baseline = app.sse.pop_ra_baseline(launch_id);

    let (
        committed_state,
        session_committed,
        game_found,
        final_game_name,
        history_enabled,
        recap_enabled,
    ) = match commit_res {
        Ok((state, (found, resolved_name, hist_on, recap_on))) => {
            (Some(state), true, found, resolved_name, hist_on, recap_on)
        }
        Err(err) => {
            tracing::error!(
                launch_id = %launch_id,
                error = %err,
                "session commit failed during finalization; attempting active_sessions cleanup"
            );
            let lid_cleanup = launch_id.to_owned();
            let _ = app.transact_local_state(move |st| {
                if let Some(arr) = st.get_mut("active_sessions").and_then(Value::as_array_mut) {
                    arr.retain(|s| {
                        s.get("launch_id").and_then(Value::as_str) != Some(lid_cleanup.as_str())
                    });
                }
                Ok(())
            });
            let fallback_state = app.load_state_view().ok();
            let (hist_on, recap_on) = fallback_state
                .as_ref()
                .map(|st| {
                    let s = st.get("settings");
                    (
                        s.and_then(|x| x.get("track_session_history"))
                            .and_then(Value::as_bool)
                            .unwrap_or(true),
                        s.and_then(|x| x.get("session_recap_enabled"))
                            .and_then(Value::as_bool)
                            .unwrap_or(true),
                    )
                })
                .unwrap_or((false, false));
            (
                fallback_state,
                false,
                false,
                display_name_initial,
                hist_on,
                recap_on,
            )
        }
    };

    // Always restore performance settings on every exit path, even if state commit failed.
    if let Some(lease) = lease {
        lease.restore(app, committed_state.as_deref());
    }

    let game_opt = committed_state.as_ref().and_then(|st| {
        st.get("games")
            .and_then(Value::as_array)
            .and_then(|arr| arr.iter().find(|g| stable_id_matches_game(g, game_id)))
    });
    let settings = committed_state
        .as_ref()
        .and_then(|st| st.get("settings"))
        .cloned()
        .unwrap_or_else(|| json!({}));

    // Ambiguous, timed-out, unobserved, failed, or shutdown exits MUST NOT close the store client.
    if outcome.is_clean()
        && let Some(game) = game_opt
    {
        close_store_client(game, &settings);
    }

    // Collect Quick Resume capture outside all locks: promotes a new atomic generation ONLY on
    // confirmed clean exit (`outcome.is_clean()`), preserving the previous good state on any
    // failed, signaled, timed-out, unobserved, ambiguous, or shutdown exit (B3).
    let checkpoint_outcome = if let (Some(armed), Some(game)) = (armed_launch, game_opt) {
        let settings_map = settings.as_object().cloned().unwrap_or_default();
        Some(collect_resume_capture(
            armed,
            &settings_map,
            game,
            &app.data_dir,
            outcome.is_clean(),
            CaptureLimits::default(),
        ))
    } else {
        None
    };

    // Invoke registered post-session hook (e.g. Save Vault / ZIP on close) outside all locks.
    // Runs even when history/recap are disabled so explicit save protection is preserved;
    // receives exact `outcome` so unreliable/ambiguous/timeout exits skip automatic backups.
    let post_event = PostSessionEvent {
        game_id: game_id.to_owned(),
        launch_id: launch_id.to_owned(),
        game_name: final_game_name.clone(),
        platform: platform.to_owned(),
        started_at: started_at.to_owned(),
        stopped_at: stopped_at.clone(),
        seconds: elapsed_seconds,
        outcome: outcome.clone(),
        history_enabled,
        recap_enabled,
        save_paths_fingerprint: save_paths_fingerprint
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned),
    };
    let hook_extras = app.invoke_post_session_hook(&post_event);

    // Privacy parity (A4): enforce BOTH `track_session_history` AND `session_recap_enabled`.
    let recap_eligible = session_committed && history_enabled && recap_enabled;
    app.sse.record_stopped_launch(launch_id, recap_eligible);

    if recap_eligible {
        let game_missing = !game_found || game_opt.is_none();
        let screenshots_taken = game_opt
            .map(|game| {
                let shots_after = game_screenshots_set(game);
                shots_after.difference(shots_before).count()
            })
            .unwrap_or(0);
        let ra_current = if !game_id.is_empty() {
            ra_cache_snapshot(&app.data_dir, game_id)
        } else {
            json!({})
        };
        let ra_block = build_ra_recap_block(game_opt, baseline.as_ref(), &ra_current);
        let (resume_avail, default_checkpoint) = build_recap_resume_state(
            &app.root_dir,
            &app.data_dir,
            committed_state.as_deref(),
            game_opt,
            game_id,
            launch_id,
            outcome.is_clean(),
        );
        let checkpoint_block = checkpoint_outcome
            .as_ref()
            .map(|cp| cp.to_recap_checkpoint())
            .unwrap_or(default_checkpoint);
        let static_dir = app.root_dir.join("static");
        let mut recap = json!({
            "launch_id": launch_id,
            "game_id": game_id,
            "name": final_game_name,
            "platform": game_opt
                .and_then(|g| g.get("platform"))
                .and_then(Value::as_str)
                .unwrap_or(platform),
            "started_at": started_at,
            "stopped_at": stopped_at,
            "seconds": elapsed_seconds,
            "exit_code": reported_code,
            "exit_kind": outcome.kind.as_str(),
            "timed_out": timed_out,
            "partial": game_missing || !outcome.is_clean(),
            "game_missing": game_missing,
            "progress": game_opt
                .and_then(|g| g.get("progress"))
                .and_then(Value::as_str)
                .unwrap_or(""),
            "screenshots_taken": screenshots_taken,
            "ra": ra_block,
            "resume_state_available": resume_avail,
            "checkpoint": checkpoint_block,
            "capture": {
                "moment": static_dir.join("moments.js").is_file(),
                "clip": static_dir.join("clips.js").is_file(),
            },
        });
        if let Some(Value::Object(extras)) = hook_extras
            && let Some(recap_obj) = recap.as_object_mut()
        {
            for (k, v) in extras {
                if !matches!(k.as_str(), "launch_id" | "game_id") {
                    recap_obj.insert(k, v);
                }
            }
        }
        app.sse.publish_session_recap_once(recap);
    } else {
        app.sse.clear_session_recap();
    }

    app.sse.session_event(
        &app.registry,
        &app.data_dir,
        SessionEventParams {
            kind: "stopped",
            launch_id,
            game_name: &final_game_name,
            exit_code: Some(reported_code),
            seconds: Some(elapsed_seconds),
            timed_out: Some(timed_out),
        },
    );
    app.publish_webhook_event(
        "session.stopped",
        &json!({
            "launch_id": launch_id,
            "game_id": game_id,
            "name": final_game_name,
            "seconds": elapsed_seconds,
            "exit_code": reported_code,
            "timed_out": timed_out,
            "outcome": outcome.kind.as_str(),
            "started_at": started_at,
            "stopped_at": stopped_at,
        }),
    );

    app.mark_session_finalized(launch_id);

    if restart_requested && outcome.kind != SessionExitKind::Shutdown && !game_id.is_empty() {
        // The post-session hook may have just reserved a Save Vault / ZIP backup for
        // this game, and `start_game` refuses while one runs
        // (`409 SAVE_OPERATION_IN_PROGRESS`). Waiting for the backup to release keeps
        // a restart working; the old `let _ =` turned the conflict into a silent
        // no-op (RH-135).
        let deadline = Instant::now() + RESTART_SAVE_OP_GRACE;
        while app.registry.active_save_op(game_id).is_some() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        match start_game(app, 0, game_id) {
            Ok(_) => {}
            Err(err) => {
                tracing::warn!(
                    "Session restart for {game_id} after {launch_id} did not start: {err}"
                );
            }
        }
    }
}

fn owned_process_matches(pid: i32, expected_start: &str) -> bool {
    if pid <= 0 || !process_alive(pid) || process_is_zombie(pid) {
        return false;
    }
    let trimmed = expected_start.trim();
    // Never accept an empty or zero start token: PID reuse could signal an unrelated process.
    if trimmed.is_empty() || trimmed == "0" {
        return false;
    }
    process_start_token(pid)
        .map(|actual| actual.trim() == trimmed)
        .unwrap_or(false)
}

/// How long a restart waits for a backup-on-close to release the game.
const RESTART_SAVE_OP_GRACE: Duration = Duration::from_secs(60);

pub fn control_game_session(
    app: &Arc<AppState>,
    launch_id: &str,
    action: &str,
) -> Result<Value, ApiError> {
    let info = {
        // lock ordering (ADR 0007): PROCESS lock only, released before signaling OS processes.
        let reg = app.registry.lock();
        reg.running.get(launch_id).cloned()
    }
    .ok_or_else(|| ApiError::bad_request("Running session not found."))?;

    let pid = info.get("pid").and_then(Value::as_i64).unwrap_or(0) as i32;
    let pgid = info.get("pgid").and_then(Value::as_i64).map(|x| x as i32);
    let expected_start = info
        .get("proc_start_time")
        .and_then(|v| {
            v.as_str()
                .map(str::to_owned)
                .or_else(|| v.as_f64().map(|f| f.to_string()))
        })
        .unwrap_or_default();
    let was_paused = info.get("paused").and_then(Value::as_bool).unwrap_or(false);
    let game_name = info
        .get("game")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let runtime = get_session_control(launch_id);
    let owned_alive = owned_process_matches(pid, &expected_start);

    match action {
        "pause" => {
            if !owned_alive || !suspend_process_tree(pid, pgid) {
                return Err(ApiError::bad_request("Could not pause this game session."));
            }
            pause_tracker_set_paused(launch_id, true);
            if let Some(ref rt) = runtime {
                rt.control.set_paused(true);
            }
            if let Some(entry) = app.registry.lock().running.get_mut(launch_id) {
                entry["paused"] = Value::Bool(true);
            }
            app.sse.session_event(
                &app.registry,
                &app.data_dir,
                SessionEventParams {
                    kind: "paused",
                    launch_id,
                    game_name: &game_name,
                    exit_code: None,
                    seconds: None,
                    timed_out: None,
                },
            );
            Ok(json!({"ok": true, "launch_id": launch_id, "action": "pause", "paused": true}))
        }
        "resume" => {
            if !owned_alive || !resume_process_tree(pid, pgid) {
                return Err(ApiError::bad_request("Could not resume this game session."));
            }
            pause_tracker_set_paused(launch_id, false);
            if let Some(ref rt) = runtime {
                rt.control.set_paused(false);
            }
            if let Some(entry) = app.registry.lock().running.get_mut(launch_id) {
                entry["paused"] = Value::Bool(false);
            }
            app.sse.session_event(
                &app.registry,
                &app.data_dir,
                SessionEventParams {
                    kind: "resumed",
                    launch_id,
                    game_name: &game_name,
                    exit_code: None,
                    seconds: None,
                    timed_out: None,
                },
            );
            Ok(json!({"ok": true, "launch_id": launch_id, "action": "resume", "paused": false}))
        }
        "stop" | "kill" | "restart" => {
            let force = action == "kill";
            if action == "restart"
                && let Some(entry) = app.registry.lock().running.get_mut(launch_id)
            {
                entry["restart"] = Value::Bool(true);
            }
            if was_paused && !force {
                if owned_alive {
                    let _ = resume_process_tree(pid, pgid);
                }
                pause_tracker_set_paused(launch_id, false);
                if let Some(ref rt) = runtime {
                    rt.control.set_paused(false);
                }
                if let Some(entry) = app.registry.lock().running.get_mut(launch_id) {
                    entry["paused"] = Value::Bool(false);
                }
            }
            // Record stop/force-kill BEFORE signaling so a concurrent watcher cannot
            // observe process exit first and misclassify a force-kill as clean close.
            if let Some(ref rt) = runtime {
                rt.control.request_stop(force);
            }
            if owned_alive {
                let _ = terminate_process_tree(pid, force, pgid);
            }
            Ok(json!({"ok": true, "launch_id": launch_id, "action": action}))
        }
        _ => Err(ApiError::bad_request(
            "Session action must be pause, resume, stop, kill, or restart.",
        )),
    }
}

/// Strictly verify whether a persisted session record still corresponds to the exact
/// live OS process (rejecting dead, zombie, reused PIDs, or missing start tokens).
pub fn verify_persisted_session_identity(obj: &Map<String, Value>) -> bool {
    let pid = obj.get("pid").and_then(Value::as_i64).unwrap_or(0) as i32;
    if pid <= 0 || !process_alive(pid) || process_is_zombie(pid) {
        return false;
    }
    let expected_start = obj
        .get("proc_start_time")
        .and_then(|v| {
            v.as_str()
                .map(str::to_owned)
                .or_else(|| v.as_f64().map(|f| f.to_string()))
        })
        .unwrap_or_default();
    let trimmed_start = expected_start.trim();
    // Never accept a missing or zero start token: PID reuse would alias an unrelated process.
    if trimmed_start.is_empty() || trimmed_start == "0" {
        return false;
    }
    let Some(actual_start) = process_start_token(pid) else {
        return false;
    };
    if actual_start.trim() != trimmed_start {
        return false;
    }
    let expected_fp = obj
        .get("cmd_fingerprint")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if !expected_fp.is_empty() {
        let parts = process_command_argv(pid);
        if !parts.is_empty() && cmd_fingerprint(&parts) != expected_fp {
            return false;
        }
    } else {
        let expected_cmdline = obj
            .get("command_fingerprint")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if !expected_cmdline.is_empty() {
            let actual_cmdline = process_command_line(pid);
            if actual_cmdline.trim() != expected_cmdline {
                return false;
            }
        }
    }
    true
}

/// Reconcile persisted `active_sessions` on server startup: live matching PIDs are reattached,
/// dead or mismatched PIDs are marked `abandoned`.
pub fn reconcile_sessions_on_startup(state: &Value) -> (Vec<Value>, Vec<Value>) {
    let mut reattached = Vec::new();
    let mut abandoned = Vec::new();
    let Some(sessions) = state.get("active_sessions").and_then(Value::as_array) else {
        return (reattached, abandoned);
    };
    for sess in sessions {
        let Some(obj) = sess.as_object() else {
            continue;
        };
        let status = obj.get("status").and_then(Value::as_str).unwrap_or("");
        if status == SESSION_ABANDONED {
            abandoned.push(sess.clone());
            continue;
        }
        if verify_persisted_session_identity(obj) {
            reattached.push(sess.clone());
        } else {
            let mut ab = obj.clone();
            ab.insert("status".into(), Value::String(SESSION_ABANDONED.to_owned()));
            abandoned.push(Value::Object(ab));
        }
    }
    (reattached, abandoned)
}

/// Spawn a supervisor thread for a reattached active session persisted across a server restart.
/// Shares single-finalizer ownership per `launch_id`, checks `(pid, start_token, cmd_fingerprint)`
/// on every poll to detect PID reuse, restores persisted perf profile, and finalizes cleanly even
/// if watcher thread creation fails.
pub fn spawn_reattached_session_watcher(app: &Arc<AppState>, sess: &Value) {
    let Some(obj) = sess.as_object() else {
        return;
    };
    let pid = obj.get("pid").and_then(Value::as_i64).unwrap_or(0) as i32;
    let lid = obj
        .get("launch_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    if pid <= 0 || lid.is_empty() {
        return;
    }
    if app.is_session_finalized_or_finalizing(&lid) {
        return;
    }
    let gid = obj
        .get("game_id")
        .or_else(|| obj.get("stable_game_id"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let gname = obj
        .get("game")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let plat = obj
        .get("platform")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let started_at = obj
        .get("started")
        .or_else(|| obj.get("start_time"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let started_secs = started_at
        .parse::<jiff::Timestamp>()
        .map(|ts| ts.as_second())
        .unwrap_or_else(|_| jiff::Timestamp::now().as_second());
    let perf_profile = obj
        .get("perf_profile")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_owned();
    let lease = Arc::new(PerfLease::new(
        perf_profile.clone(),
        !perf_profile.is_empty(),
    ));
    let saved_fp = obj
        .get("save_paths_fingerprint")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    let identity_map = obj.clone();

    let control = WaitControl::new();
    let done = register_session_control(&lid, Arc::clone(&control));

    let app_sup = Arc::clone(app);
    let lid_sup = lid.clone();
    let gid_sup = gid.clone();
    let gname_sup = gname.clone();
    let plat_sup = plat.clone();
    let started_sup = started_at.clone();
    let saved_fp_sup = saved_fp.clone();
    let lease_sup = Arc::clone(&lease);
    let control_sup = Arc::clone(&control);
    let done_sup = Arc::clone(&done);

    if let Err(err) = std::thread::Builder::new()
        .name(format!("openbox-session-{lid_sup}"))
        .spawn(move || {
            let outcome = loop {
                if control_sup.is_shutdown() {
                    break SessionExitOutcome::shutdown(
                        "Server shutdown interrupted reattached session.",
                    );
                }
                if !verify_persisted_session_identity(&identity_map) {
                    if control_sup.is_force_kill_requested() {
                        break SessionExitOutcome::signaled(None);
                    }
                    break SessionExitOutcome::tracked_close();
                }
                let still_running = app_sup.registry.lock().running.contains_key(&lid_sup);
                if !still_running {
                    remove_session_control(&lid_sup);
                    mark_done(&done_sup);
                    return;
                }
                if control_sup.sleep_interruptible(Duration::from_millis(250))
                    && !control_sup.is_shutdown()
                {
                    std::thread::sleep(Duration::from_millis(25));
                }
            };

            let paused_dur = pause_tracker_take_duration(&lid_sup);
            let seconds =
                (jiff::Timestamp::now().as_second() - started_secs - paused_dur.as_secs() as i64)
                    .max(0);
            let empty_shots = HashSet::new();
            finalize_session_once(FinalizeArgs {
                app: &app_sup,
                launch_id: &lid_sup,
                game_id: &gid_sup,
                game_name: &gname_sup,
                platform: &plat_sup,
                started_at: &started_sup,
                outcome,
                seconds,
                lease: Some(&lease_sup),
                shots_before: &empty_shots,
                save_paths_fingerprint: saved_fp_sup.as_deref(),
                armed_launch: None,
            });
            mark_done(&done_sup);
        })
    {
        tracing::error!(
            launch_id = %lid,
            error = %err,
            "failed to spawn reattached session watcher; finalizing session as ambiguous"
        );
        remove_session_control(&lid);
        mark_done(&done);
        let empty_shots = HashSet::new();
        finalize_session_once(FinalizeArgs {
            app,
            launch_id: &lid,
            game_id: &gid,
            game_name: &gname,
            platform: &plat,
            started_at: &started_at,
            outcome: SessionExitOutcome::ambiguous(format!(
                "Could not spawn reattached session watcher: {err}"
            )),
            seconds: 0,
            lease: Some(&lease),
            shots_before: &empty_shots,
            save_paths_fingerprint: saved_fp.as_deref(),
            armed_launch: None,
        });
    }
}

/// Graceful shutdown session cleanup matching `web_app.py::reap_sessions_for_shutdown`,
/// coordinated with single-finalizer ownership per `launch_id` so every active session
/// commits playtime/history once, restores performance profiles, and leaves no stray records.
pub fn reap_sessions_for_shutdown(app: &Arc<AppState>) {
    let running_snapshot: Vec<(String, Value)> = {
        // lock ordering (ADR 0007): PROCESS lock only, released before signaling/waiting/I/O.
        app.registry
            .lock()
            .running
            .iter()
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect()
    };

    // Signal shutdown to all live supervisor threads and collect their completion handles.
    let mut handles: Vec<(String, Value, Option<SessionRuntimeHandle>)> = Vec::new();
    for (lid, info) in running_snapshot {
        let rt = get_session_control(&lid);
        if let Some(ref h) = rt {
            h.control.request_shutdown();
        }
        handles.push((lid, info, rt));
    }

    // Mark persisted active sessions as stopping before terminating processes.
    let _ = app.transact_local_state(|st| {
        if let Some(arr) = st.get_mut("active_sessions").and_then(Value::as_array_mut) {
            for s in arr {
                if s.get("status").and_then(Value::as_str) == Some(SESSION_ACTIVE) {
                    s["status"] = Value::String(SESSION_STOPPING.to_owned());
                }
            }
        }
        Ok(())
    });

    // Send graceful stop to owned child process trees (verifying start token first).
    let start_token_str = |info: &Value| -> String {
        match info.get("proc_start_time") {
            Some(Value::String(s)) => s.clone(),
            Some(Value::Number(n)) => n.to_string(),
            _ => String::new(),
        }
    };
    for (_, info, _) in &handles {
        let pid = info.get("pid").and_then(Value::as_i64).unwrap_or(0) as i32;
        let pgid = info.get("pgid").and_then(Value::as_i64).map(|x| x as i32);
        let start_tok = start_token_str(info);
        if owned_process_matches(pid, &start_tok) {
            if info.get("paused").and_then(Value::as_bool).unwrap_or(false) {
                let _ = resume_process_tree(pid, pgid);
            }
            let _ = terminate_process_tree(pid, false, pgid);
        }
    }

    // Wait up to 2 seconds for owned processes to exit cleanly after SIGTERM.
    let grace_deadline = Instant::now() + Duration::from_secs(2);
    while Instant::now() < grace_deadline {
        let any_alive = handles.iter().any(|(_, info, _)| {
            let pid = info.get("pid").and_then(Value::as_i64).unwrap_or(0) as i32;
            let start_tok = start_token_str(info);
            owned_process_matches(pid, &start_tok)
        });
        if !any_alive {
            break;
        }
        std::thread::sleep(Duration::from_millis(25));
    }

    // Escalate to SIGKILL for any owned process still alive after grace period.
    for (_, info, _) in &handles {
        let pid = info.get("pid").and_then(Value::as_i64).unwrap_or(0) as i32;
        let pgid = info.get("pgid").and_then(Value::as_i64).map(|x| x as i32);
        let start_tok = info
            .get("proc_start_time")
            .and_then(Value::as_str)
            .unwrap_or("");
        if owned_process_matches(pid, start_tok) {
            let _ = terminate_process_tree(pid, true, pgid);
        }
    }

    // Wait for supervisor threads to complete their single finalization.
    let finish_deadline = Instant::now() + Duration::from_secs(2);
    for (_, _, rt) in &handles {
        if let Some(h) = rt {
            let rem = finish_deadline.saturating_duration_since(Instant::now());
            let _ = wait_done(&h.done, rem);
        }
    }

    // Finalize any active/stopping session that did not have a live supervisor finish it.
    let persisted_active: Vec<Value> = app
        .load_state()
        .ok()
        .and_then(|st| st.get("active_sessions").and_then(Value::as_array).cloned())
        .unwrap_or_default()
        .into_iter()
        .filter(|s| {
            matches!(
                s.get("status").and_then(Value::as_str),
                Some(SESSION_ACTIVE | SESSION_STOPPING)
            )
        })
        .collect();

    let empty_shots = HashSet::new();
    for s in persisted_active {
        let lid = s
            .get("launch_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        if lid.is_empty() || app.is_session_finalized_or_finalizing(&lid) {
            continue;
        }
        let pid = s.get("pid").and_then(Value::as_i64).unwrap_or(0) as i32;
        let pgid = s.get("pgid").and_then(Value::as_i64).map(|x| x as i32);
        let start_tok = s
            .get("proc_start_time")
            .and_then(Value::as_str)
            .unwrap_or("");
        if owned_process_matches(pid, start_tok) {
            let _ = terminate_process_tree(pid, true, pgid);
        }
        let gid = s
            .get("game_id")
            .or_else(|| s.get("stable_game_id"))
            .and_then(Value::as_str)
            .unwrap_or("");
        let gname = s.get("game").and_then(Value::as_str).unwrap_or("");
        let plat = s.get("platform").and_then(Value::as_str).unwrap_or("");
        let started = s
            .get("started")
            .or_else(|| s.get("start_time"))
            .and_then(Value::as_str)
            .unwrap_or("");
        let started_secs = started
            .parse::<jiff::Timestamp>()
            .map(|ts| ts.as_second())
            .unwrap_or_else(|_| jiff::Timestamp::now().as_second());
        let perf_profile = s
            .get("perf_profile")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_owned();
        let saved_fp = s
            .get("save_paths_fingerprint")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|v| !v.is_empty());
        let lease = PerfLease::new(perf_profile.clone(), !perf_profile.is_empty());
        let seconds = (jiff::Timestamp::now().as_second() - started_secs).max(0);
        finalize_session_once(FinalizeArgs {
            app,
            launch_id: &lid,
            game_id: gid,
            game_name: gname,
            platform: plat,
            started_at: started,
            outcome: SessionExitOutcome::shutdown("Server shutdown reaped active session."),
            seconds,
            lease: Some(&lease),
            shots_before: &empty_shots,
            save_paths_fingerprint: saved_fp,
            armed_launch: None,
        });
    }

    // Defensive cleanup of any stopping rows lacking a launch_id.
    let _ = app.transact_local_state(|st| {
        if let Some(arr) = st.get_mut("active_sessions").and_then(Value::as_array_mut) {
            arr.retain(|s| s.get("status").and_then(Value::as_str) != Some(SESSION_STOPPING));
        }
        Ok(())
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pause_tracker_accounts_for_paused_intervals_including_exit_while_paused() {
        let lid = "pause-unit-test-lid";
        pause_tracker_set_paused(lid, true);
        std::thread::sleep(Duration::from_millis(40));
        pause_tracker_set_paused(lid, false);
        pause_tracker_set_paused(lid, true);
        std::thread::sleep(Duration::from_millis(40));
        // Taking while still paused must include the open interval.
        let total = pause_tracker_take_duration(lid);
        assert!(
            total >= Duration::from_millis(60),
            "expected accumulated pause >= 60ms, got {total:?}"
        );
        // Second take returns zero (cleaned up).
        assert_eq!(pause_tracker_take_duration(lid), Duration::ZERO);
    }

    #[test]
    fn game_launch_env_drops_server_token_and_provider_secrets() {
        // RH-07: the spawn site hands the child `scrub_child_env()` output, never the
        // inherited launcher environment.
        let vars: Vec<(String, String)> = [
            ("PATH", "/usr/local/bin:/usr/bin"),
            ("HOME", "/home/gamer"),
            ("DISPLAY", ":0"),
            ("WAYLAND_DISPLAY", "wayland-0"),
            ("XDG_DATA_HOME", "/home/gamer/.local/share"),
            ("LANG", "en_US.UTF-8"),
            ("STEAM_COMPAT_DATA_PATH", "/home/gamer/.steam/compatdata/1"),
            ("OPENBOX_TOKEN", "server-token"),
            ("RETROACHIEVEMENTS_API_KEY", "ra-key"),
            ("IGDB_CLIENT_SECRET", "igdb-secret"),
            ("EMUMOVIES_PASSWORD", "emu-password"),
            ("SCREENSCRAPER_DEV_PASSWORD", "ss-dev-password"),
            ("STEAMGRIDDB_API_KEY", "sgdb-key"),
            ("GITHUB_TOKEN", "gh-token"),
            ("GAMEYFIN_PASSWORD", "gameyfin-password"),
            ("DISCORD_WEBHOOK_URL", "https://discord.example/hook"),
        ]
        .iter()
        .map(|(name, value)| ((*name).to_owned(), (*value).to_owned()))
        .collect();
        let mut cmd = Command::new("true");
        cmd.env_clear()
            .envs(openbox_platform::scrub_child_env(vars));
        let applied: Vec<(String, String)> = cmd
            .get_envs()
            .map(|(name, value)| {
                (
                    name.to_string_lossy().into_owned(),
                    value.unwrap_or_default().to_string_lossy().into_owned(),
                )
            })
            .collect();
        let name_of = |wanted: &str| applied.iter().any(|(name, _)| name == wanted);
        for kept in [
            "PATH",
            "HOME",
            "DISPLAY",
            "WAYLAND_DISPLAY",
            "XDG_DATA_HOME",
            "LANG",
            "STEAM_COMPAT_DATA_PATH",
        ] {
            assert!(name_of(kept), "{kept} must reach the launched game");
        }
        for dropped in [
            "OPENBOX_TOKEN",
            "RETROACHIEVEMENTS_API_KEY",
            "IGDB_CLIENT_SECRET",
            "EMUMOVIES_PASSWORD",
            "SCREENSCRAPER_DEV_PASSWORD",
            "STEAMGRIDDB_API_KEY",
            "GITHUB_TOKEN",
            "GAMEYFIN_PASSWORD",
            "DISCORD_WEBHOOK_URL",
        ] {
            assert!(
                !name_of(dropped),
                "{dropped} must not reach the launched game"
            );
        }
    }

    #[test]
    fn single_finalizer_claim_allows_only_one_owner_under_contention() {
        let tmp = tempfile::tempdir().unwrap();
        let app = AppState::new(
            Some(tmp.path().join("data")),
            tmp.path().to_path_buf(),
            Some("tok".into()),
        );
        let barrier = Arc::new(std::sync::Barrier::new(8));
        let mut handles = Vec::new();
        for _ in 0..8 {
            let a = Arc::clone(&app);
            let b = Arc::clone(&barrier);
            handles.push(std::thread::spawn(move || {
                b.wait();
                a.claim_session_finalizer("contended-launch-1")
            }));
        }
        let winners = handles
            .into_iter()
            .map(|h| h.join().unwrap())
            .filter(|&won| won)
            .count();
        assert_eq!(
            winners, 1,
            "exactly one thread may claim finalizer ownership"
        );
        app.mark_session_finalized("contended-launch-1");
        assert!(app.is_session_finalized("contended-launch-1"));
        assert!(!app.claim_session_finalizer("contended-launch-1"));
    }

    #[test]
    fn pending_launch_guard_releases_only_matching_launch_id() {
        let tmp = tempfile::tempdir().unwrap();
        let app = AppState::new(
            Some(tmp.path().join("data")),
            tmp.path().to_path_buf(),
            Some("tok".into()),
        );
        app.registry
            .lock()
            .pending_launches
            .insert("g-1".into(), json!({"launch_id": "other-launch"}));
        {
            let _guard = PendingLaunchGuard::new(&app, "g-1", "my-launch");
        }
        // Guard for `my-launch` must not evict `other-launch`.
        assert!(app.registry.lock().pending_launches.contains_key("g-1"));

        {
            let _guard = PendingLaunchGuard::new(&app, "g-1", "other-launch");
        }
        assert!(!app.registry.lock().pending_launches.contains_key("g-1"));
    }

    #[test]
    fn exit_outcomes_never_map_unreliable_or_missing_to_clean() {
        let clean = SessionExitOutcome::clean();
        assert!(clean.is_clean() && !clean.is_unreliable() && clean.reported_exit_code() == 0);

        let tracked = SessionExitOutcome::tracked_close();
        assert!(
            tracked.is_clean() && !tracked.is_unreliable() && tracked.reported_exit_code() == 0
        );

        let failed_zero_guard = SessionExitOutcome::failed(0);
        assert!(!failed_zero_guard.is_clean() && failed_zero_guard.reported_exit_code() == -1);

        let sig = SessionExitOutcome::signaled(Some(9));
        assert!(!sig.is_clean() && !sig.is_unreliable() && sig.reported_exit_code() == -9);

        let sig_none = SessionExitOutcome::signaled(None);
        assert!(!sig_none.is_clean() && sig_none.reported_exit_code() == -1);

        for unreliable in [
            SessionExitOutcome::not_observed("no proc"),
            SessionExitOutcome::timed_out("cap"),
            SessionExitOutcome::ambiguous("missing exit"),
            SessionExitOutcome::shutdown("bye"),
        ] {
            assert!(!unreliable.is_clean());
            assert!(unreliable.is_unreliable());
            assert_eq!(unreliable.reported_exit_code(), -1);
        }
    }

    #[test]
    fn owned_process_matches_rejects_empty_zero_and_mismatched_start_tokens() {
        let pid = std::process::id() as i32;
        let actual = process_start_token(pid).expect("current process has start token");
        assert!(owned_process_matches(pid, &actual));
        assert!(!owned_process_matches(pid, ""));
        assert!(!owned_process_matches(pid, "   "));
        assert!(!owned_process_matches(pid, "0"));
        assert!(!owned_process_matches(pid, "forged-different-token"));
        assert!(!owned_process_matches(0, &actual));
        assert!(!owned_process_matches(-1, &actual));
    }

    #[test]
    fn unobserved_exit_credits_zero_playtime() {
        let tmp = tempfile::tempdir().unwrap();
        let app = AppState::new(
            Some(tmp.path().join("data")),
            tmp.path().to_path_buf(),
            Some("tok".into()),
        );
        let mut st = openbox_core::default_state();
        st["games"].as_array_mut().unwrap().push(json!({
            "name": "Phantom Guard",
            "platform": "PC",
            "path": "/tmp/fake-game",
            "playtime_seconds": 500,
        }));
        app.store.save(&st).unwrap();
        let gid = app.load_state().unwrap()["games"][0]["game_id"]
            .as_str()
            .unwrap()
            .to_owned();
        let empty_shots = HashSet::new();
        finalize_session_once(FinalizeArgs {
            app: &app,
            launch_id: "unobs-lid-1",
            game_id: &gid,
            game_name: "Phantom Guard",
            platform: "PC",
            started_at: "2026-12-25T00:00:00Z",
            outcome: SessionExitOutcome::not_observed("no game started"),
            seconds: 45,
            lease: None,
            shots_before: &empty_shots,
            save_paths_fingerprint: None,
            armed_launch: None,
        });
        let after = app.load_state().unwrap();
        assert_eq!(
            after["games"][0]["playtime_seconds"],
            json!(500),
            "unobserved exit must not add phantom playtime"
        );
        assert_eq!(after["history"][0]["seconds"], json!(0));
        assert_eq!(after["history"][0]["exit_code"], json!(-1));
    }

    #[test]
    fn observed_subsecond_pc_exit_credits_one_second_and_emits_checkpoint_off() {
        let tmp = tempfile::tempdir().unwrap();
        let fake_exe = tmp.path().join("game.sh");
        std::fs::write(&fake_exe, "#!/bin/sh\nexit 0\n").unwrap();
        let app = AppState::new(
            Some(tmp.path().join("data")),
            tmp.path().to_path_buf(),
            Some("tok".into()),
        );
        let mut st = openbox_core::default_state();
        st["games"].as_array_mut().unwrap().push(json!({
            "name": "Fast PC Script",
            "platform": "PC",
            "path": fake_exe.to_string_lossy(),
            "launch": format!("{} arg1", fake_exe.to_string_lossy()),
            "playtime_seconds": 10,
        }));
        app.store.save(&st).unwrap();
        let gid = app.load_state().unwrap()["games"][0]["game_id"]
            .as_str()
            .unwrap()
            .to_owned();
        let empty_shots = HashSet::new();
        finalize_session_once(FinalizeArgs {
            app: &app,
            launch_id: "fast-pc-lid-1",
            game_id: &gid,
            game_name: "Fast PC Script",
            platform: "PC",
            started_at: "2026-12-25T00:00:00Z",
            outcome: SessionExitOutcome::clean(),
            seconds: 0,
            lease: None,
            shots_before: &empty_shots,
            save_paths_fingerprint: None,
            armed_launch: None,
        });
        let after = app.load_state().unwrap();
        assert_eq!(after["games"][0]["playtime_seconds"], json!(11));
        assert_eq!(after["history"][0]["seconds"], json!(1));
        let recap = app.sse.last_session_recap().expect("recap published");
        assert_eq!(recap["seconds"], json!(1));
        assert_eq!(recap["exit_kind"], json!("clean"));
        assert_eq!(recap["timed_out"], json!(false));
        assert_eq!(
            recap["checkpoint"],
            json!({
                "status": "off",
                "job_id": Value::Null,
                "snapshot_id": Value::Null,
                "capture_id": Value::Null,
                "reason": "custom-launch",
                "captured_at": Value::Null,
                "from_this_launch": false,
            })
        );
    }

    #[test]
    fn prepare_launch_game_path_extracts_flagged_archive() {
        use std::io::Write;
        let dir = tempfile::tempdir().unwrap();
        let archive = dir.path().join("game.zip");
        let file = std::fs::File::create(&archive).unwrap();
        let mut zip = zip::ZipWriter::new(file);
        let opts: zip::write::SimpleFileOptions = zip::write::SimpleFileOptions::default();
        zip.start_file("sub/zelda.sfc", opts).unwrap();
        zip.write_all(b"SNESROM").unwrap();
        zip.finish().unwrap();

        let data_dir = dir.path().join("data");
        let mut game = json!({
            "name": "Zelda",
            "path": archive.to_string_lossy(),
            "extract_archive": true,
            "archive_member": "sub/zelda.sfc",
        });
        prepare_launch_game_path(&mut game, &data_dir).unwrap();
        let extracted = Path::new(game["path"].as_str().unwrap());
        let expected_cache = data_dir.join("cache").join("archives");
        let expected_cache = std::fs::canonicalize(&expected_cache).unwrap_or(expected_cache);
        let extracted_canon =
            std::fs::canonicalize(extracted).unwrap_or_else(|_| extracted.to_path_buf());
        assert!(
            extracted_canon.starts_with(&expected_cache),
            "expected {} to start with {}",
            extracted_canon.display(),
            expected_cache.display()
        );
        assert_eq!(std::fs::read(extracted).unwrap(), b"SNESROM");

        let mut plain = json!({"name": "Plain", "path": "/no/such/file.sfc"});
        prepare_launch_game_path(&mut plain, &data_dir).unwrap();
        assert_eq!(plain["path"], json!("/no/such/file.sfc"));
    }
}
