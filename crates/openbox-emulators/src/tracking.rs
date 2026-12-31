//! Per-game process tracking modes, opener/detached-client detection, bounded discovery
//! and empty-grace supervision, and optional store-client closing.
//! Mirrors and extends `pkg/parity/parity_tracking.py`.

use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus};
use std::sync::Arc;
use std::time::{Duration, Instant};

use openbox_platform::{
    ProcessIdentity, expand_user, find_identities_by_name, find_identities_in_folder,
    find_pids_by_name, process_identity, process_identity_alive, resolve_non_strict,
    spawn_detached_pid, terminate_process, which,
};
use openbox_runtime::SessionExitOutcome;
use parking_lot::{Condvar, Mutex};
use serde_json::Value;

pub const TRACKING_MODES: &[&str] = &[
    "default",
    "process",
    "original_process",
    "folder",
    "process_name",
];

/// Default bounded window to first observe a newly spawned game after an opener/wrapper exits.
pub const DEFAULT_DISCOVERY_TIMEOUT: Duration = Duration::from_secs(30);
/// Minimum empty-grace window after observed tracked processes disappear before confirming close.
pub const MIN_EMPTY_GRACE: Duration = Duration::from_secs(5);

const KNOWN_OPENERS: &[&str] = &[
    "xdg-open",
    "open",
    "kde-open",
    "kde-open5",
    "gnome-open",
    "explorer",
    "explorer.exe",
];

const DETACHED_STORE_CLIENTS: &[&str] = &["steam", "steam.exe", "heroic", "heroic.exe", "lutris"];

/// Wrappers a launch is prefixed with (`wrap_launch_command` adds MangoHud inside
/// Gamescope). They are peeled off before the real executable is inspected.
const LAUNCH_WRAPPERS: &[&str] = &["mangohud", "gamemoderun"];

const DETACHED_STORE_FLATPAKS: &[&str] = &[
    "com.valvesoftware.Steam",
    "com.heroicgameslauncher.hgl",
    "net.lutris.Lutris",
];

const LAUNCHER_URI_SCHEMES: &[&str] = &[
    "steam://",
    "heroic://",
    "lutris:",
    "com.epicgames.launcher://",
    "goggalaxy://",
    "uplay://",
    "origin://",
    "origin2://",
    "battlenet://",
    "ea://",
    "playnite://",
    "epicgames://",
    "xbox://",
];

#[derive(Debug, Clone)]
pub struct TrackingConfig {
    pub mode: String,
    pub delay: u64,
    pub frequency: f64,
    pub process_name: String,
}

/// Configurable bounds for process tracking supervision.
/// Production launches use [`TrackingPolicy::for_config`]; tests can supply tight
/// deterministic bounds synchronized with barriers rather than multi-second sleeps.
#[derive(Debug, Clone)]
pub struct TrackingPolicy {
    /// Maximum non-paused wait after the launcher/opener exits to observe the first game process.
    pub discovery_timeout: Duration,
    /// Non-paused grace period after all observed game processes vanish before confirming close.
    pub empty_grace: Duration,
    /// Optional ceiling for active tracking after the launcher exited. `None` allows
    /// indefinitely long-running games once a real game process has been observed.
    pub max_tracking_duration: Option<Duration>,
    /// Optional poll interval override (defaults to `config.frequency`).
    pub poll_interval_override: Option<Duration>,
    /// Optional initial delay override (defaults to `config.delay`).
    pub delay_override: Option<Duration>,
}

impl TrackingPolicy {
    pub fn for_config(config: &TrackingConfig) -> Self {
        let delay_secs = config.delay;
        let empty_secs = delay_secs.max(MIN_EMPTY_GRACE.as_secs());
        let discovery_secs = delay_secs.max(DEFAULT_DISCOVERY_TIMEOUT.as_secs());
        Self {
            discovery_timeout: Duration::from_secs(discovery_secs),
            empty_grace: Duration::from_secs(empty_secs),
            max_tracking_duration: None,
            poll_interval_override: None,
            delay_override: None,
        }
    }

    pub fn poll_interval(&self, config: &TrackingConfig) -> Duration {
        if let Some(ov) = self.poll_interval_override {
            return ov.max(Duration::from_millis(5));
        }
        Duration::from_secs_f64(config.frequency.clamp(0.5, 60.0))
    }

    pub fn initial_delay(&self, config: &TrackingConfig) -> Duration {
        self.delay_override
            .unwrap_or_else(|| Duration::from_secs(config.delay))
    }
}

#[derive(Debug, Default)]
struct WaitControlState {
    stop_requested: bool,
    force_kill_requested: bool,
    shutdown_requested: bool,
    paused: bool,
}

/// Cooperative wakeup and cancellation control shared between the session supervisor,
/// `control_game_session`, and server shutdown.
#[derive(Debug, Default)]
pub struct WaitControl {
    state: Mutex<WaitControlState>,
    cv: Condvar,
}

impl WaitControl {
    pub fn new() -> Arc<Self> {
        Arc::new(Self::default())
    }

    pub fn set_paused(&self, paused: bool) {
        let mut st = self.state.lock();
        st.paused = paused;
        self.cv.notify_all();
    }

    pub fn is_paused(&self) -> bool {
        self.state.lock().paused
    }

    pub fn request_stop(&self, force: bool) {
        let mut st = self.state.lock();
        st.stop_requested = true;
        if force {
            st.force_kill_requested = true;
        }
        self.cv.notify_all();
    }

    pub fn request_shutdown(&self) {
        let mut st = self.state.lock();
        st.shutdown_requested = true;
        st.stop_requested = true;
        self.cv.notify_all();
    }

    pub fn is_stop_requested(&self) -> bool {
        self.state.lock().stop_requested
    }

    pub fn is_force_kill_requested(&self) -> bool {
        self.state.lock().force_kill_requested
    }

    pub fn is_shutdown(&self) -> bool {
        self.state.lock().shutdown_requested
    }

    /// Sleep up to `dur`, waking immediately if stop or shutdown is requested.
    /// Returns `true` if interrupted by stop/shutdown.
    pub fn sleep_interruptible(&self, dur: Duration) -> bool {
        if dur.is_zero() {
            let st = self.state.lock();
            return st.shutdown_requested || st.stop_requested;
        }
        let mut st = self.state.lock();
        if st.shutdown_requested || st.stop_requested {
            return true;
        }
        let _ = self.cv.wait_for(&mut st, dur);
        st.shutdown_requested || st.stop_requested
    }
}

#[derive(Debug, Clone)]
pub enum EffectiveTrackingMode {
    DirectChild,
    OriginalProcess,
    Folder {
        folders: Vec<PathBuf>,
        opener_launch: bool,
    },
    ProcessName {
        pattern: String,
    },
}

/// Baseline captured *before* spawning the child process so pre-existing processes
/// cannot be mistaken for the newly launched game.
#[derive(Debug, Clone)]
pub struct PreLaunchBaseline {
    pub config: TrackingConfig,
    pub policy: TrackingPolicy,
    pub effective_mode: EffectiveTrackingMode,
    pub pre_existing: HashSet<ProcessIdentity>,
    pub child_in_watched_folder: bool,
}

impl PreLaunchBaseline {
    pub fn uses_process_name_matching(&self) -> bool {
        matches!(
            self.effective_mode,
            EffectiveTrackingMode::ProcessName { .. }
        )
    }

    pub fn is_opener_launch(&self) -> bool {
        matches!(
            self.effective_mode,
            EffectiveTrackingMode::Folder {
                opener_launch: true,
                ..
            }
        )
    }
}

/// Per-game tracking field, falling back to the global setting.
///
/// `Value::get(...).or_else(|| settings.get(...))` only falls back when the key
/// is *absent*.  A per-game form left blank stores `null` or `""`, so the old
/// code never reached the global setting and silently reset every such game to
/// delay 0 / frequency 2 (PP-194).
fn tracking_number<'a>(game: &'a Value, settings: &'a Value, key: &str) -> Option<&'a Value> {
    let blank = |v: &Value| match v {
        Value::Null => true,
        Value::String(s) => s.trim().is_empty(),
        _ => false,
    };
    game.get(key)
        .filter(|v| !blank(v))
        .or_else(|| settings.get(key).filter(|v| !blank(v)))
}

pub fn resolve_mode(game: &Value, settings: &Value) -> TrackingConfig {
    let raw_mode = game
        .get("tracking_mode")
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())
        .or_else(|| settings.get("tracking_mode").and_then(Value::as_str))
        .unwrap_or("default")
        .trim()
        .to_ascii_lowercase();
    let mode = if TRACKING_MODES.contains(&raw_mode.as_str()) {
        raw_mode
    } else {
        "default".to_owned()
    };
    let delay = tracking_number(game, settings, "tracking_delay")
        .and_then(|v| v.as_i64())
        .unwrap_or(0)
        .clamp(0, 600) as u64;
    let frequency = tracking_number(game, settings, "tracking_frequency")
        .and_then(|v| v.as_f64())
        .unwrap_or(2.0)
        .clamp(0.5, 60.0);
    let process_name = game
        .get("tracking_process_name")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_owned();
    TrackingConfig {
        mode,
        delay,
        frequency,
        process_name,
    }
}

fn executable_name(arg: &str) -> String {
    Path::new(arg)
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("")
        .to_ascii_lowercase()
}

/// Unwrap outer `gamescope ... --` and `mangohud` / `gamemoderun` wrappers when
/// inspecting the launched command.
///
/// With MangoHud on, `wrap_launch_command` produces
/// `gamescope … -- mangohud steam …`. Stripping only the Gamescope layer left
/// `mangohud` as the executable, so `is_opener_or_detached_launch` no longer
/// recognized Steam/Heroic/Lutris/`xdg-open` and the session was tracked against
/// the short-lived wrapper instead of the game (RH-132).
pub fn effective_command(args: &[String]) -> &[String] {
    let mut rest = args;
    loop {
        let Some(first) = rest.first() else {
            return rest;
        };
        let exe = executable_name(first);
        if exe == "gamescope" {
            match rest.iter().position(|a| a == "--") {
                Some(sep) if sep + 1 < rest.len() => {
                    rest = &rest[sep + 1..];
                    continue;
                }
                _ => return rest,
            }
        }
        if LAUNCH_WRAPPERS.contains(&exe.as_str()) {
            // Drop the wrapper and its own flags (`mangohud --dlsym cmd`).
            let mut next = &rest[1..];
            while next.first().is_some_and(|a| a.starts_with('-')) {
                next = &next[1..];
            }
            if next.is_empty() {
                return rest;
            }
            rest = next;
            continue;
        }
        return rest;
    }
}

/// True when `args` invokes a known URI opener (`xdg-open`, `open`, `cmd /c start`,
/// `steam://`, `heroic://`, etc.) or detached storefront client whose direct child exits
/// before the real game closes.
pub fn is_opener_or_detached_launch(args: &[String]) -> bool {
    let cmd = effective_command(args);
    let Some(first) = cmd.first() else {
        return false;
    };
    let exe = Path::new(first)
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or(first.as_str())
        .to_ascii_lowercase();

    if KNOWN_OPENERS.contains(&exe.as_str()) {
        return true;
    }
    if DETACHED_STORE_CLIENTS.contains(&exe.as_str()) {
        return true;
    }
    if exe == "gio"
        && cmd
            .get(1)
            .is_some_and(|a| a.trim().eq_ignore_ascii_case("open"))
    {
        return true;
    }
    if matches!(exe.as_str(), "cmd" | "cmd.exe") {
        let mut saw_exec_flag = false;
        for arg in cmd.iter().skip(1) {
            let low = arg.trim().to_ascii_lowercase();
            if low == "/c" || low == "/k" {
                saw_exec_flag = true;
                continue;
            }
            if saw_exec_flag && (low == "start" || low.starts_with("start ")) {
                return true;
            }
        }
    }
    if exe == "flatpak"
        && cmd.get(1).is_some_and(|a| a.trim() == "run")
        && cmd
            .iter()
            .skip(2)
            .any(|a| DETACHED_STORE_FLATPAKS.contains(&a.trim()))
    {
        return true;
    }
    for arg in cmd {
        let low = arg.trim().to_ascii_lowercase();
        if LAUNCHER_URI_SCHEMES
            .iter()
            .any(|scheme| low.starts_with(scheme))
        {
            return true;
        }
    }
    false
}

fn is_unsafe_watch_dir(path: &Path) -> bool {
    let resolved = resolve_non_strict(&expand_user(path));
    if resolved.parent().is_none() {
        return true;
    }
    let s = resolved.to_string_lossy();
    let trimmed = s.trim_end_matches(['/', '\\']).to_ascii_lowercase();
    matches!(
        trimmed.as_str(),
        "" | "/"
            | "/bin"
            | "/sbin"
            | "/usr"
            | "/usr/bin"
            | "/usr/sbin"
            | "/usr/local"
            | "/usr/local/bin"
            | "/tmp"
            | "/var"
            | "c:\\windows"
            | "c:\\windows\\system32"
    )
}

/// Resolve the directories to scan for folder-based tracking.
/// For opener/detached launches, ONLY the game's actual `install_dir` is eligible —
/// never the opener's directory (e.g. `/usr/bin`).
pub fn resolve_tracking_folders(game: &Value, opener_launch: bool) -> Vec<PathBuf> {
    let mut out = Vec::new();
    let install_dir = game
        .get("install_dir")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("");
    if !install_dir.is_empty() {
        let p = resolve_non_strict(&expand_user(Path::new(install_dir)));
        if p.is_dir() && !is_unsafe_watch_dir(&p) {
            out.push(p);
        }
    }
    if opener_launch || !out.is_empty() {
        return out;
    }
    let game_path = game
        .get("path")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("");
    if !game_path.is_empty() {
        let expanded = expand_user(Path::new(game_path));
        let candidate = if expanded.is_dir() {
            Some(expanded)
        } else {
            expanded.parent().map(Path::to_path_buf)
        };
        if let Some(dir) = candidate {
            let resolved = resolve_non_strict(&dir);
            if resolved.is_dir() && !is_unsafe_watch_dir(&resolved) {
                out.push(resolved);
            }
        }
    }
    out
}

fn path_inside_any(candidate: &Path, folders: &[PathBuf]) -> bool {
    let resolved = resolve_non_strict(&expand_user(candidate));
    folders
        .iter()
        .any(|dir| resolved == *dir || resolved.starts_with(dir))
}

fn game_path_stem(game: &Value) -> String {
    let path = game
        .get("path")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    Path::new(path)
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .trim()
        .to_owned()
}

/// Prepare the effective tracking mode and pre-launch process baseline BEFORE spawning
/// the child process so pre-existing processes are excluded from matching.
pub fn prepare_tracking(
    game: &Value,
    settings: &Value,
    launch_args: &[String],
    launch_cwd: &str,
    policy_override: Option<TrackingPolicy>,
) -> PreLaunchBaseline {
    let config = resolve_mode(game, settings);
    let policy = policy_override.unwrap_or_else(|| TrackingPolicy::for_config(&config));
    let is_opener = is_opener_or_detached_launch(launch_args);
    let opener_launch = matches!(config.mode.as_str(), "default" | "process") && is_opener;

    let effective_mode = if opener_launch {
        EffectiveTrackingMode::Folder {
            folders: resolve_tracking_folders(game, true),
            opener_launch: true,
        }
    } else {
        match config.mode.as_str() {
            "original_process" => EffectiveTrackingMode::OriginalProcess,
            "folder" => EffectiveTrackingMode::Folder {
                folders: resolve_tracking_folders(game, is_opener),
                opener_launch: is_opener,
            },
            "process_name" => {
                let pattern = if !config.process_name.is_empty() {
                    config.process_name.clone()
                } else {
                    game_path_stem(game)
                };
                if pattern.chars().count() < 3 {
                    EffectiveTrackingMode::DirectChild
                } else {
                    EffectiveTrackingMode::ProcessName { pattern }
                }
            }
            _ => EffectiveTrackingMode::DirectChild,
        }
    };

    let mut pre_existing = HashSet::new();
    let mut child_in_watched_folder = false;
    match &effective_mode {
        EffectiveTrackingMode::Folder {
            folders,
            opener_launch,
        } => {
            for dir in folders {
                pre_existing.extend(find_identities_in_folder(dir));
            }
            if !opener_launch && !folders.is_empty() {
                let cmd = effective_command(launch_args);
                let exe_in = cmd
                    .first()
                    .is_some_and(|e| path_inside_any(Path::new(e), folders));
                let cwd_in =
                    !launch_cwd.is_empty() && path_inside_any(Path::new(launch_cwd), folders);
                child_in_watched_folder = exe_in || cwd_in;
            }
        }
        EffectiveTrackingMode::ProcessName { pattern } => {
            pre_existing.extend(find_identities_by_name(pattern));
        }
        EffectiveTrackingMode::DirectChild | EffectiveTrackingMode::OriginalProcess => {}
    }

    PreLaunchBaseline {
        config,
        policy,
        effective_mode,
        pre_existing,
        child_in_watched_folder,
    }
}

/// Convert an OS `ExitStatus` into a truthful `SessionExitOutcome`.
/// Never maps signal termination or a missing exit code to a clean exit.
pub fn classify_exit_status(status: ExitStatus) -> SessionExitOutcome {
    if let Some(code) = status.code() {
        return if code == 0 {
            SessionExitOutcome::clean()
        } else {
            SessionExitOutcome::failed(code)
        };
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::ExitStatusExt;
        if let Some(sig) = status.signal() {
            return SessionExitOutcome::signaled(Some(sig));
        }
    }
    SessionExitOutcome::ambiguous("Child exited without a reported exit code or signal.")
}

/// How long a supervisor waits for its own child to exit after a shutdown signal.
const SHUTDOWN_REAP_GRACE: Duration = Duration::from_secs(2);

/// Reap `child` on shutdown instead of returning with the handle still open.
///
/// Dropping a `std::process::Child` never reaps on Unix, so leaving on
/// `control.is_shutdown()` without waiting left a zombie for the remaining life of
/// the launcher (RH-134). `reap_sessions_for_shutdown` has already sent SIGTERM
/// (and escalates to SIGKILL), so this only waits out a short grace.
fn reap_child_after_shutdown(child: &mut Child) {
    let deadline = Instant::now() + SHUTDOWN_REAP_GRACE;
    loop {
        match child.try_wait() {
            Ok(Some(_)) | Err(_) => return,
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return;
                }
                std::thread::sleep(Duration::from_millis(20));
            }
        }
    }
}

/// Supervise `child` according to `baseline` until the real game session closes,
/// times out, becomes ambiguous, or server shutdown interrupts tracking.
pub fn wait_for_session_exit(
    child: &mut Child,
    child_start_token: &str,
    baseline: &PreLaunchBaseline,
    control: &WaitControl,
) -> SessionExitOutcome {
    let poll_interval = baseline.policy.poll_interval(&baseline.config);
    let initial_delay = baseline.policy.initial_delay(&baseline.config);
    let child_pid = child.id() as i32;
    let child_identity = if !child_start_token.is_empty() && child_start_token != "0" {
        Some(ProcessIdentity {
            pid: child_pid,
            start_token: child_start_token.to_owned(),
        })
    } else {
        process_identity(child_pid)
    };

    match &baseline.effective_mode {
        EffectiveTrackingMode::DirectChild => {
            if !initial_delay.is_zero() {
                let _ = control.sleep_interruptible(initial_delay);
            }
            // Blocking `child.wait()` ignored shutdown: a child that resisted
            // SIGTERM, or was detached from the signalled process group, held the
            // supervisor thread past the shutdown deadline. Poll it instead and
            // reap before returning (RH-134).
            loop {
                match child.try_wait() {
                    Ok(Some(status)) => {
                        return if control.is_shutdown() {
                            SessionExitOutcome::shutdown("Session ended during server shutdown.")
                        } else {
                            classify_exit_status(status)
                        };
                    }
                    Ok(None) => {
                        if control.is_shutdown() {
                            reap_child_after_shutdown(child);
                            return SessionExitOutcome::shutdown(
                                "Session ended during server shutdown.",
                            );
                        }
                        let _ = control.sleep_interruptible(poll_interval);
                    }
                    Err(err) => {
                        return SessionExitOutcome::ambiguous(format!(
                            "Failed waiting for child process: {err}"
                        ));
                    }
                }
            }
        }
        EffectiveTrackingMode::OriginalProcess => {
            if !initial_delay.is_zero() {
                let _ = control.sleep_interruptible(initial_delay);
            }
            loop {
                match child.try_wait() {
                    Ok(Some(status)) => {
                        return if control.is_shutdown() {
                            SessionExitOutcome::shutdown("Session ended during server shutdown.")
                        } else {
                            classify_exit_status(status)
                        };
                    }
                    Ok(None) => {
                        if control.is_shutdown() {
                            // Reap the child the shutdown signal just asked to exit;
                            // returning here used to leave it unreaped (RH-134).
                            reap_child_after_shutdown(child);
                            return SessionExitOutcome::shutdown(
                                "Session ended during server shutdown.",
                            );
                        }
                        let _ = control.sleep_interruptible(poll_interval);
                    }
                    Err(err) => {
                        return SessionExitOutcome::ambiguous(format!(
                            "Failed polling child process: {err}"
                        ));
                    }
                }
            }
        }
        EffectiveTrackingMode::Folder {
            folders,
            opener_launch,
        } => {
            if folders.is_empty() {
                let _ = child.wait();
                return if control.is_shutdown() {
                    SessionExitOutcome::shutdown("Session ended during server shutdown.")
                } else if *opener_launch {
                    SessionExitOutcome::ambiguous(
                        "Opener launch has no game install directory to track; could not confirm game exit.",
                    )
                } else {
                    SessionExitOutcome::ambiguous(
                        "Folder tracking has no valid directory to monitor.",
                    )
                };
            }
            wait_polling_mode(
                child,
                child_pid,
                child_identity.as_ref(),
                baseline,
                control,
                *opener_launch,
                false,
                || {
                    let mut found = Vec::new();
                    for dir in folders {
                        found.extend(find_identities_in_folder(dir));
                    }
                    found
                },
            )
        }
        EffectiveTrackingMode::ProcessName { pattern } => wait_polling_mode(
            child,
            child_pid,
            child_identity.as_ref(),
            baseline,
            control,
            false,
            true,
            || find_identities_by_name(pattern),
        ),
    }
}

#[allow(clippy::too_many_arguments)]
fn wait_polling_mode<F>(
    child: &mut Child,
    child_pid: i32,
    child_identity: Option<&ProcessIdentity>,
    baseline: &PreLaunchBaseline,
    control: &WaitControl,
    opener_launch: bool,
    by_process_name: bool,
    mut scan: F,
) -> SessionExitOutcome
where
    F: FnMut() -> Vec<ProcessIdentity>,
{
    let poll_interval = baseline.policy.poll_interval(&baseline.config);
    let initial_delay = baseline.policy.initial_delay(&baseline.config);
    if !initial_delay.is_zero() {
        let _ = control.sleep_interruptible(initial_delay);
    }

    let self_pid = std::process::id() as i32;
    let mut child_outcome: Option<SessionExitOutcome> = None;
    let mut tracked: HashSet<ProcessIdentity> = HashSet::new();
    let mut observed_other_game = false;
    let mut observed_child_as_game = false;
    let mut discovery_elapsed: Option<Duration> = None;
    let mut empty_elapsed: Option<Duration> = None;
    let mut active_tracking_elapsed = Duration::ZERO;
    let mut last_tick = Instant::now();

    loop {
        let now = Instant::now();
        let dt = now.saturating_duration_since(last_tick);
        last_tick = now;
        let effective_dt = if control.is_paused() {
            Duration::ZERO
        } else {
            dt
        };

        if control.is_shutdown() {
            let _ = child.try_wait();
            return SessionExitOutcome::shutdown("Server shutdown interrupted session tracking.");
        }

        if child_outcome.is_none() {
            match child.try_wait() {
                Ok(Some(status)) => {
                    child_outcome = Some(classify_exit_status(status));
                }
                Ok(None) => {}
                Err(err) => {
                    child_outcome = Some(SessionExitOutcome::ambiguous(format!(
                        "Failed to poll launched process: {err}"
                    )));
                }
            }
        }

        // Scan for newly observed game processes, rejecting pre-existing processes and self.
        for id in scan() {
            if id.pid == self_pid || baseline.pre_existing.contains(&id) {
                continue;
            }
            let is_direct_child =
                id.pid == child_pid && child_identity.is_none_or(|cid| cid == &id);
            if opener_launch && is_direct_child {
                continue;
            }
            if is_direct_child && child_outcome.is_some() {
                continue;
            }
            if is_direct_child {
                observed_child_as_game = true;
            } else {
                observed_other_game = true;
            }
            tracked.insert(id);
        }

        // Prune dead or PID-reused identities (verified via PID + start token).
        tracked.retain(|id| {
            let is_direct_child = id.pid == child_pid && child_identity.is_none_or(|cid| cid == id);
            if opener_launch && is_direct_child {
                return false;
            }
            if child_outcome.is_some() && is_direct_child {
                return false;
            }
            process_identity_alive(id)
        });

        if !tracked.is_empty() {
            // A real game process is actively running: disarm discovery timeout & reset empty grace.
            empty_elapsed = None;
            discovery_elapsed = None;

            if child_outcome.is_some() {
                active_tracking_elapsed += effective_dt;
                if let Some(max_dur) = baseline.policy.max_tracking_duration
                    && active_tracking_elapsed >= max_dur
                {
                    return SessionExitOutcome::timed_out(
                        "Bounded tracking duration elapsed before tracked process closed.",
                    );
                }
                if control.is_stop_requested() {
                    if by_process_name {
                        return SessionExitOutcome::ambiguous(
                            "Tracking stopped by user; process matched by name was not terminated.",
                        );
                    }
                    if control.is_force_kill_requested() {
                        return SessionExitOutcome::ambiguous(
                            "Force close requested after launcher exited; detached game exit was not confirmed.",
                        );
                    }
                }
            }
        } else if observed_other_game {
            if child_outcome.is_some() {
                let elapsed = match empty_elapsed {
                    None => Duration::ZERO,
                    Some(prev) => prev + effective_dt,
                };
                empty_elapsed = Some(elapsed);
                if elapsed >= baseline.policy.empty_grace {
                    return SessionExitOutcome::tracked_close();
                }
            } else {
                empty_elapsed = None;
            }
        } else if let Some(ref direct_outcome) = child_outcome {
            if !opener_launch && (observed_child_as_game || baseline.child_in_watched_folder) {
                // Direct child lived in the watched folder: still wait empty_grace in case
                // it handed off to a detached game binary before exiting.
                let elapsed = match empty_elapsed {
                    None => Duration::ZERO,
                    Some(prev) => prev + effective_dt,
                };
                empty_elapsed = Some(elapsed);
                if elapsed >= baseline.policy.empty_grace {
                    return direct_outcome.clone();
                }
            } else {
                // Launcher/opener exited and no game process has been observed yet.
                if control.is_stop_requested() {
                    return SessionExitOutcome::ambiguous(
                        "Session tracking stopped before a game process was observed.",
                    );
                }
                let elapsed = match discovery_elapsed {
                    None => Duration::ZERO,
                    Some(prev) => prev + effective_dt,
                };
                discovery_elapsed = Some(elapsed);
                if elapsed >= baseline.policy.discovery_timeout {
                    return SessionExitOutcome::not_observed(
                        "Launcher exited without observing a game process before discovery timeout.",
                    );
                }
            }
        }

        let _ = control.sleep_interruptible(poll_interval);
    }
}

pub fn close_store_client(game: &Value, settings: &Value) {
    if !settings
        .get("auto_close_store_clients")
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        return;
    }
    let source = game
        .get("source")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let pair = match source {
        "Steam" => Some(("steam", "com.valvesoftware.Steam")),
        "Epic" | "GOG" | "Amazon" => Some(("heroic", "com.heroicgameslauncher.hgl")),
        "Lutris" => Some(("lutris", "net.lutris.Lutris")),
        _ => None,
    };
    let Some((binary, flatpak_id)) = pair else {
        return;
    };
    if let Some(bin) = which(binary) {
        if binary == "steam" {
            // Steam CLI is the only store client that understands `-shutdown`.
            // Heroic and Lutris have no such flag: passing it made them treat the
            // argument as a new launch instead of closing (RH-133).
            let mut cmd = Command::new(bin);
            cmd.arg("-shutdown");
            // Reaped by a helper thread, so the launcher keeps no zombie (RH-133).
            let _ = spawn_detached_pid(cmd);
        } else {
            // Their supported way to quit is a graceful signal, the same one the
            // session path uses for a user-requested close.
            for pid in find_pids_by_name(binary) {
                let _ = terminate_process(pid, false);
            }
        }
    } else if let Some(fp) = which("flatpak") {
        let mut cmd = Command::new(fp);
        cmd.args(["kill", flatpak_id]);
        let _ = spawn_detached_pid(cmd);
    }
}
