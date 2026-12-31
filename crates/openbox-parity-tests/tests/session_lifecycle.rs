//! Real-process, real-server end-to-end integration tests for Work Package A (A1–A4):
//! - A1: Controlled test executable fixture (argv capture, known save, armed-only state, early-exiting wrapper)
//! - A2: Tracking modes (`default`, `process`, `original_process`, `folder`, `process_name`), URI openers,
//!   pre-existing process rejection, PID-reuse rejection, bounded discovery vs long-running game,
//!   empty grace, never killing unrelated processes found by name, pause accounting
//! - A3: Start/finish ordering, immediate exit, double-launch conflict, start-write failure rollback,
//!   signal termination (never mapped to 0), single-finalizer ownership across supervisor/reattach/shutdown,
//!   reordered/deleted library attribution, simultaneous games, restart, AppState post-session hook
//! - A4: Privacy parity (`track_session_history`, `session_recap_enabled`), cached recap invalidation,
//!   explicit save protection preserved when history off, deduplication by `launch_id`,
//!   never serving a previous game's recap for a newer stop.

use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use axum::body::Body;
use http::{Method, Request, header};
use http_body_util::BodyExt;
use openbox_emulators::tracking::{TrackingPolicy, is_opener_or_detached_launch};
use openbox_emulators::{
    LaunchOptions, control_game_session, reap_sessions_for_shutdown, reconcile_sessions_on_startup,
    spawn_reattached_session_watcher, start_game, start_game_with_extra_args,
    start_game_with_options,
};
use openbox_http::{HttpState, bind_loopback, build_router, serve};
use openbox_platform::{process_identity, process_identity_alive};
use openbox_runtime::{
    AppState, PostSessionEvent, SessionEventParams, SessionExitKind, SseMessage,
};
use serde_json::{Value, json};
use tempfile::TempDir;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;
use tower::ServiceExt;

const CONTROLLED_GAME_BIN: &str = env!("CARGO_BIN_EXE_controlled_game");

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap()
        .to_path_buf()
}

fn copy_controlled_bin(dest: &Path) -> PathBuf {
    if let Some(parent) = dest.parent() {
        fs::create_dir_all(parent).unwrap();
    }
    #[cfg(windows)]
    let dest = if dest.extension().is_none() {
        dest.with_extension("exe")
    } else {
        dest.to_path_buf()
    };
    #[cfg(not(windows))]
    let dest = dest.to_path_buf();

    // On Linux, prefer hard-linking (no writable FD opened on the target inode, avoiding ETXTBSY
    // under parallel test `fork()`/`execve()`). On macOS, hard links share one XNU vnode whose
    // cached path aliases across parallel tests in `proc_pidpath()`, so always copy to a distinct
    // inode off Linux.
    #[cfg(target_os = "linux")]
    if fs::hard_link(CONTROLLED_GAME_BIN, &dest).is_ok() {
        return dest;
    }
    let tmp = dest.with_extension(format!(
        "copy.{}.tmp",
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0)
    ));
    fs::copy(CONTROLLED_GAME_BIN, &tmp).expect("copy controlled_game binary");
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(&tmp, fs::Permissions::from_mode(0o755)).unwrap();
    }
    fs::rename(&tmp, &dest).expect("rename controlled_game binary into place");
    dest
}

/// Spawn a child command with bounded retry on Linux `ETXTBSY` (errno 26), which can occur
/// momentarily when another parallel test thread is copying an executable while `fork()` runs.
fn spawn_retry_etxtbsy(cmd: &mut Command) -> Child {
    for attempt in 0..25 {
        match cmd.spawn() {
            Ok(child) => return child,
            Err(err)
                if (err.kind() == std::io::ErrorKind::ExecutableFileBusy
                    || err.raw_os_error() == Some(26))
                    && attempt < 24 =>
            {
                std::thread::sleep(Duration::from_millis(10));
            }
            Err(err) => panic!("failed to spawn controlled_game: {err}"),
        }
    }
    unreachable!()
}

fn is_etxtbsy_api_error(err: &openbox_core::ApiError) -> bool {
    err.message.contains("Text file busy") || err.message.contains("os error 26")
}

fn start_game_retry(
    app: &Arc<AppState>,
    index: usize,
    gid: &str,
) -> Result<Value, openbox_core::ApiError> {
    for attempt in 0..25 {
        match start_game(app, index, gid) {
            Ok(v) => return Ok(v),
            Err(err) if is_etxtbsy_api_error(&err) && attempt < 24 => {
                std::thread::sleep(Duration::from_millis(10));
            }
            Err(err) => return Err(err),
        }
    }
    unreachable!()
}

fn start_game_with_extra_args_retry(
    app: &Arc<AppState>,
    index: usize,
    gid: &str,
    extra_args: &[String],
) -> Result<Value, openbox_core::ApiError> {
    for attempt in 0..25 {
        match start_game_with_extra_args(app, index, gid, extra_args) {
            Ok(v) => return Ok(v),
            Err(err) if is_etxtbsy_api_error(&err) && attempt < 24 => {
                std::thread::sleep(Duration::from_millis(10));
            }
            Err(err) => return Err(err),
        }
    }
    unreachable!()
}

fn start_game_with_options_retry(
    app: &Arc<AppState>,
    index: usize,
    gid: &str,
    options: LaunchOptions,
) -> Result<Value, openbox_core::ApiError> {
    for attempt in 0..25 {
        match start_game_with_options(app, index, gid, options.clone()) {
            Ok(v) => return Ok(v),
            Err(err) if is_etxtbsy_api_error(&err) && attempt < 24 => {
                std::thread::sleep(Duration::from_millis(10));
            }
            Err(err) => return Err(err),
        }
    }
    unreachable!()
}

fn wait_for_file(path: &Path, timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if path.exists() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    path.exists()
}

fn wait_until<F: FnMut() -> bool>(mut pred: F, timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if pred() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(15));
    }
    pred()
}

fn touch_signal(path: &Path) {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).unwrap();
    }
    let tmp = path.with_extension("sig.tmp");
    fs::write(&tmp, b"go").unwrap();
    fs::rename(&tmp, path).unwrap();
}

fn shell_quote(path: &Path) -> String {
    openbox_platform::join_command(&[path.to_string_lossy().into_owned()])
}

fn fast_tracking_policy(
    discovery_ms: u64,
    empty_grace_ms: u64,
    max_tracking_ms: Option<u64>,
) -> TrackingPolicy {
    TrackingPolicy {
        discovery_timeout: Duration::from_millis(discovery_ms),
        empty_grace: Duration::from_millis(empty_grace_ms),
        max_tracking_duration: max_tracking_ms.map(Duration::from_millis),
        poll_interval_override: Some(Duration::from_millis(15)),
        delay_override: Some(Duration::ZERO),
    }
}

async fn api_get(router: &axum::Router, token: &str, uri: &str) -> (u16, Value) {
    let req = Request::builder()
        .method(Method::GET)
        .uri(uri)
        .header(header::HOST, "127.0.0.1:8765")
        .header("X-OpenBox-Token", token)
        .body(Body::empty())
        .unwrap();
    let resp = router.clone().oneshot(req).await.unwrap();
    let status = resp.status().as_u16();
    let bytes = resp.into_body().collect().await.unwrap().to_bytes();
    let val = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
    (status, val)
}

async fn api_post(router: &axum::Router, token: &str, uri: &str, body: Value) -> (u16, Value) {
    let req = Request::builder()
        .method(Method::POST)
        .uri(uri)
        .header(header::HOST, "127.0.0.1:8765")
        .header("X-OpenBox-Token", token)
        .header(header::CONTENT_TYPE, "application/json")
        .body(Body::from(serde_json::to_vec(&body).unwrap()))
        .unwrap();
    let resp = router.clone().oneshot(req).await.unwrap();
    let status = resp.status().as_u16();
    let bytes = resp.into_body().collect().await.unwrap().to_bytes();
    let val = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
    (status, val)
}

fn drain_sse(rx: &mut tokio::sync::mpsc::Receiver<SseMessage>) -> Vec<SseMessage> {
    let mut out = Vec::new();
    while let Ok(msg) = rx.try_recv() {
        out.push(msg);
    }
    out
}

fn seed_state(app: &Arc<AppState>, games: Vec<Value>, settings: Value) -> Vec<String> {
    let mut st = openbox_core::default_state();
    st["games"] = Value::Array(games);
    if let (Some(dst), Some(src)) = (st["settings"].as_object_mut(), settings.as_object()) {
        for (k, v) in src {
            dst.insert(k.clone(), v.clone());
        }
    }
    app.store.save(&st).unwrap();
    let loaded = app.load_state().unwrap();
    loaded["games"]
        .as_array()
        .unwrap()
        .iter()
        .map(|g| g["game_id"].as_str().unwrap().to_owned())
        .collect()
}

struct KillOnDrop(Option<Child>);
impl Drop for KillOnDrop {
    fn drop(&mut self) {
        if let Some(ref mut c) = self.0 {
            let _ = c.kill();
            let _ = c.wait();
        }
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a1_controlled_executable_records_argv_writes_save_and_state_only_when_armed() {
    let tmp = TempDir::new().unwrap();
    let app = AppState::new(
        Some(tmp.path().join("data")),
        repo_root(),
        Some("tok".into()),
    );
    let game_bin = copy_controlled_bin(&tmp.path().join("game_dir").join("obx_game"));

    let argv_unarmed = tmp.path().join("unarmed_argv.json");
    let save_unarmed = tmp.path().join("unarmed_save.dat");
    let state_path = tmp.path().join("armed_state.sav");

    let launch_cmd = format!(
        "{} --record-argv {} --save-file {} --save-content SAVE_CLEAN",
        shell_quote(&game_bin),
        shell_quote(&argv_unarmed),
        shell_quote(&save_unarmed),
    );
    let gids = seed_state(
        &app,
        vec![json!({
            "name": "Controlled Game",
            "platform": "PC",
            "path": game_bin.to_string_lossy(),
            "launch": launch_cmd,
        })],
        json!({"track_session_history": true, "session_recap_enabled": true}),
    );

    let hook_events: Arc<Mutex<Vec<PostSessionEvent>>> = Arc::new(Mutex::new(Vec::new()));
    let hook_ref = Arc::clone(&hook_events);
    app.set_post_session_hook(Arc::new(move |_app, ev| {
        hook_ref.lock().unwrap().push(ev.clone());
        None
    }));

    // 1. Clean (unarmed) launch via real loopback TCP HTTP server + live SSE stream!
    let running_srv = bind_loopback(Arc::clone(&app), 0, None).await.unwrap();
    let port = running_srv.port;
    let srv_handle = tokio::spawn(async move {
        let _ = serve(running_srv).await;
    });

    // Connect a real SSE client over TCP to `/api/v2/events` before launching.
    let mut sse_stream = TcpStream::connect(format!("127.0.0.1:{port}"))
        .await
        .unwrap();
    let sse_req = format!(
        "GET /api/v2/events HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-OpenBox-Token: tok\r\nConnection: close\r\n\r\n"
    );
    sse_stream.write_all(sse_req.as_bytes()).await.unwrap();
    // Wait until server registers the SSE subscriber.
    let sub_deadline = Instant::now() + Duration::from_secs(5);
    while app.sse.subscriber_count() < 1 && Instant::now() < sub_deadline {
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    assert!(app.sse.subscriber_count() >= 1);

    // Launch via real HTTP POST /api/v2/launch on the bound loopback socket (retry transient ETXTBSY).
    let req_body = serde_json::to_vec(&json!({"game_id": gids[0]})).unwrap();
    let post_req = format!(
        "POST /api/v2/launch HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-OpenBox-Token: tok\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        req_body.len()
    );
    let mut post_text = String::new();
    for attempt in 0..25 {
        let mut post_stream = TcpStream::connect(format!("127.0.0.1:{port}"))
            .await
            .unwrap();
        post_stream.write_all(post_req.as_bytes()).await.unwrap();
        post_stream.write_all(&req_body).await.unwrap();
        let mut post_raw = Vec::new();
        post_stream.read_to_end(&mut post_raw).await.unwrap();
        post_text = String::from_utf8_lossy(&post_raw).into_owned();
        if post_text.starts_with("HTTP/1.1 200")
            || !(post_text.contains("Text file busy") || post_text.contains("os error 26"))
            || attempt == 24
        {
            break;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    assert!(
        post_text.starts_with("HTTP/1.1 200"),
        "expected HTTP 200 from live server, got: {post_text}"
    );
    let body_start = post_text.find("\r\n\r\n").unwrap() + 4;
    let launched: Value = serde_json::from_str(&post_text[body_start..]).unwrap();
    let lid1 = launched["launch_id"].as_str().unwrap().to_owned();

    assert!(
        wait_until(
            || app.is_session_finalized(&lid1) && app.registry.is_empty(),
            Duration::from_secs(10)
        ),
        "session did not finalize"
    );

    // Shut down live loopback server so SSE stream closes cleanly, then inspect received frames.
    app.request_shutdown();
    let _ = srv_handle.await;
    let mut sse_buf = Vec::new();
    let _ =
        tokio::time::timeout(Duration::from_secs(3), sse_stream.read_to_end(&mut sse_buf)).await;
    let sse_text = String::from_utf8_lossy(&sse_buf);
    assert!(
        sse_text.contains("event: started\n"),
        "missing started SSE frame: {sse_text}"
    );
    assert!(
        sse_text.contains("event: stopped\n"),
        "missing stopped SSE frame: {sse_text}"
    );
    assert!(
        sse_text.contains("event: session.recap\n"),
        "missing session.recap SSE frame: {sse_text}"
    );

    let recorded: Vec<String> =
        serde_json::from_str(&fs::read_to_string(&argv_unarmed).unwrap()).unwrap();
    assert!(recorded.iter().any(|a| a == "--save-content"));
    assert_eq!(fs::read_to_string(&save_unarmed).unwrap(), "SAVE_CLEAN");
    assert!(
        !state_path.exists(),
        "unarmed launch must NOT produce a state file"
    );

    let events = hook_events.lock().unwrap().clone();
    assert_eq!(events.len(), 1);
    assert_eq!(events[0].launch_id, lid1);
    assert_eq!(events[0].game_id, gids[0]);
    assert_eq!(events[0].outcome.kind, SessionExitKind::Clean);
    assert!(events[0].outcome.is_clean());

    // 2. Armed launch passing explicit `--arm-state`
    let launched2 = start_game_with_extra_args_retry(
        &app,
        0,
        &gids[0],
        &[
            "--arm-state".into(),
            state_path.to_string_lossy().into_owned(),
            "--state-content".into(),
            "ARMED_STATE_V1".into(),
        ],
    )
    .unwrap();
    let lid2 = launched2["launch_id"].as_str().unwrap().to_owned();
    assert!(
        wait_until(
            || app.is_session_finalized(&lid2) && app.registry.is_empty(),
            Duration::from_secs(10)
        ),
        "armed session did not finalize"
    );
    assert_eq!(
        fs::read_to_string(&state_path).unwrap(),
        "ARMED_STATE_V1",
        "armed launch must produce the state file"
    );
    let recorded2: Vec<String> =
        serde_json::from_str(&fs::read_to_string(&argv_unarmed).unwrap()).unwrap();
    assert!(recorded2.iter().any(|a| a == "--arm-state"));
    assert_eq!(hook_events.lock().unwrap().len(), 2);
}

#[tokio::test]
async fn a1_a2_opener_wrapper_exits_early_while_child_writes_final_save_later() {
    let tmp = TempDir::new().unwrap();
    let app = AppState::new(
        Some(tmp.path().join("data")),
        repo_root(),
        Some("tok".into()),
    );

    let opener_dir = tmp.path().join("opener_bin");
    let install_dir = tmp.path().join("game_install");
    let opener_bin = copy_controlled_bin(&opener_dir.join("xdg-open"));
    let game_bin = copy_controlled_bin(&install_dir.join("obx_real_game"));

    let wrapper_argv = tmp.path().join("wrapper_argv.json");
    let wrapper_done = tmp.path().join("wrapper_done.sig");
    let child_ready = tmp.path().join("child_ready.sig");
    let child_go = tmp.path().join("child_go.sig");
    let child_done = tmp.path().join("child_done.sig");
    let final_save = tmp.path().join("final_save.dat");

    // Launch via an `xdg-open` binary carrying a `heroic://` URI — opener exits immediately
    // after spawning the real game inside `install_dir`.
    let launch_cmd = format!(
        "{} heroic://launch/legendary/demo --record-argv {} --done-file {} --wrapper-spawn {} --wrapper-cwd {} -- --ready-file {} --wait-file {} --save-file {} --save-content FINAL_SAVE_AFTER_WRAPPER --done-file {}",
        shell_quote(&opener_bin),
        shell_quote(&wrapper_argv),
        shell_quote(&wrapper_done),
        shell_quote(&game_bin),
        shell_quote(&install_dir),
        shell_quote(&child_ready),
        shell_quote(&child_go),
        shell_quote(&final_save),
        shell_quote(&child_done),
    );
    assert!(is_opener_or_detached_launch(&[
        opener_bin.to_string_lossy().into_owned(),
        "heroic://launch/legendary/demo".into(),
    ]));

    let gids = seed_state(
        &app,
        vec![json!({
            "name": "Heroic Wrapped Game",
            "platform": "PC",
            "source": "Epic",
            "path": opener_bin.to_string_lossy(),
            "install_dir": install_dir.to_string_lossy(),
            "launch": launch_cmd,
        })],
        json!({"track_session_history": true, "session_recap_enabled": true}),
    );

    // Post-session hook checks that `final_save` ALREADY exists on disk when session finishes!
    type SaveObsList = Arc<Mutex<Vec<(SessionExitKind, Option<String>)>>>;
    let hook_obs: SaveObsList = Arc::new(Mutex::new(Vec::new()));
    let hook_ref = Arc::clone(&hook_obs);
    let save_for_hook = final_save.clone();
    app.set_post_session_hook(Arc::new(move |_app, ev| {
        let content = fs::read_to_string(&save_for_hook).ok();
        hook_ref.lock().unwrap().push((ev.outcome.kind, content));
        Some(json!({
            "vault": {"status": "running", "job_id": "op-test-1", "from_this_launch": true}
        }))
    }));

    let launched = start_game_with_options_retry(
        &app,
        0,
        &gids[0],
        LaunchOptions {
            extra_args: Vec::new(),
            tracking_policy: Some(fast_tracking_policy(2000, 60, None)),
        },
    )
    .unwrap();
    let lid = launched["launch_id"].as_str().unwrap().to_owned();

    // Synchronize on real barriers: BOTH opener exited AND child game is live in `install_dir`.
    assert!(
        wait_for_file(&wrapper_done, Duration::from_secs(5)),
        "wrapper opener must exit early"
    );
    assert!(
        wait_for_file(&child_ready, Duration::from_secs(5)),
        "child game did not signal ready"
    );

    // Give the supervisor several poll ticks after the wrapper exited and verify session is STILL active!
    std::thread::sleep(Duration::from_millis(120));
    let router = build_router(HttpState::new(Arc::clone(&app), None));
    let (status, running_body) = api_get(&router, "tok", "/api/v2/running").await;
    assert_eq!(status, 200);
    assert_eq!(
        running_body["running"].as_array().unwrap().len(),
        1,
        "early wrapper exit MUST NOT end the session while child game is running"
    );
    assert!(
        hook_obs.lock().unwrap().is_empty(),
        "post-session hook must NOT fire while child game is still running"
    );
    assert!(
        !final_save.exists(),
        "child game has not written final save yet"
    );

    // Release child game to write its final save and exit.
    touch_signal(&child_go);
    assert!(
        wait_for_file(&child_done, Duration::from_secs(5)),
        "child game did not finish"
    );
    assert!(
        wait_until(
            || app.is_session_finalized(&lid) && app.registry.is_empty(),
            Duration::from_secs(10)
        ),
        "tracked session did not finalize after child exited"
    );

    let obs = hook_obs.lock().unwrap().clone();
    assert_eq!(obs.len(), 1, "post-session hook must run exactly once");
    assert_eq!(obs[0].0, SessionExitKind::TrackedClose);
    assert_eq!(
        obs[0].1.as_deref(),
        Some("FINAL_SAVE_AFTER_WRAPPER"),
        "final save MUST be on disk before post-session hook runs"
    );

    let after = app.load_state().unwrap();
    assert_eq!(after["active_sessions"].as_array().unwrap().len(), 0);
    let hist = after["history"].as_array().unwrap();
    assert_eq!(hist.len(), 1);
    assert_eq!(hist[0]["exit_code"], json!(0));
    assert_eq!(hist[0]["timed_out"], json!(false));

    // Verify recap merged the additive `vault` object from the hook.
    let (recap_status, recap) = api_get(
        &router,
        "tok",
        &format!("/api/v2/sessions/recap?launch_id={lid}"),
    )
    .await;
    assert_eq!(recap_status, 200);
    assert_eq!(recap["launch_id"], json!(lid));
    assert_eq!(recap["partial"], json!(false));
    assert_eq!(recap["vault"]["job_id"], json!("op-test-1"));
}

#[tokio::test]
async fn a2_not_observed_ignores_preexisting_and_marks_unreliable() {
    let tmp = TempDir::new().unwrap();
    let app = AppState::new(
        Some(tmp.path().join("data")),
        repo_root(),
        Some("tok".into()),
    );

    let opener_dir = tmp.path().join("opener_bin");
    let install_dir = tmp.path().join("game_install");
    let opener_bin = copy_controlled_bin(&opener_dir.join("xdg-open"));
    let preexisting_bin = copy_controlled_bin(&install_dir.join("obx_preexist"));

    // Start a PRE-EXISTING process inside `install_dir` BEFORE launching the game!
    let pre_ready = tmp.path().join("pre_ready.sig");
    let pre_go = tmp.path().join("pre_go.sig");
    let pre_child = spawn_retry_etxtbsy(
        Command::new(&preexisting_bin)
            .current_dir(&install_dir)
            .args([
                "--ready-file",
                pre_ready.to_str().unwrap(),
                "--wait-file",
                pre_go.to_str().unwrap(),
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null()),
    );
    let pre_pid = pre_child.id() as i32;
    let _pre_guard = KillOnDrop(Some(pre_child));
    assert!(wait_for_file(&pre_ready, Duration::from_secs(5)));
    let pre_ident = process_identity(pre_pid).expect("pre-existing process has verified identity");

    // Opener exits immediately WITHOUT launching a game!
    let launch_cmd = format!("{} steam://rungameid/99999", shell_quote(&opener_bin));
    let gids = seed_state(
        &app,
        vec![json!({
            "name": "Missing Game Launch",
            "platform": "PC",
            "path": opener_bin.to_string_lossy(),
            "install_dir": install_dir.to_string_lossy(),
            "launch": launch_cmd,
            "playtime_seconds": 500,
        })],
        json!({"track_session_history": true, "session_recap_enabled": true}),
    );

    let hook_events: Arc<Mutex<Vec<PostSessionEvent>>> = Arc::new(Mutex::new(Vec::new()));
    let hook_ref = Arc::clone(&hook_events);
    app.set_post_session_hook(Arc::new(move |_app, ev| {
        hook_ref.lock().unwrap().push(ev.clone());
        None
    }));

    let launched = start_game_with_options_retry(
        &app,
        0,
        &gids[0],
        LaunchOptions {
            extra_args: Vec::new(),
            tracking_policy: Some(fast_tracking_policy(120, 40, None)),
        },
    )
    .unwrap();
    let lid = launched["launch_id"].as_str().unwrap().to_owned();

    assert!(
        wait_until(
            || app.is_session_finalized(&lid) && app.registry.is_empty(),
            Duration::from_secs(5)
        ),
        "discovery timeout should finalize promptly even with pre-existing process in install_dir"
    );

    // Pre-existing process MUST still be alive and untouched!
    assert!(
        process_identity_alive(&pre_ident),
        "pre-existing process must never be terminated"
    );

    let events = hook_events.lock().unwrap().clone();
    assert_eq!(events.len(), 1);
    assert_eq!(events[0].outcome.kind, SessionExitKind::NotObserved);
    assert!(events[0].outcome.is_unreliable());
    assert!(!events[0].outcome.is_clean());
    assert!(events[0].outcome.timed_out);
    assert!(!events[0].outcome.observed_game);
    assert_eq!(events[0].outcome.reported_exit_code(), -1);
    assert_eq!(events[0].seconds, 0);

    let after = app.load_state().unwrap();
    assert_eq!(
        after["games"][0]["playtime_seconds"],
        json!(500),
        "unobserved exit must not add phantom playtime"
    );
    let hist = after["history"].as_array().unwrap();
    assert_eq!(hist.len(), 1);
    assert_eq!(hist[0]["seconds"], json!(0));
    assert_eq!(hist[0]["exit_code"], json!(-1));
    assert_eq!(hist[0]["timed_out"], json!(true));
    assert_eq!(hist[0]["outcome"], json!("not_observed"));

    let recap = app.sse.last_session_recap().unwrap();
    assert_eq!(recap["partial"], json!(true));
    assert_eq!(recap["timed_out"], json!(true));
    assert_eq!(recap["exit_code"], json!(-1));
    assert_eq!(recap["resume_state_available"], json!(false));

    touch_signal(&pre_go);
}

#[tokio::test]
async fn a2_opener_without_install_dir_is_ambiguous() {
    let tmp = TempDir::new().unwrap();
    let app = AppState::new(
        Some(tmp.path().join("data")),
        repo_root(),
        Some("tok".into()),
    );
    let opener_bin = copy_controlled_bin(&tmp.path().join("opener_bin").join("xdg-open"));

    let gids = seed_state(
        &app,
        vec![json!({
            "name": "No Install Dir Opener",
            "platform": "PC",
            "path": opener_bin.to_string_lossy(),
            "launch": format!("{} heroic://launch/legendary/missing", shell_quote(&opener_bin)),
        })],
        json!({"track_session_history": true}),
    );

    let outcomes: Arc<Mutex<Vec<SessionExitKind>>> = Arc::new(Mutex::new(Vec::new()));
    let out_ref = Arc::clone(&outcomes);
    app.set_post_session_hook(Arc::new(move |_app, ev| {
        out_ref.lock().unwrap().push(ev.outcome.kind);
        None
    }));

    let launched = start_game_with_options_retry(
        &app,
        0,
        &gids[0],
        LaunchOptions {
            extra_args: Vec::new(),
            tracking_policy: Some(fast_tracking_policy(120, 40, None)),
        },
    )
    .unwrap();
    let lid = launched["launch_id"].as_str().unwrap().to_owned();

    assert!(wait_until(
        || app.is_session_finalized(&lid) && app.registry.is_empty(),
        Duration::from_secs(5),
    ));
    assert_eq!(*outcomes.lock().unwrap(), vec![SessionExitKind::Ambiguous]);
    let after = app.load_state().unwrap();
    assert_eq!(after["history"][0]["exit_code"], json!(-1));
}

#[tokio::test]
async fn a2_long_running_game_outlives_discovery_timeout_and_bounded_max_timeout_is_separate() {
    let tmp = TempDir::new().unwrap();
    let app = AppState::new(
        Some(tmp.path().join("data")),
        repo_root(),
        Some("tok".into()),
    );

    let opener_bin = copy_controlled_bin(&tmp.path().join("opener_bin").join("xdg-open"));
    let install_dir = tmp.path().join("game_install");
    let game_bin = copy_controlled_bin(&install_dir.join("obx_long_game"));

    // Part 1: Discovery timeout is 80ms, but observed game runs >280ms behind barrier!
    let child_ready = tmp.path().join("long_ready.sig");
    let child_go = tmp.path().join("long_go.sig");
    let launch_cmd = format!(
        "{} heroic://launch/legendary/long --wrapper-spawn {} --wrapper-cwd {} -- --ready-file {} --wait-file {}",
        shell_quote(&opener_bin),
        shell_quote(&game_bin),
        shell_quote(&install_dir),
        shell_quote(&child_ready),
        shell_quote(&child_go),
    );
    let gids = seed_state(
        &app,
        vec![json!({
            "name": "Long Running Game",
            "platform": "PC",
            "path": opener_bin.to_string_lossy(),
            "install_dir": install_dir.to_string_lossy(),
            "launch": launch_cmd,
        })],
        json!({"track_session_history": true}),
    );

    let outcomes: Arc<Mutex<Vec<SessionExitKind>>> = Arc::new(Mutex::new(Vec::new()));
    let out_ref = Arc::clone(&outcomes);
    app.set_post_session_hook(Arc::new(move |_app, ev| {
        out_ref.lock().unwrap().push(ev.outcome.kind);
        None
    }));

    let launched = start_game_with_options_retry(
        &app,
        0,
        &gids[0],
        LaunchOptions {
            extra_args: Vec::new(),
            tracking_policy: Some(fast_tracking_policy(80, 40, None)),
        },
    )
    .unwrap();
    let lid = launched["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_for_file(&child_ready, Duration::from_secs(5)));

    // Stay alive well past 3x the 80ms discovery timeout!
    std::thread::sleep(Duration::from_millis(280));
    assert!(
        app.registry.lock().running.contains_key(&lid),
        "long-running observed game MUST NOT hit discovery timeout"
    );
    assert!(outcomes.lock().unwrap().is_empty());

    touch_signal(&child_go);
    assert!(wait_until(
        || app.is_session_finalized(&lid) && app.registry.is_empty(),
        Duration::from_secs(5),
    ));
    assert_eq!(
        *outcomes.lock().unwrap(),
        vec![SessionExitKind::TrackedClose]
    );

    // Part 2: Separate bounded `max_tracking_duration` (120ms) DOES time out truthfully!
    let cap_ready = tmp.path().join("cap_ready.sig");
    let cap_go = tmp.path().join("cap_go.sig");
    let cap_cmd = format!(
        "{} heroic://launch/legendary/cap --wrapper-spawn {} --wrapper-cwd {} -- --ready-file {} --wait-file {}",
        shell_quote(&opener_bin),
        shell_quote(&game_bin),
        shell_quote(&install_dir),
        shell_quote(&cap_ready),
        shell_quote(&cap_go),
    );
    app.transact_state(|st| {
        st["games"][0]["launch"] = Value::String(cap_cmd);
        Ok(())
    })
    .unwrap();
    let launched2 = start_game_with_options_retry(
        &app,
        0,
        &gids[0],
        LaunchOptions {
            extra_args: Vec::new(),
            tracking_policy: Some(fast_tracking_policy(500, 40, Some(120))),
        },
    )
    .unwrap();
    let lid2 = launched2["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_for_file(&cap_ready, Duration::from_secs(5)));
    assert!(wait_until(
        || app.is_session_finalized(&lid2) && app.registry.is_empty(),
        Duration::from_secs(5),
    ));
    assert_eq!(
        *outcomes.lock().unwrap(),
        vec![SessionExitKind::TrackedClose, SessionExitKind::TimedOut]
    );
    // Clean up child process
    touch_signal(&cap_go);
}

#[tokio::test]
async fn a2_process_name_mode_tracks_new_ignores_preexisting_and_never_kills_by_name() {
    let tmp = TempDir::new().unwrap();
    let app = AppState::new(
        Some(tmp.path().join("data")),
        repo_root(),
        Some("tok".into()),
    );

    let wrapper_bin = copy_controlled_bin(&tmp.path().join("wrap").join("launcher"));
    // Keep basename <= 15 chars so Linux /proc/<pid>/comm matches verbatim.
    let target_bin = copy_controlled_bin(&tmp.path().join("bin").join("obx_nm_target"));

    // Start a PRE-EXISTING process with the exact same name!
    let pre_ready = tmp.path().join("pre_ready.sig");
    let pre_go = tmp.path().join("pre_go.sig");
    let pre_proc = spawn_retry_etxtbsy(
        Command::new(&target_bin)
            .args([
                "--ready-file",
                pre_ready.to_str().unwrap(),
                "--wait-file",
                pre_go.to_str().unwrap(),
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null()),
    );
    let pre_pid = pre_proc.id() as i32;
    let _pre_guard = KillOnDrop(Some(pre_proc));
    assert!(wait_for_file(&pre_ready, Duration::from_secs(5)));
    let pre_ident = process_identity(pre_pid).unwrap();

    // Launch via wrapper that spawns a NEW `obx_nm_target` and exits early.
    let child_ready = tmp.path().join("child_ready.sig");
    let child_go = tmp.path().join("child_go.sig");
    let child_pid_file = tmp.path().join("child_pid.json");
    let wrapper_done = tmp.path().join("wrapper_done.sig");
    let launch_cmd = format!(
        "{} --done-file {} --wrapper-spawn {} --wrapper-child-pid-file {} -- --ready-file {} --wait-file {}",
        shell_quote(&wrapper_bin),
        shell_quote(&wrapper_done),
        shell_quote(&target_bin),
        shell_quote(&child_pid_file),
        shell_quote(&child_ready),
        shell_quote(&child_go),
    );

    let gids = seed_state(
        &app,
        vec![json!({
            "name": "Named Game",
            "platform": "PC",
            "path": wrapper_bin.to_string_lossy(),
            "launch": launch_cmd,
            "tracking_mode": "process_name",
            "tracking_process_name": "obx_nm_target",
        })],
        json!({"track_session_history": true}),
    );

    let outcomes: Arc<Mutex<Vec<SessionExitKind>>> = Arc::new(Mutex::new(Vec::new()));
    let out_ref = Arc::clone(&outcomes);
    app.set_post_session_hook(Arc::new(move |_app, ev| {
        out_ref.lock().unwrap().push(ev.outcome.kind);
        None
    }));

    // Case 1: Clean close of newly spawned process finishes session even while pre-existing lives.
    let launched = start_game_with_options_retry(
        &app,
        0,
        &gids[0],
        LaunchOptions {
            extra_args: Vec::new(),
            tracking_policy: Some(fast_tracking_policy(2000, 60, None)),
        },
    )
    .unwrap();
    let lid = launched["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_for_file(&wrapper_done, Duration::from_secs(5)));
    assert!(wait_for_file(&child_ready, Duration::from_secs(5)));
    std::thread::sleep(Duration::from_millis(80));
    assert!(app.registry.lock().running.contains_key(&lid));

    touch_signal(&child_go);
    assert!(wait_until(
        || app.is_session_finalized(&lid) && app.registry.is_empty(),
        Duration::from_secs(5),
    ));
    assert_eq!(
        *outcomes.lock().unwrap(),
        vec![SessionExitKind::TrackedClose]
    );
    assert!(
        process_identity_alive(&pre_ident),
        "pre-existing process must remain alive"
    );

    // Case 2: Requesting `kill` during `process_name` tracking MUST NEVER kill a process found by name!
    let _ = fs::remove_file(&wrapper_done);
    let _ = fs::remove_file(&child_ready);
    let _ = fs::remove_file(&child_go);
    let _ = fs::remove_file(&child_pid_file);
    let launched2 = start_game_with_options_retry(
        &app,
        0,
        &gids[0],
        LaunchOptions {
            extra_args: Vec::new(),
            tracking_policy: Some(fast_tracking_policy(2000, 60, None)),
        },
    )
    .unwrap();
    let lid2 = launched2["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_for_file(&wrapper_done, Duration::from_secs(5)));
    assert!(wait_for_file(&child_ready, Duration::from_secs(5)));
    let child_pid_json: Value =
        serde_json::from_str(&fs::read_to_string(&child_ready).unwrap()).unwrap();
    let child_pid = child_pid_json["pid"].as_i64().unwrap() as i32;
    let child_ident = process_identity(child_pid).unwrap();
    std::thread::sleep(Duration::from_millis(60));

    let ctrl = control_game_session(&app, &lid2, "kill").unwrap();
    assert_eq!(ctrl["ok"], json!(true));
    assert!(wait_until(
        || app.is_session_finalized(&lid2) && app.registry.is_empty(),
        Duration::from_secs(5),
    ));
    assert!(
        process_identity_alive(&pre_ident),
        "pre-existing process found by name must NEVER be terminated"
    );
    assert!(
        process_identity_alive(&child_ident),
        "detached process matched only by name must NEVER be terminated"
    );
    assert_eq!(outcomes.lock().unwrap()[1], SessionExitKind::Ambiguous);

    touch_signal(&child_go);
    touch_signal(&pre_go);
}

#[tokio::test]
async fn a2_original_process_pause_resume_and_stop_while_paused() {
    let tmp = TempDir::new().unwrap();
    let app = AppState::new(
        Some(tmp.path().join("data")),
        repo_root(),
        Some("tok".into()),
    );
    let game_bin = copy_controlled_bin(&tmp.path().join("game").join("obx_pause_game"));

    let ready = tmp.path().join("ready.sig");
    let go = tmp.path().join("go.sig");
    let gids = seed_state(
        &app,
        vec![json!({
            "name": "Pausable Game",
            "platform": "PC",
            "path": game_bin.to_string_lossy(),
            "launch": format!(
                "{} --ready-file {} --wait-file {}",
                shell_quote(&game_bin),
                shell_quote(&ready),
                shell_quote(&go)
            ),
            "tracking_mode": "original_process",
        })],
        json!({"track_session_history": true}),
    );

    let router = build_router(HttpState::new(Arc::clone(&app), None));
    let launched = start_game_with_options_retry(
        &app,
        0,
        &gids[0],
        LaunchOptions {
            extra_args: Vec::new(),
            tracking_policy: Some(fast_tracking_policy(1000, 40, None)),
        },
    )
    .unwrap();
    let lid = launched["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_for_file(&ready, Duration::from_secs(5)));

    // Pause, wait, resume, then pause again and stop while paused (must resume before SIGTERM!).
    let (s1, p1) = api_post(
        &router,
        "tok",
        "/api/v2/session/control",
        json!({"launch_id": lid, "action": "pause"}),
    )
    .await;
    assert_eq!(s1, 200);
    assert_eq!(p1["paused"], json!(true));
    std::thread::sleep(Duration::from_millis(120));

    let (s2, p2) = api_post(
        &router,
        "tok",
        "/api/v2/session/control",
        json!({"launch_id": lid, "action": "resume"}),
    )
    .await;
    assert_eq!(s2, 200);
    assert_eq!(p2["paused"], json!(false));

    let (s3, _) = api_post(
        &router,
        "tok",
        "/api/v2/session/control",
        json!({"launch_id": lid, "action": "pause"}),
    )
    .await;
    assert_eq!(s3, 200);

    // Stopping a paused process must resume it before SIGTERM so it actually terminates cleanly.
    // On Windows the controlled game is windowless: graceful stop (taskkill
    // without /F) cannot close it and never escalates by design (RC-20), so
    // use kill there, matching the Python session test.
    let stop_action = if cfg!(windows) { "kill" } else { "stop" };
    let (s4, _) = api_post(
        &router,
        "tok",
        "/api/v2/session/control",
        json!({"launch_id": lid, "action": stop_action}),
    )
    .await;
    assert_eq!(s4, 200);

    assert!(
        wait_until(
            || app.is_session_finalized(&lid) && app.registry.is_empty(),
            Duration::from_secs(5),
        ),
        "stopping a paused session must terminate and finalize promptly"
    );
}

#[tokio::test]
async fn a3_immediate_exit_double_launch_signal_termination_and_start_write_rollback() {
    let tmp = TempDir::new().unwrap();
    let app = AppState::new(
        Some(tmp.path().join("data")),
        repo_root(),
        Some("tok".into()),
    );
    let game_bin = copy_controlled_bin(&tmp.path().join("game").join("obx_fast"));

    // 1. Immediate child exit (<1ms): `started` MUST precede `session.recap` and `stopped`,
    //    `active_sessions` MUST be empty afterward, and hook runs ONCE.
    let gids = seed_state(
        &app,
        vec![
            json!({
                "name": "Instant Exit",
                "platform": "PC",
                "path": game_bin.to_string_lossy(),
                "launch": format!("{} --exit-code 0", shell_quote(&game_bin)),
            }),
            json!({
                "name": "Crash Exit",
                "platform": "PC",
                "path": game_bin.to_string_lossy(),
                "launch": format!("{} --exit-code 7", shell_quote(&game_bin)),
            }),
        ],
        json!({"track_session_history": true, "session_recap_enabled": true}),
    );

    let mut sub = app.sse.subscribe().unwrap();
    let hook_count = Arc::new(AtomicUsize::new(0));
    let last_outcome: Arc<Mutex<Option<SessionExitKind>>> = Arc::new(Mutex::new(None));
    let hc = Arc::clone(&hook_count);
    let lo = Arc::clone(&last_outcome);
    app.set_post_session_hook(Arc::new(move |_app, ev| {
        hc.fetch_add(1, Ordering::SeqCst);
        *lo.lock().unwrap() = Some(ev.outcome.kind);
        None
    }));

    let launched = start_game_retry(&app, 0, &gids[0]).unwrap();
    let lid = launched["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(
        || app.is_session_finalized(&lid) && app.registry.is_empty(),
        Duration::from_secs(5),
    ));

    let sse_msgs = drain_sse(&mut sub.rx);
    let kinds: Vec<&str> = sse_msgs.iter().map(|m| m.kind.as_str()).collect();
    let started_pos = kinds
        .iter()
        .position(|&k| k == "started")
        .expect("started SSE");
    let stopped_pos = kinds
        .iter()
        .position(|&k| k == "stopped")
        .expect("stopped SSE");
    let recap_pos = kinds
        .iter()
        .position(|&k| k == "session.recap")
        .expect("session.recap SSE");
    assert!(
        started_pos < stopped_pos,
        "started must precede stopped: {kinds:?}"
    );
    assert!(
        started_pos < recap_pos,
        "started must precede session.recap: {kinds:?}"
    );

    let state_after = app.load_state().unwrap();
    assert!(
        state_after["active_sessions"]
            .as_array()
            .unwrap()
            .is_empty(),
        "immediate child exit must never strand an active_sessions record"
    );
    assert_eq!(state_after["games"][0]["play_count"], json!(1));
    assert_eq!(state_after["history"].as_array().unwrap().len(), 1);
    assert_eq!(hook_count.load(Ordering::SeqCst), 1);
    assert_eq!(*last_outcome.lock().unwrap(), Some(SessionExitKind::Clean));

    // 2. Non-zero exit code is preserved truthfully.
    let crash_launch = start_game_retry(&app, 1, &gids[1]).unwrap();
    let crash_lid = crash_launch["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(
        || app.is_session_finalized(&crash_lid) && app.registry.is_empty(),
        Duration::from_secs(5),
    ));
    assert_eq!(*last_outcome.lock().unwrap(), Some(SessionExitKind::Failed));
    let st2 = app.load_state().unwrap();
    assert_eq!(
        st2["history"].as_array().unwrap().last().unwrap()["exit_code"],
        json!(7)
    );

    // 3. Double launch rejected with 409 CONFLICT and signal termination NEVER maps to 0.
    let ready = tmp.path().join("hold_ready.sig");
    let go = tmp.path().join("hold_go.sig");
    app.transact_state(|st| {
        st["games"][0]["launch"] = Value::String(format!(
            "{} --ready-file {} --wait-file {}",
            shell_quote(&game_bin),
            shell_quote(&ready),
            shell_quote(&go)
        ));
        Ok(())
    })
    .unwrap();

    // Concurrent double launch from two threads: exactly one succeeds, one gets 409 CONFLICT.
    let barrier = Arc::new(std::sync::Barrier::new(2));
    let app_a = Arc::clone(&app);
    let gid_a = gids[0].clone();
    let bar_a = Arc::clone(&barrier);
    let t1 = std::thread::spawn(move || {
        bar_a.wait();
        start_game_retry(&app_a, 0, &gid_a)
    });
    let app_b = Arc::clone(&app);
    let gid_b = gids[0].clone();
    let bar_b = Arc::clone(&barrier);
    let t2 = std::thread::spawn(move || {
        bar_b.wait();
        start_game_retry(&app_b, 0, &gid_b)
    });
    let (res1, res2) = (t1.join().unwrap(), t2.join().unwrap());
    let (winner, loser) = match (res1, res2) {
        (Ok(w), Err(l)) | (Err(l), Ok(w)) => (w, l),
        other => panic!("expected exactly 1 winner and 1 conflict, got {other:?}"),
    };
    assert_eq!(loser.status, 409);
    assert_eq!(loser.code, "LAUNCH_ALREADY_ACTIVE");
    let hold_lid = winner["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_for_file(&ready, Duration::from_secs(5)));

    // SIGKILL must NOT map missing exit code to 0!
    control_game_session(&app, &hold_lid, "kill").unwrap();
    assert!(wait_until(
        || app.is_session_finalized(&hold_lid) && app.registry.is_empty(),
        Duration::from_secs(5),
    ));
    let st3 = app.load_state().unwrap();
    let last_row = st3["history"].as_array().unwrap().last().unwrap();
    assert_ne!(
        last_row["exit_code"],
        json!(0),
        "signal termination MUST NEVER map missing exit code to 0"
    );
    #[cfg(unix)]
    assert_eq!(
        *last_outcome.lock().unwrap(),
        Some(SessionExitKind::Signaled)
    );
    let recap3 = app.sse.last_session_recap().unwrap();
    assert_eq!(recap3["partial"], json!(true));
    assert_ne!(recap3["exit_code"], json!(0));

    // 4. Start-write failure (read-only data dir on Unix, or missing game):
    //    spawned child is killed+reaped, no running/pending/active_sessions left behind.
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let ro_tmp = TempDir::new().unwrap();
        let ro_data = ro_tmp.path().join("data");
        let ro_app = AppState::new(Some(ro_data.clone()), repo_root(), Some("tok".into()));
        let ro_ready = ro_tmp.path().join("ro_ready.sig");
        let ro_go = ro_tmp.path().join("ro_go.sig");
        let ro_gids = seed_state(
            &ro_app,
            vec![json!({
                "name": "RO Write Fail",
                "platform": "PC",
                "path": game_bin.to_string_lossy(),
                "launch": format!(
                    "{} --ready-file {} --wait-file {}",
                    shell_quote(&game_bin),
                    shell_quote(&ro_ready),
                    shell_quote(&ro_go)
                ),
            })],
            json!({}),
        );
        // Make data dir read-only so `transact_state` temp-file write fails right after spawn!
        fs::set_permissions(&ro_data, fs::Permissions::from_mode(0o555)).unwrap();
        let ro_res = start_game(&ro_app, 0, &ro_gids[0]);
        fs::set_permissions(&ro_data, fs::Permissions::from_mode(0o755)).unwrap();
        assert!(
            ro_res.is_err(),
            "start-write failure must return an error, not silently succeed"
        );
        assert!(ro_app.registry.lock().running.is_empty());
        assert!(ro_app.registry.lock().pending_launches.is_empty());
        assert!(
            ro_app.load_state().unwrap()["active_sessions"]
                .as_array()
                .unwrap()
                .is_empty()
        );
    }
}

#[tokio::test]
async fn a3_reattach_pid_reuse_deleted_reordered_simultaneous_restart_and_shutdown() {
    let tmp = TempDir::new().unwrap();
    let app = AppState::new(
        Some(tmp.path().join("data")),
        repo_root(),
        Some("tok".into()),
    );
    let alpha_bin = copy_controlled_bin(&tmp.path().join("game").join("obx_alpha"));
    let beta_bin = copy_controlled_bin(&tmp.path().join("game").join("obx_beta"));
    let gamma_bin = copy_controlled_bin(&tmp.path().join("game").join("obx_gamma"));
    let game_bin = gamma_bin.clone();

    let r1 = tmp.path().join("g1_ready.sig");
    let g1_go = tmp.path().join("g1_go.sig");
    let r2 = tmp.path().join("g2_ready.sig");
    let g2_go = tmp.path().join("g2_go.sig");
    let gids = seed_state(
        &app,
        vec![
            json!({
                "name": "Alpha",
                "platform": "PC",
                "path": alpha_bin.to_string_lossy(),
                "launch": format!("{} --ready-file {} --wait-file {}", shell_quote(&alpha_bin), shell_quote(&r1), shell_quote(&g1_go)),
                "playtime_seconds": 100,
            }),
            json!({
                "name": "Beta",
                "platform": "PC",
                "path": beta_bin.to_string_lossy(),
                "launch": format!("{} --ready-file {} --wait-file {}", shell_quote(&beta_bin), shell_quote(&r2), shell_quote(&g2_go)),
                "playtime_seconds": 200,
            }),
            json!({
                "name": "Gamma",
                "platform": "PC",
                "path": gamma_bin.to_string_lossy(),
                "launch": format!("{} --exit-code 0", shell_quote(&gamma_bin)),
                "playtime_seconds": 300,
            }),
        ],
        json!({"track_session_history": true, "session_recap_enabled": true}),
    );

    // 1. Two simultaneous different games + library reorder + mid-session deletion!
    let l1 = start_game_retry(&app, 0, &gids[0]).unwrap();
    let lid1 = l1["launch_id"].as_str().unwrap().to_owned();
    let l2 = start_game_retry(&app, 1, &gids[1]).unwrap();
    let lid2 = l2["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_for_file(&r1, Duration::from_secs(5)));
    assert!(wait_for_file(&r2, Duration::from_secs(5)));
    assert_eq!(app.registry.lock().running.len(), 2);

    // Delete Alpha (index 0) AND reorder Beta <-> Gamma while both sessions run!
    app.transact_state(|st| {
        let games = st["games"].as_array_mut().unwrap();
        let beta = games[1].clone();
        let gamma = games[2].clone();
        *games = vec![gamma, beta];
        Ok(())
    })
    .unwrap();

    // End deleted Alpha -> NO remaining game's playtime may change, and recap reports `game_missing: true`!
    touch_signal(&g1_go);
    assert!(wait_until(
        || app.is_session_finalized(&lid1),
        Duration::from_secs(5),
    ));
    let st_mid = app.load_state().unwrap();
    assert_eq!(st_mid["games"][0]["name"], json!("Gamma"));
    assert_eq!(st_mid["games"][0]["playtime_seconds"], json!(300));
    assert_eq!(st_mid["games"][1]["name"], json!("Beta"));
    assert_eq!(st_mid["games"][1]["playtime_seconds"], json!(200));
    let alpha_recap = app.sse.last_session_recap().unwrap();
    assert_eq!(alpha_recap["launch_id"], json!(lid1));
    assert_eq!(
        alpha_recap["game_missing"],
        json!(true),
        "alpha_recap={alpha_recap} gids={gids:?} games={}",
        st_mid["games"]
    );
    assert_eq!(alpha_recap["partial"], json!(true));
    assert_eq!(alpha_recap["name"], json!("Alpha"));

    // End reordered Beta -> credited strictly to Beta by stable game_id, NOT Gamma!
    touch_signal(&g2_go);
    assert!(wait_until(
        || app.is_session_finalized(&lid2) && app.registry.is_empty(),
        Duration::from_secs(5),
    ));
    let st_after = app.load_state().unwrap();
    assert_eq!(st_after["games"][0]["playtime_seconds"], json!(300));
    assert_eq!(st_after["active_sessions"].as_array().unwrap().len(), 0);
    assert_eq!(st_after["history"].as_array().unwrap().len(), 2);

    // 2. Startup reconciliation: reject missing/zero start token & mismatched start token (PID reuse);
    //    accept verified live process and reattach watcher with single-finalizer ownership!
    let re_ready = tmp.path().join("re_ready.sig");
    let re_go = tmp.path().join("re_go.sig");
    let re_child = spawn_retry_etxtbsy(
        Command::new(&game_bin)
            .args([
                "--ready-file",
                re_ready.to_str().unwrap(),
                "--wait-file",
                re_go.to_str().unwrap(),
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null()),
    );
    let re_pid = re_child.id() as i32;
    let mut re_guard = KillOnDrop(Some(re_child));
    assert!(wait_for_file(&re_ready, Duration::from_secs(5)));
    let re_ident = process_identity(re_pid).unwrap();

    let fake_state = json!({
        "active_sessions": [
            {
                "launch_id": "reattach-missing-tok",
                "game_id": gids[1],
                "pid": re_pid,
                "proc_start_time": "",
                "status": "active",
            },
            {
                "launch_id": "reattach-reused-pid",
                "game_id": gids[1],
                "pid": re_pid,
                "proc_start_time": "wrong-start-token",
                "status": "active",
            },
            {
                "launch_id": "reattach-valid",
                "game_id": gids[1],
                "game": "Beta",
                "platform": "PC",
                "pid": re_pid,
                "pgid": re_pid,
                "proc_start_time": re_ident.start_token,
                "started": "2026-12-25T00:00:00Z",
                "status": "active",
            }
        ]
    });
    let (reattached, abandoned) = reconcile_sessions_on_startup(&fake_state);
    assert_eq!(reattached.len(), 1);
    assert_eq!(reattached[0]["launch_id"], json!("reattach-valid"));
    assert_eq!(abandoned.len(), 2);
    assert!(abandoned.iter().all(|a| a["status"] == json!("abandoned")));

    let hook_reattach: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let hr = Arc::clone(&hook_reattach);
    app.set_post_session_hook(Arc::new(move |_app, ev| {
        hr.lock()
            .unwrap()
            .push(format!("{}:{}", ev.launch_id, ev.outcome.kind.as_str()));
        None
    }));

    app.transact_local_state(|st| {
        st["active_sessions"] = json!([reattached[0].clone()]);
        Ok(())
    })
    .unwrap();
    app.registry
        .lock()
        .running
        .insert("reattach-valid".into(), reattached[0].clone());
    spawn_reattached_session_watcher(&app, &reattached[0]);

    // Release reattached process and reap via child handle so OS exits it cleanly.
    touch_signal(&re_go);
    if let Some(ref mut c) = re_guard.0 {
        let _ = c.wait();
    }
    re_guard.0 = None;
    assert!(wait_until(
        || app.is_session_finalized("reattach-valid") && app.registry.is_empty(),
        Duration::from_secs(5),
    ));
    assert_eq!(
        *hook_reattach.lock().unwrap(),
        vec!["reattach-valid:tracked_close"]
    );

    // 2b. Reattached watcher killed via `control_game_session(..., "kill")` MUST classify as
    //     `Signaled` (NOT clean `TrackedClose` / exit_code 0)!
    let rek_ready = tmp.path().join("rek_ready.sig");
    let rek_go = tmp.path().join("rek_go.sig");
    let rek_child = spawn_retry_etxtbsy(
        Command::new(&game_bin)
            .args([
                "--ready-file",
                rek_ready.to_str().unwrap(),
                "--wait-file",
                rek_go.to_str().unwrap(),
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null()),
    );
    let rek_pid = rek_child.id() as i32;
    let mut rek_guard = KillOnDrop(Some(rek_child));
    assert!(wait_for_file(&rek_ready, Duration::from_secs(5)));
    let rek_ident = process_identity(rek_pid).unwrap();
    let rek_sess = json!({
        "launch_id": "reattach-killed",
        "game_id": gids[1],
        "game": "Beta",
        "platform": "PC",
        "pid": rek_pid,
        "pgid": rek_pid,
        "proc_start_time": rek_ident.start_token,
        "started": "2026-12-25T00:00:00Z",
        "status": "active",
    });
    app.transact_local_state(|st| {
        st["active_sessions"] = json!([rek_sess.clone()]);
        Ok(())
    })
    .unwrap();
    app.registry
        .lock()
        .running
        .insert("reattach-killed".into(), rek_sess.clone());
    spawn_reattached_session_watcher(&app, &rek_sess);
    control_game_session(&app, "reattach-killed", "kill").unwrap();
    if let Some(ref mut c) = rek_guard.0 {
        let _ = c.wait();
    }
    rek_guard.0 = None;
    assert!(wait_until(
        || app.is_session_finalized("reattach-killed") && app.registry.is_empty(),
        Duration::from_secs(5),
    ));
    assert_eq!(
        *hook_reattach.lock().unwrap(),
        vec!["reattach-valid:tracked_close", "reattach-killed:signaled"]
    );

    // 3. Restart control action: kills first session and launches a fresh session for the same game.
    let rst_ready = tmp.path().join("rst_ready.sig");
    let rst_go = tmp.path().join("rst_go.sig");
    app.transact_state(|st| {
        st["games"][0]["launch"] = Value::String(format!(
            "{} --ready-file {} --wait-file {}",
            shell_quote(&game_bin),
            shell_quote(&rst_ready),
            shell_quote(&rst_go)
        ));
        Ok(())
    })
    .unwrap();
    let rst_launch = start_game_retry(&app, 0, &gids[2]).unwrap();
    let rst_lid1 = rst_launch["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_for_file(&rst_ready, Duration::from_secs(5)));
    let _ = fs::remove_file(&rst_ready);
    // Windowless on Windows: graceful restart cannot close it (RC-20), so let
    // it exit on its own; finalization must still relaunch the fresh session.
    // Point the relaunch at a fresh wait-file first, or the new session would
    // see the old go signal and exit before it can be observed running.
    #[cfg(windows)]
    {
        let rst_go2 = tmp.path().join("rst_go2.sig");
        app.transact_state(|st| {
            st["games"][0]["launch"] = Value::String(format!(
                "{} --ready-file {} --wait-file {}",
                shell_quote(&game_bin),
                shell_quote(&rst_ready),
                shell_quote(&rst_go2)
            ));
            Ok(())
        })
        .unwrap();
    }
    control_game_session(&app, &rst_lid1, "restart").unwrap();
    #[cfg(windows)]
    touch_signal(&rst_go);
    assert!(
        wait_for_file(&rst_ready, Duration::from_secs(5)),
        "restart action must spawn a fresh session after finalizing the first"
    );
    // The restarted child can write `rst_ready` while `start_game` is still finishing Phase 6
    // state persistence, just before Phase 7 registers the new launch_id in `running`.
    assert!(
        wait_until(
            || app.registry.lock().running.keys().any(|k| k != &rst_lid1),
            Duration::from_secs(5),
        ),
        "restarted session should be registered as running"
    );
    let restarted_lid = app
        .registry
        .lock()
        .running
        .keys()
        .find(|k| *k != &rst_lid1)
        .cloned()
        .expect("restarted session should be running");
    assert_ne!(restarted_lid, rst_lid1);

    // 4. Shutdown reaping: terminates active game, finalizes ONCE with `shutdown` outcome, clears active_sessions.
    reap_sessions_for_shutdown(&app);
    // Calling reap a second time must be a complete no-op (single finalizer ownership).
    reap_sessions_for_shutdown(&app);

    assert!(app.registry.is_empty());
    let final_st = app.load_state().unwrap();
    assert!(final_st["active_sessions"].as_array().unwrap().is_empty());
    let sh_entries: Vec<String> = hook_reattach
        .lock()
        .unwrap()
        .iter()
        .filter(|s| s.starts_with(&restarted_lid))
        .cloned()
        .collect();
    assert_eq!(sh_entries.len(), 1, "shutdown must finalize exactly once");
    assert!(
        sh_entries[0].ends_with(":shutdown"),
        "expected shutdown outcome, got {:?}",
        sh_entries[0]
    );
}

#[tokio::test]
async fn a4_privacy_parity_invalidation_dedup_and_never_serving_previous_recap() {
    let tmp = TempDir::new().unwrap();
    let app = AppState::new(
        Some(tmp.path().join("data")),
        repo_root(),
        Some("tok".into()),
    );
    let game_bin = copy_controlled_bin(&tmp.path().join("game").join("obx_priv"));

    let gids = seed_state(
        &app,
        vec![
            json!({
                "name": "Game A",
                "platform": "PC",
                "path": game_bin.to_string_lossy(),
                "launch": format!("{} --exit-code 0", shell_quote(&game_bin)),
            }),
            json!({
                "name": "Game B",
                "platform": "PC",
                "path": game_bin.to_string_lossy(),
                "launch": format!("{} --exit-code 0", shell_quote(&game_bin)),
            }),
        ],
        json!({"track_session_history": false, "session_recap_enabled": true}),
    );

    let router = build_router(HttpState::new(Arc::clone(&app), None));
    let mut sub = app.sse.subscribe().unwrap();

    type PrivacyHookLog = Arc<Mutex<Vec<(String, bool, bool, bool)>>>;
    let hook_log: PrivacyHookLog = Arc::new(Mutex::new(Vec::new()));
    let hl = Arc::clone(&hook_log);
    app.set_post_session_hook(Arc::new(move |_app, ev| {
        hl.lock().unwrap().push((
            ev.launch_id.clone(),
            ev.history_enabled,
            ev.recap_enabled,
            ev.outcome.is_clean(),
        ));
        None
    }));

    // Privacy test 1 (mirrors test_recap.py::test_no_recap_when_history_tracking_off):
    // `track_session_history = false` -> NO recap SSE, NO cached recap, 404 on GET,
    // empty history, YET post-session hook STILL runs (explicit save protection preserved!).
    let l1 = start_game_retry(&app, 0, &gids[0]).unwrap();
    let lid1 = l1["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(
        || app.is_session_finalized(&lid1) && app.registry.is_empty(),
        Duration::from_secs(5),
    ));
    let msgs1 = drain_sse(&mut sub.rx);
    assert!(
        !msgs1.iter().any(|m| m.kind == "session.recap"),
        "must NOT emit session.recap SSE when track_session_history=false"
    );
    assert!(app.sse.last_session_recap().is_none());
    let (st1, _) = api_get(&router, "tok", "/api/v2/sessions/recap").await;
    assert_eq!(st1, 404);
    assert!(
        app.load_state().unwrap()["history"]
            .as_array()
            .unwrap()
            .is_empty()
    );
    assert_eq!(hook_log.lock().unwrap().len(), 1);
    assert_eq!(
        hook_log.lock().unwrap()[0],
        (lid1.clone(), false, true, true)
    );

    // Privacy test 2 (mirrors test_recap.py::test_no_recap_when_recap_toggle_off):
    // `track_session_history = true`, `session_recap_enabled = false` ->
    // history recorded, NO recap SSE, NO cached recap, 404 on GET, hook STILL runs!
    let (set_s, _) = api_post(
        &router,
        "tok",
        "/api/v2/settings",
        json!({"track_session_history": true, "session_recap_enabled": false}),
    )
    .await;
    assert_eq!(set_s, 200);
    let l2 = start_game_retry(&app, 0, &gids[0]).unwrap();
    let lid2 = l2["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(
        || app.is_session_finalized(&lid2) && app.registry.is_empty(),
        Duration::from_secs(5),
    ));
    let msgs2 = drain_sse(&mut sub.rx);
    assert!(
        !msgs2.iter().any(|m| m.kind == "session.recap"),
        "must NOT emit session.recap SSE when session_recap_enabled=false"
    );
    assert!(app.sse.last_session_recap().is_none());
    let (st2, _) = api_get(&router, "tok", "/api/v2/sessions/recap").await;
    assert_eq!(st2, 404);
    assert_eq!(
        app.load_state().unwrap()["history"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
    assert_eq!(hook_log.lock().unwrap().len(), 2);
    assert_eq!(
        hook_log.lock().unwrap()[1],
        (lid2.clone(), true, false, true)
    );

    // Test 3: Enable both toggles -> Game A produces recap -> disable toggle via POST /api/v2/settings
    //         MUST immediately invalidate cached recap!
    let (set_on, _) = api_post(
        &router,
        "tok",
        "/api/v2/settings",
        json!({"track_session_history": true, "session_recap_enabled": true}),
    )
    .await;
    assert_eq!(set_on, 200);
    let la = start_game_retry(&app, 0, &gids[0]).unwrap();
    let lida = la["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(
        || app.is_session_finalized(&lida) && app.registry.is_empty(),
        Duration::from_secs(5),
    ));
    let msgs_a = drain_sse(&mut sub.rx);
    assert_eq!(
        msgs_a.iter().filter(|m| m.kind == "session.recap").count(),
        1
    );
    let (ra_status, ra_body) = api_get(&router, "tok", "/api/v2/sessions/recap").await;
    assert_eq!(ra_status, 200);
    assert_eq!(ra_body["launch_id"], json!(lida));
    assert_eq!(ra_body["name"], json!("Game A"));

    // Disable recap via settings -> cached recap MUST be invalidated immediately!
    let (set_off, _) = api_post(
        &router,
        "tok",
        "/api/v2/settings",
        json!({"session_recap_enabled": false}),
    )
    .await;
    assert_eq!(set_off, 200);
    assert!(
        app.sse.last_session_recap().is_none(),
        "disabling session_recap_enabled must invalidate cached recap"
    );
    let (off_status, _) = api_get(&router, "tok", "/api/v2/sessions/recap").await;
    assert_eq!(off_status, 404);

    // Test 4: Game B stops while recaps are off, then recaps are re-enabled ->
    //         GET /api/v2/sessions/recap MUST NEVER return Game A's recap for Game B's newer stop!
    let lb = start_game_retry(&app, 1, &gids[1]).unwrap();
    let lidb = lb["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(
        || app.is_session_finalized(&lidb) && app.registry.is_empty(),
        Duration::from_secs(5),
    ));
    let _ = drain_sse(&mut sub.rx);
    let (set_on2, _) = api_post(
        &router,
        "tok",
        "/api/v2/settings",
        json!({"session_recap_enabled": true}),
    )
    .await;
    assert_eq!(set_on2, 200);

    let (stale_status, _) = api_get(&router, "tok", "/api/v2/sessions/recap").await;
    assert_eq!(
        stale_status, 404,
        "must NEVER return previous Game A's recap after newer Game B stop suppressed recaps"
    );
    let (stale_q_status, _) = api_get(
        &router,
        "tok",
        &format!("/api/v2/sessions/recap?launch_id={lidb}"),
    )
    .await;
    assert_eq!(stale_q_status, 404);

    // Earlier launch `lid2` ran with track_session_history=true & session_recap_enabled=false
    // (so it is in `history`), then newer launches ran and recaps were re-enabled:
    // querying `?launch_id=<lid2>` MUST STILL return 404 (never leak a recap-suppressed launch).
    let (earlier_suppressed_status, _) = api_get(
        &router,
        "tok",
        &format!("/api/v2/sessions/recap?launch_id={lid2}"),
    )
    .await;
    assert_eq!(
        earlier_suppressed_status, 404,
        "earlier recap-suppressed launch must remain 404 even when queried by launch_id after later launches"
    );

    // Test 5: Deduplication of concurrent SSE + polling delivery by `launch_id`.
    let dedup_payload = json!({"launch_id": "dup-lid-1", "name": "Dup Game"});
    assert!(app.sse.publish_session_recap_once(dedup_payload.clone()));
    assert!(!app.sse.publish_session_recap_once(dedup_payload));
    let dedup_msgs = drain_sse(&mut sub.rx);
    assert_eq!(
        dedup_msgs
            .iter()
            .filter(|m| m.kind == "session.recap")
            .count(),
        1,
        "duplicate session.recap for same launch_id must be suppressed"
    );

    app.sse.session_event(
        &app.registry,
        &app.data_dir,
        SessionEventParams {
            kind: "stopped",
            launch_id: "dup-stop-1",
            game_name: "Dup Game",
            exit_code: Some(0),
            seconds: Some(5),
            timed_out: Some(false),
        },
    );
    app.sse.session_event(
        &app.registry,
        &app.data_dir,
        SessionEventParams {
            kind: "stopped",
            launch_id: "dup-stop-1",
            game_name: "Dup Game",
            exit_code: Some(0),
            seconds: Some(5),
            timed_out: Some(false),
        },
    );
    let (_, run_body) = api_get(&router, "tok", "/api/v2/running?after=0").await;
    let dup_stops = run_body["events"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|e| e["kind"] == json!("stopped") && e["launch_id"] == json!("dup-stop-1"))
        .count();
    assert_eq!(dup_stops, 1, "stopped events must deduplicate by launch_id");

    // Test 6: `update_session_recap_for_launch` updates ONLY matching launch_id (Package C contract).
    assert!(
        app.sse
            .update_session_recap_for_launch("dup-lid-1", |recap| {
                recap["vault"] = json!({"status": "saved", "snapshot_id": "snap-9"});
            })
    );
    assert_eq!(
        app.sse.last_session_recap().unwrap()["vault"]["status"],
        json!("saved")
    );
    assert!(
        !app.sse
            .update_session_recap_for_launch("other-lid", |recap| {
                recap["vault"] = json!({"status": "wrong"});
            })
    );
    assert_eq!(
        app.sse.last_session_recap().unwrap()["vault"]["status"],
        json!("saved")
    );

    // Test 7: the newest history row is Game B's, which ran with recaps off, so the
    // post-restart history fallback MUST NOT serve a recap for it (RH-124). The
    // suppression flag is persisted with the row because the in-memory suppression
    // set does not survive the restart.
    let restarted_app = AppState::new(
        Some(tmp.path().join("data")),
        repo_root(),
        Some("tok".into()),
    );
    let restarted_router = build_router(HttpState::new(Arc::clone(&restarted_app), None));
    let restarted_state = restarted_app.load_state().unwrap();
    let newest = restarted_state["history"]
        .as_array()
        .and_then(|a| a.last())
        .cloned()
        .expect("re-enabled recaps must still record history");
    assert_eq!(newest["launch_id"], json!(lidb));
    assert_eq!(
        newest["recap_suppressed"],
        json!(true),
        "a session recorded with recaps off must carry the persisted suppression flag"
    );
    let (fb_s, _) = api_get(&restarted_router, "tok", "/api/v2/sessions/recap").await;
    assert_eq!(
        fb_s, 404,
        "a recap-suppressed session must never be served from history after a restart"
    );
    let (fb_q_s, _) = api_get(
        &restarted_router,
        "tok",
        &format!("/api/v2/sessions/recap?launch_id={lidb}"),
    )
    .await;
    assert_eq!(
        fb_q_s, 404,
        "?launch_id must not serve a suppressed launch from history either"
    );

    // An eligible session still falls back correctly, and reports `game_missing`.
    restarted_app
        .transact_state(|st| {
            st["history"].as_array_mut().unwrap().push(json!({
                "launch_id": "fb-eligible-1",
                "game_id": gids[0],
                "game": "Game A",
                "platform": "PC",
                "seconds": 5,
                "exit_code": 0,
                "timed_out": false,
                "outcome": "clean",
                "recap_suppressed": false,
            }));
            Ok(())
        })
        .unwrap();
    let (fb2_s, fb2_body) = api_get(&restarted_router, "tok", "/api/v2/sessions/recap").await;
    assert_eq!(fb2_s, 200);
    assert_eq!(fb2_body["partial"], json!(true));
    assert_eq!(fb2_body["game_missing"], json!(false));

    restarted_app
        .transact_state(|st| {
            st["games"] = json!([]);
            Ok(())
        })
        .unwrap();
    let (fb3_s, fb3_body) = api_get(&restarted_router, "tok", "/api/v2/sessions/recap").await;
    assert_eq!(fb3_s, 200);
    assert_eq!(fb3_body["partial"], json!(true));
    assert_eq!(fb3_body["game_missing"], json!(true));
}

#[tokio::test]
async fn a2_explicit_folder_mode_non_opener_wrapper_tracks_child_in_install_dir() {
    let tmp = TempDir::new().unwrap();
    let app = AppState::new(
        Some(tmp.path().join("data")),
        repo_root(),
        Some("tok".into()),
    );

    let wrapper_bin = copy_controlled_bin(&tmp.path().join("wrap_dir").join("custom_launcher"));
    let install_dir = tmp.path().join("install_dir");
    let game_bin = copy_controlled_bin(&install_dir.join("obx_folder_game"));

    let wrapper_done = tmp.path().join("w_done.sig");
    let child_ready = tmp.path().join("c_ready.sig");
    let child_go = tmp.path().join("c_go.sig");
    let save_file = tmp.path().join("folder_save.dat");

    let launch_cmd = format!(
        "{} --done-file {} --wrapper-spawn {} --wrapper-cwd {} -- --ready-file {} --wait-file {} --save-file {} --save-content FOLDER_SAVE",
        shell_quote(&wrapper_bin),
        shell_quote(&wrapper_done),
        shell_quote(&game_bin),
        shell_quote(&install_dir),
        shell_quote(&child_ready),
        shell_quote(&child_go),
        shell_quote(&save_file),
    );
    let gids = seed_state(
        &app,
        vec![json!({
            "name": "Folder Mode Game",
            "platform": "PC",
            "path": wrapper_bin.to_string_lossy(),
            "install_dir": install_dir.to_string_lossy(),
            "launch": launch_cmd,
            "tracking_mode": "folder",
        })],
        json!({"track_session_history": true}),
    );

    let saw_save: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));
    let ss = Arc::clone(&saw_save);
    let sf = save_file.clone();
    app.set_post_session_hook(Arc::new(move |_app, ev| {
        assert_eq!(ev.outcome.kind, SessionExitKind::TrackedClose);
        *ss.lock().unwrap() = fs::read_to_string(&sf).ok();
        None
    }));

    let launched = start_game_with_options_retry(
        &app,
        0,
        &gids[0],
        LaunchOptions {
            extra_args: Vec::new(),
            tracking_policy: Some(fast_tracking_policy(10000, 60, None)),
        },
    )
    .unwrap();
    let lid = launched["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_for_file(&wrapper_done, Duration::from_secs(5)));
    assert!(wait_for_file(&child_ready, Duration::from_secs(5)));
    std::thread::sleep(Duration::from_millis(80));
    assert!(app.registry.lock().running.contains_key(&lid));

    touch_signal(&child_go);
    assert!(wait_until(
        || app.is_session_finalized(&lid) && app.registry.is_empty(),
        Duration::from_secs(5),
    ));
    assert_eq!(saw_save.lock().unwrap().as_deref(), Some("FOLDER_SAVE"));
}
