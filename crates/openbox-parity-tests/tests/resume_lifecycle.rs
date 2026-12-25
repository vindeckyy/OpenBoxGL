//! End-to-end Quick Resume lifecycle integration tests (Work Package B wired into Package A).
//!
//! Exercises the real single launch path in `openbox_emulators::launch_engine`, the real
//! HTTP routes in `openbox_http`, real controlled POSIX emulator fixtures (RetroArch & MAME),
//! and real Flatpak RetroArch/MAME probes when installed on the host.

#![cfg(unix)]

use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::process::Command;
use std::sync::Arc;
use std::time::{Duration, Instant};

use axum::body::Body;
use axum::http::{Method, Request, StatusCode};
use http_body_util::BodyExt;
use openbox_emulators::defs::load_adapters;
use openbox_emulators::resume::{
    GENERATIONS_DIRNAME, MOMENTS_DIRNAME, STATE_META, discard_resume_state, emulator_fingerprint,
    inject_resume_args, load_meta, state_dir_for,
};
use openbox_emulators::{
    LaunchOptions, control_game_session, start_game, start_game_with_extra_args,
    start_game_with_resume,
};
use openbox_http::{HttpState, build_router};
use openbox_runtime::AppState;
use serde_json::{Value, json};
use tower::ServiceExt;

fn wait_until(timeout: Duration, mut predicate: impl FnMut() -> bool) -> bool {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if predicate() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(15));
    }
    predicate()
}

fn write_executable(path: &Path, script: &str) {
    let parent = path.parent().expect("executable path has parent");
    let fname = path.file_name().unwrap().to_string_lossy();
    let tmp = parent.join(format!(".{fname}.{}.tmp", std::process::id()));
    fs::write(&tmp, script).unwrap();
    fs::set_permissions(&tmp, fs::Permissions::from_mode(0o755)).unwrap();
    fs::rename(&tmp, path).unwrap();
}

async fn http_json(
    router: &axum::Router,
    method: Method,
    uri: &str,
    body: Option<Value>,
) -> (StatusCode, Value) {
    let mut req = Request::builder()
        .method(method)
        .uri(uri)
        .header("X-OpenBox-Token", "tok-b-life")
        .header("Host", "127.0.0.1:8765");
    let body_bytes = if let Some(b) = body {
        req = req.header("Content-Type", "application/json");
        Body::from(b.to_string())
    } else {
        Body::empty()
    };
    let resp = router
        .clone()
        .oneshot(req.body(body_bytes).unwrap())
        .await
        .unwrap();
    let status = resp.status();
    let bytes = resp.into_body().collect().await.unwrap().to_bytes();
    let val = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
    (status, val)
}

fn write_ra_adapter_def(root: &Path, exe: &Path) {
    let defs_dir = root.join("emulator_defs");
    fs::create_dir_all(&defs_dir).unwrap();
    let yaml = format!(
        concat!(
            "schema_version: 2\n",
            "adapter_id: test-ra-life\n",
            "emulator_id: org.libretro.RetroArch\n",
            "label: RetroArch (Controlled)\n",
            "platform: SNES\n",
            "extensions: [sfc]\n",
            "native_exe: \"{exe}\"\n",
            "native_exe_windows: \"{exe}\"\n",
            "native_exe_macos: \"{exe}\"\n",
            "flatpak_app_id: \"\"\n",
            "retroarch_core: snes9x_libretro.so\n",
            "startup_args: [\"-L\", \"{{retroarch_core}}\", \"{{path}}\"]\n",
            "recommended: true\n",
            "priority: 10\n",
            "executable_patterns: []\n",
            "state:\n",
            "  kind: retroarch\n",
            "  template: \"--appendconfig {{state_config}}\"\n",
            "  capture: \"--appendconfig {{state_config}}\"\n",
            "  glob: \"*.state*\"\n",
        ),
        exe = exe.to_string_lossy().replace('\\', "\\\\")
    );
    fs::write(defs_dir.join("test-ra-life.yaml"), yaml).unwrap();
}

fn write_mame_adapter_def(root: &Path, exe: &Path) {
    let defs_dir = root.join("emulator_defs");
    fs::create_dir_all(&defs_dir).unwrap();
    let yaml = format!(
        concat!(
            "schema_version: 2\n",
            "adapter_id: test-mame-life\n",
            "emulator_id: org.mamedev.MAME\n",
            "label: MAME (Controlled)\n",
            "platform: Arcade\n",
            "extensions: [zip]\n",
            "native_exe: \"{exe}\"\n",
            "native_exe_windows: \"{exe}\"\n",
            "native_exe_macos: \"{exe}\"\n",
            "flatpak_app_id: \"\"\n",
            "startup_args: [\"{{path}}\"]\n",
            "recommended: true\n",
            "priority: 10\n",
            "executable_patterns: []\n",
            "state:\n",
            "  kind: adapter-cli\n",
            "  template: \"-autosave -state_directory {{state_dir}} -state {{state_name}}\"\n",
            "  capture: \"-autosave -state_directory {{state_dir}}\"\n",
            "  glob: \"**/*.sta\"\n",
        ),
        exe = exe.to_string_lossy().replace('\\', "\\\\")
    );
    fs::write(defs_dir.join("test-mame-life.yaml"), yaml).unwrap();
}

/// Controlled POSIX RetroArch emulator script driven by control files in `ctrl_dir`:
/// - `mode`: "clean" (exit 0), "fail" (write corrupt auto state and exit 1), "wait" (block until `release` exists)
/// - `payload`: bytes to write to `<savestate_directory>/<rom_stem>.state.auto`
/// - Records `last_argv.txt`, `last_cfg.txt`, `loaded_state.txt`, `spawn_count.txt`.
fn write_controlled_retroarch(exe: &Path, ctrl_dir: &Path) {
    let script = format!(
        r#"#!/bin/sh
set -eu
CTRL={ctrl:?}
echo "1" >> "$CTRL/spawn_count.txt"
printf '%s\n' "$@" > "$CTRL/last_argv.txt"

CFG=""
ROM=""
prev=""
for arg in "$@"; do
    if [ "$prev" = "--appendconfig" ]; then
        CFG="$arg"
        prev=""
        continue
    fi
    case "$arg" in
        -s|--save)
            echo "FORBIDDEN_SRAM_FLAG" > "$CTRL/error.txt"
            exit 99
            ;;
        --appendconfig)
            prev="--appendconfig"
            ;;
        --appendconfig=*)
            CFG="${{arg#--appendconfig=}}"
            ;;
        *)
            ROM="$arg"
            ;;
    esac
done

STEM="$(basename "$ROM")"
STEM="${{STEM%.*}}"

# Resolve the last config in a pipe-separated --appendconfig list (RetroArch precedence).
LAST_CFG="${{CFG##*|}}"
STATE_DIR=""
AUTO_LOAD="false"
AUTO_SAVE="false"
if [ -n "$LAST_CFG" ] && [ -f "$LAST_CFG" ]; then
    cp "$LAST_CFG" "$CTRL/last_cfg.txt"
    if grep -q "network_cmd_enable" "$LAST_CFG"; then
        echo "FORBIDDEN_NETWORK_CMD" > "$CTRL/error.txt"
        exit 98
    fi
    STATE_DIR="$(sed -n 's/^savestate_directory = "\(.*\)"$/\1/p' "$LAST_CFG" | tail -n1)"
    AUTO_LOAD="$(sed -n 's/^savestate_auto_load = "\(.*\)"$/\1/p' "$LAST_CFG" | tail -n1)"
    AUTO_SAVE="$(sed -n 's/^savestate_auto_save = "\(.*\)"$/\1/p' "$LAST_CFG" | tail -n1)"
fi

if [ "$AUTO_LOAD" = "true" ] && [ -n "$STATE_DIR" ] && [ -f "$STATE_DIR/$STEM.state.auto" ]; then
    cp "$STATE_DIR/$STEM.state.auto" "$CTRL/loaded_state.txt"
else
    rm -f "$CTRL/loaded_state.txt"
fi

MODE="clean"
[ -f "$CTRL/mode" ] && MODE="$(cat "$CTRL/mode")"

if [ "$MODE" = "wait" ]; then
    touch "$CTRL/ready"
    while [ ! -f "$CTRL/release" ]; do
        sleep 0.02
    done
fi

if [ -n "$STATE_DIR" ] && [ "$AUTO_SAVE" = "true" ]; then
    mkdir -p "$STATE_DIR"
    if [ "$MODE" = "fail" ]; then
        printf 'CORRUPT-PARTIAL-CRASH-BYTES' > "$STATE_DIR/$STEM.state.auto"
        exit 1
    fi
    PAYLOAD="RA-AUTO-STATE"
    [ -f "$CTRL/payload" ] && PAYLOAD="$(cat "$CTRL/payload")"
    printf '%s' "$PAYLOAD" > "$STATE_DIR/$STEM.state.auto"
    # Always write a newer PNG thumbnail beside the state to prove thumbnails are never promoted.
    printf '\211PNG\r\n\032\nTHUMBNAIL' > "$STATE_DIR/$STEM.state.auto.png"
fi
exit 0
"#,
        ctrl = ctrl_dir.to_string_lossy()
    );
    write_executable(exe, &script);
}

/// Controlled POSIX MAME script proving Clean Boot vs Explicit Slot Load (`-state`).
fn write_controlled_mame(exe: &Path, ctrl_dir: &Path) {
    let script = format!(
        r#"#!/bin/sh
set -eu
CTRL={ctrl:?}
echo "1" >> "$CTRL/spawn_count.txt"
printf '%s\n' "$@" > "$CTRL/last_argv.txt"

STATE_DIR=""
STATE_SLOT=""
AUTOSAVE="0"
MACHINE=""
prev=""
for arg in "$@"; do
    if [ "$prev" = "-state_directory" ]; then
        STATE_DIR="$arg"
        prev=""
        continue
    elif [ "$prev" = "-state" ]; then
        STATE_SLOT="$arg"
        prev=""
        continue
    elif [ "$prev" = "-rompath" ]; then
        prev=""
        continue
    fi
    case "$arg" in
        -state_directory|-state|-rompath)
            prev="$arg"
            ;;
        -autosave)
            AUTOSAVE="1"
            ;;
        *)
            MACHINE="$arg"
            ;;
    esac
done
MACHINE="$(basename "$MACHINE")"
MACHINE="${{MACHINE%.*}}"

# Record whether auto.sta existed at boot (MAME -autosave would auto-load it if present!).
if [ -n "$STATE_DIR" ] && [ -f "$STATE_DIR/$MACHINE/auto.sta" ]; then
    echo "PRESENT" > "$CTRL/auto_at_boot.txt"
else
    echo "ABSENT" > "$CTRL/auto_at_boot.txt"
fi

if [ -n "$STATE_SLOT" ] && [ -n "$STATE_DIR" ] && [ -f "$STATE_DIR/$MACHINE/$STATE_SLOT.sta" ]; then
    cp "$STATE_DIR/$MACHINE/$STATE_SLOT.sta" "$CTRL/loaded_slot.txt"
else
    rm -f "$CTRL/loaded_slot.txt"
fi

if [ "$AUTOSAVE" = "1" ] && [ -n "$STATE_DIR" ]; then
    mkdir -p "$STATE_DIR/$MACHINE"
    PAYLOAD="MAME-AUTO-STATE"
    [ -f "$CTRL/payload" ] && PAYLOAD="$(cat "$CTRL/payload")"
    printf '%s' "$PAYLOAD" > "$STATE_DIR/$MACHINE/auto.sta"
fi
exit 0
"#,
        ctrl = ctrl_dir.to_string_lossy()
    );
    write_executable(exe, &script);
}

#[tokio::test]
async fn b1_b2_b3_b4_retroarch_end_to_end_play_capture_recap_resume_and_conflict() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    fs::write(root.join("index.html"), "<!doctype html>").unwrap();
    let ctrl = root.join("ctrl");
    fs::create_dir_all(&ctrl).unwrap();
    let fake_ra = root.join("fake_retroarch.sh");
    write_controlled_retroarch(&fake_ra, &ctrl);
    write_ra_adapter_def(root, &fake_ra);

    let rom = root.join("Chrono Trigger.sfc");
    fs::write(&rom, b"SNES-ROM").unwrap();
    // Plant an untouched SRAM file next to the ROM to verify it is never touched.
    let sram = root.join("Chrono Trigger.srm");
    fs::write(&sram, b"ORIGINAL-SRAM-SAVE").unwrap();

    let app = AppState::new(
        Some(root.join("data")),
        root.to_path_buf(),
        Some("tok-b-life".to_owned()),
    );
    let mut st = openbox_core::default_state();
    st["settings"]["state_retention"] = json!(3);
    st["emulator_settings"] = json!({
        "retroarch": {
            "managed": true,
            "global": {
                "display_mode": "windowed",
                "run_ahead": 2,
                "rewind": true
            }
        }
    });
    st["games"] = json!([
        {
            "game_id": "g-ra-life-1",
            "name": "Chrono Trigger",
            "platform": "SNES",
            "path": rom.to_string_lossy(),
            "emulator_adapter_id": "test-ra-life",
        }
    ]);
    app.store.save(&st).unwrap();
    let router = build_router(HttpState::new(Arc::clone(&app), None));
    let gid = "g-ra-life-1";

    // 1. Clean Play via single launch path (`start_game`) -> captures generation 1.
    fs::write(ctrl.join("payload"), b"RA-GEN-1-BYTES").unwrap();
    let launched1 = start_game(&app, 0, gid).unwrap();
    assert_eq!(launched1["resumed_from_state"], json!(false));
    let lid1 = launched1["launch_id"].as_str().unwrap().to_owned();
    assert!(
        wait_until(Duration::from_secs(5), || app.is_session_finalized(&lid1)),
        "clean play session must finalize"
    );

    assert!(
        !ctrl.join("error.txt").exists(),
        "fake RetroArch flagged forbidden flag: {:?}",
        fs::read_to_string(ctrl.join("error.txt"))
    );
    assert_eq!(
        fs::read(&sram).unwrap(),
        b"ORIGINAL-SRAM-SAVE",
        "SRAM must never be touched"
    );
    let cfg1 = fs::read_to_string(ctrl.join("last_cfg.txt")).unwrap();
    assert!(cfg1.contains("savestate_auto_save = \"true\""));
    assert!(cfg1.contains("savestate_auto_load = \"false\""));
    assert!(
        cfg1.contains("run_ahead_frames = \"2\"") && cfg1.contains("rewind_enable = \"true\""),
        "managed RetroArch settings must be merged cleanly into resume.cfg: {cfg1}"
    );
    assert!(!ctrl.join("loaded_state.txt").exists());

    // Verify atomic generation-first commit & thumbnail exclusion.
    let state_now = app.load_state().unwrap();
    let game_now = &state_now["games"][0];
    let meta1 = load_meta(game_now, &app.data_dir).expect("state.json must exist after clean exit");
    let cap1 = meta1["capture_id"].as_str().unwrap().to_owned();
    let file1 = meta1["file"].as_str().unwrap().to_owned();
    assert!(file1.starts_with(&format!("{GENERATIONS_DIRNAME}/")));
    assert!(file1.ends_with(".state"), "must promote .state not .png");
    let sdir = state_dir_for(game_now, &app.data_dir).unwrap();
    assert_eq!(fs::read(sdir.join(&file1)).unwrap(), b"RA-GEN-1-BYTES");
    assert!(
        !sdir.join("Chrono Trigger.state.auto").exists(),
        "scratch auto file must be cleaned up after atomic state.json commit"
    );

    // Verify session.recap exposes checkpoint outcome per C2 schema.
    let (recap_status, recap_val) = http_json(
        &router,
        Method::GET,
        &format!("/api/v2/sessions/recap?launch_id={lid1}"),
        None,
    )
    .await;
    assert_eq!(recap_status, StatusCode::OK, "recap: {recap_val}");
    assert_eq!(recap_val["resume_state_available"], json!(true));
    assert_eq!(recap_val["checkpoint"]["status"], json!("saved"));
    assert_eq!(recap_val["checkpoint"]["capture_id"], json!(cap1));

    // 2. Explicit Resume via `POST /api/v2/resume` with matching `expected_capture_id`.
    fs::write(ctrl.join("payload"), b"RA-GEN-2-BYTES").unwrap();
    let (res_code, res_body) = http_json(
        &router,
        Method::POST,
        "/api/v2/resume",
        Some(json!({"game_id": gid, "expected_capture_id": cap1})),
    )
    .await;
    assert_eq!(res_code, StatusCode::OK, "resume body: {res_body}");
    assert_eq!(res_body["resumed_from_state"], json!(true));
    assert_eq!(res_body["capture_id"], json!(cap1));
    let lid2 = res_body["launch_id"].as_str().unwrap().to_owned();
    assert!(
        wait_until(Duration::from_secs(5), || app.is_session_finalized(&lid2)),
        "explicit resume session must finalize"
    );

    let cfg2 = fs::read_to_string(ctrl.join("last_cfg.txt")).unwrap();
    assert!(cfg2.contains("savestate_auto_load = \"true\""));
    assert_eq!(
        fs::read(ctrl.join("loaded_state.txt")).unwrap(),
        b"RA-GEN-1-BYTES",
        "explicit resume must load exact staged generation 1 bytes"
    );

    let meta2 = load_meta(game_now, &app.data_dir).unwrap();
    let cap2 = meta2["capture_id"].as_str().unwrap().to_owned();
    assert_ne!(cap2, cap1);
    assert_eq!(
        fs::read(sdir.join(meta2["file"].as_str().unwrap())).unwrap(),
        b"RA-GEN-2-BYTES"
    );
    assert!(
        sdir.join(&file1).is_file(),
        "state_retention=3 must keep previous generation on disk"
    );

    // 3. Stale `expected_capture_id` (cap1 after cap2 committed) -> 409 without spawning!
    let spawns_before = fs::read_to_string(ctrl.join("spawn_count.txt"))
        .unwrap()
        .lines()
        .count();
    let (stale_code, stale_body) = http_json(
        &router,
        Method::POST,
        "/api/v2/resume",
        Some(json!({"game_id": gid, "expected_capture_id": cap1})),
    )
    .await;
    assert_eq!(stale_code, StatusCode::CONFLICT, "stale body: {stale_body}");
    assert_eq!(stale_body["code"], json!("RESUME_CAPTURE_CHANGED"));
    let spawns_after = fs::read_to_string(ctrl.join("spawn_count.txt"))
        .unwrap()
        .lines()
        .count();
    assert_eq!(
        spawns_after, spawns_before,
        "409 conflict must NEVER spawn the emulator"
    );
}

#[tokio::test]
async fn b3_unclean_exit_and_forced_kill_preserve_last_good_capture() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    fs::write(root.join("index.html"), "<!doctype html>").unwrap();
    let ctrl = root.join("ctrl");
    fs::create_dir_all(&ctrl).unwrap();
    let fake_ra = root.join("fake_retroarch.sh");
    write_controlled_retroarch(&fake_ra, &ctrl);
    write_ra_adapter_def(root, &fake_ra);

    let rom = root.join("Metroid.sfc");
    fs::write(&rom, b"ROM").unwrap();

    let app = AppState::new(
        Some(root.join("data")),
        root.to_path_buf(),
        Some("tok-b-life".to_owned()),
    );
    let mut st = openbox_core::default_state();
    st["games"] = json!([
        {
            "game_id": "g-ra-preserve",
            "name": "Super Metroid",
            "platform": "SNES",
            "path": rom.to_string_lossy(),
            "emulator_adapter_id": "test-ra-life",
        }
    ]);
    app.store.save(&st).unwrap();
    let router = build_router(HttpState::new(Arc::clone(&app), None));
    let gid = "g-ra-preserve";

    // Clean run 1 establishes known-good checkpoint.
    fs::write(ctrl.join("payload"), b"GOOD-CHECKPOINT-BYTES").unwrap();
    let l1 = start_game(&app, 0, gid).unwrap();
    let lid1 = l1["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(Duration::from_secs(5), || {
        app.is_session_finalized(&lid1)
    }));

    let game = app.load_state().unwrap()["games"][0].clone();
    let good_meta = load_meta(&game, &app.data_dir).unwrap();
    let good_cap = good_meta["capture_id"].as_str().unwrap().to_owned();
    let good_sha = good_meta["sha256"].as_str().unwrap().to_owned();
    let good_file = good_meta["file"].as_str().unwrap().to_owned();
    let sdir = state_dir_for(&game, &app.data_dir).unwrap();

    // Run 2 crashes (exit 1) after writing corrupt partial bytes into `.state.auto`.
    fs::write(ctrl.join("mode"), b"fail").unwrap();
    let l2 = start_game(&app, 0, gid).unwrap();
    let lid2 = l2["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(Duration::from_secs(5), || {
        app.is_session_finalized(&lid2)
    }));

    let meta_after_crash = load_meta(&game, &app.data_dir).unwrap();
    assert_eq!(meta_after_crash["capture_id"], json!(good_cap));
    assert_eq!(meta_after_crash["sha256"], json!(good_sha));
    assert_eq!(
        fs::read(sdir.join(&good_file)).unwrap(),
        b"GOOD-CHECKPOINT-BYTES"
    );

    let (rc_status, rc_val) = http_json(
        &router,
        Method::GET,
        &format!("/api/v2/sessions/recap?launch_id={lid2}"),
        None,
    )
    .await;
    assert_eq!(rc_status, StatusCode::OK);
    assert_eq!(rc_val["checkpoint"]["status"], json!("skipped"));
    assert_eq!(rc_val["checkpoint"]["reason"], json!("unconfirmed-session"));
    assert_eq!(rc_val["checkpoint"]["from_this_launch"], json!(false));
    assert_eq!(rc_val["checkpoint"]["preserved_previous"], json!(true));

    // Run 3 is force-killed (`SIGKILL` via control_game_session) while live.
    fs::write(ctrl.join("mode"), b"wait").unwrap();
    let _ = fs::remove_file(ctrl.join("ready"));
    let _ = fs::remove_file(ctrl.join("release"));
    let l3 = start_game(&app, 0, gid).unwrap();
    let lid3 = l3["launch_id"].as_str().unwrap().to_owned();
    assert!(
        wait_until(Duration::from_secs(5), || ctrl.join("ready").exists()),
        "controlled emulator must reach ready barrier"
    );
    // Also prove active-session 409 conflict under launch reservation!
    let (active_code, active_body) = http_json(
        &router,
        Method::POST,
        "/api/v2/resume",
        Some(json!({"game_id": gid, "expected_capture_id": good_cap})),
    )
    .await;
    assert_eq!(active_code, StatusCode::CONFLICT);
    assert_eq!(active_body["code"], json!("LAUNCH_ALREADY_ACTIVE"));

    control_game_session(&app, &lid3, "kill").unwrap();
    assert!(wait_until(Duration::from_secs(5), || {
        app.is_session_finalized(&lid3)
    }));

    let meta_after_kill = load_meta(&game, &app.data_dir).unwrap();
    assert_eq!(meta_after_kill["capture_id"], json!(good_cap));
    assert_eq!(
        fs::read(sdir.join(&good_file)).unwrap(),
        b"GOOD-CHECKPOINT-BYTES"
    );
}

#[tokio::test]
async fn b2_b3_mame_end_to_end_clean_boot_vs_explicit_slot_load_and_legacy_auto_guard() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    fs::write(root.join("index.html"), "<!doctype html>").unwrap();
    let ctrl = root.join("ctrl");
    fs::create_dir_all(&ctrl).unwrap();
    let fake_mame = root.join("fake_mame.sh");
    write_controlled_mame(&fake_mame, &ctrl);
    write_mame_adapter_def(root, &fake_mame);

    let rom = root.join("pacman.zip");
    fs::write(&rom, b"PK\x03\x04PACMAN").unwrap();

    let app = AppState::new(
        Some(root.join("data")),
        root.to_path_buf(),
        Some("tok-b-life".to_owned()),
    );
    let mut st = openbox_core::default_state();
    st["games"] = json!([
        {
            "game_id": "g-mame-life",
            "name": "Pac-Man",
            "platform": "Arcade",
            "path": rom.to_string_lossy(),
            "emulator_adapter_id": "test-mame-life",
        }
    ]);
    app.store.save(&st).unwrap();
    let router = build_router(HttpState::new(Arc::clone(&app), None));
    let gid = "g-mame-life";

    // 1. Clean Play #1: no `-state`, `pacman/auto.sta` absent at boot, writes `pacman/auto.sta`.
    fs::write(ctrl.join("payload"), b"MAME-GEN-1").unwrap();
    let l1 = start_game(&app, 0, gid).unwrap();
    let lid1 = l1["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(Duration::from_secs(5), || {
        app.is_session_finalized(&lid1)
    }));
    let argv1 = fs::read_to_string(ctrl.join("last_argv.txt")).unwrap();
    assert!(argv1.contains("-autosave"));
    assert!(argv1.contains("-state_directory"));
    assert!(!argv1.lines().any(|l| l == "-state"));
    assert_eq!(
        fs::read_to_string(ctrl.join("auto_at_boot.txt"))
            .unwrap()
            .trim(),
        "ABSENT"
    );

    let game = app.load_state().unwrap()["games"][0].clone();
    let sdir = state_dir_for(&game, &app.data_dir).unwrap();
    let m1 = load_meta(&game, &app.data_dir).unwrap();
    assert_eq!(m1["machine"], json!("pacman"));
    assert!(
        !sdir.join("pacman/auto.sta").exists(),
        "scratch pacman/auto.sta must be cleaned up after generation commit"
    );

    // 2. Clean Play #2: STILL boots clean (`auto.sta` ABSENT at boot, never auto-loads Gen 1!).
    fs::write(ctrl.join("payload"), b"MAME-GEN-2").unwrap();
    let l2 = start_game(&app, 0, gid).unwrap();
    let lid2 = l2["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(Duration::from_secs(5), || {
        app.is_session_finalized(&lid2)
    }));
    assert_eq!(
        fs::read_to_string(ctrl.join("auto_at_boot.txt"))
            .unwrap()
            .trim(),
        "ABSENT",
        "second Clean Play must boot clean without auto-loading previous state"
    );
    let m2 = load_meta(&game, &app.data_dir).unwrap();
    let cap2 = m2["capture_id"].as_str().unwrap().to_owned();
    assert_eq!(
        fs::read(sdir.join(m2["file"].as_str().unwrap())).unwrap(),
        b"MAME-GEN-2"
    );

    // 3. Explicit Resume via `POST /api/v2/resume`: stages `pacman/openbox-resume.sta`, passes `-state`.
    fs::write(ctrl.join("payload"), b"MAME-GEN-3").unwrap();
    let (r_code, r_body) = http_json(
        &router,
        Method::POST,
        "/api/v2/resume",
        Some(json!({"game_id": gid, "expected_capture_id": cap2})),
    )
    .await;
    assert_eq!(r_code, StatusCode::OK, "mame resume: {r_body}");
    let lid3 = r_body["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(Duration::from_secs(5), || {
        app.is_session_finalized(&lid3)
    }));
    let argv3 = fs::read_to_string(ctrl.join("last_argv.txt")).unwrap();
    assert!(argv3.lines().any(|l| l == "-state"));
    assert!(argv3.lines().any(|l| l == "openbox-resume"));
    assert_eq!(
        fs::read(ctrl.join("loaded_slot.txt")).unwrap(),
        b"MAME-GEN-2",
        "explicit MAME resume must load exact staged generation 2 bytes"
    );
    let m3 = load_meta(&game, &app.data_dir).unwrap();
    assert_eq!(
        fs::read(sdir.join(m3["file"].as_str().unwrap())).unwrap(),
        b"MAME-GEN-3"
    );

    // 4. Legacy 3.1 `state.json` directly referencing `pacman/auto.sta`: Clean Play must NOT pass
    // `-autosave` (which would auto-load or clobber the legacy file!).
    fs::create_dir_all(sdir.join("pacman")).unwrap();
    fs::write(sdir.join("pacman/auto.sta"), b"LEGACY-MAME-AUTO").unwrap();
    fs::write(
        sdir.join(STATE_META),
        json!({
            "schema_version": 1,
            "game_id": gid,
            "adapter_id": "test-mame-life",
            "emulator_version": m3["emulator_version"],
            "kind": "adapter-cli",
            "file": "pacman/auto.sta",
            "capture_id": "legacy-cap",
        })
        .to_string(),
    )
    .unwrap();
    let l4 = start_game(&app, 0, gid).unwrap();
    let lid4 = l4["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(Duration::from_secs(5), || {
        app.is_session_finalized(&lid4)
    }));
    let argv4 = fs::read_to_string(ctrl.join("last_argv.txt")).unwrap();
    assert!(
        !argv4.lines().any(|l| l == "-autosave"),
        "Clean Play with legacy active pacman/auto.sta must omit -autosave: {argv4}"
    );
    assert_eq!(
        fs::read(sdir.join("pacman/auto.sta")).unwrap(),
        b"LEGACY-MAME-AUTO"
    );
}

#[tokio::test]
async fn b1_b4_moment_resume_prearmed_and_direct_independent_of_rolling_state() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    fs::write(root.join("index.html"), "<!doctype html>").unwrap();
    let ctrl = root.join("ctrl");
    fs::create_dir_all(&ctrl).unwrap();
    let fake_ra = root.join("fake_retroarch.sh");
    write_controlled_retroarch(&fake_ra, &ctrl);
    write_ra_adapter_def(root, &fake_ra);

    let rom = root.join("Zelda.sfc");
    fs::write(&rom, b"ROM").unwrap();

    let app = AppState::new(
        Some(root.join("data")),
        root.to_path_buf(),
        Some("tok-b-life".to_owned()),
    );
    let mut st = openbox_core::default_state();
    st["games"] = json!([
        {
            "game_id": "g-moment-life",
            "name": "Zelda",
            "platform": "SNES",
            "path": rom.to_string_lossy(),
            "emulator_adapter_id": "test-ra-life",
        }
    ]);
    app.store.save(&st).unwrap();
    let gid = "g-moment-life";
    let game = app.load_state().unwrap()["games"][0].clone();
    let adapters = load_adapters(&app.root_dir, Some(&app.data_dir));
    let adapter = adapters
        .iter()
        .find(|a| a.adapter_id == "test-ra-life")
        .unwrap();
    let sdir = state_dir_for(&game, &app.data_dir).unwrap();
    fs::create_dir_all(sdir.join(MOMENTS_DIRNAME)).unwrap();
    let moment_bytes = b"IMMUTABLE-MOMENT-STATE-BYTES";
    fs::write(sdir.join(MOMENTS_DIRNAME).join("m1.state"), moment_bytes).unwrap();
    // Ensure rolling state does NOT exist!
    let _ = discard_resume_state(&game, &app.data_dir);
    assert!(load_meta(&game, &app.data_dir).is_none());

    // 1. Direct `start_game_with_resume(..., ResumeRequest::Moment { ... })` works without rolling state.
    let moment_meta = json!({
        "immutable": true,
        "adapter_id": "test-ra-life",
        "emulator_version": emulator_fingerprint(Some(adapter)),
        "file": "moments/m1.state",
        "size": moment_bytes.len(),
    });
    fs::write(ctrl.join("payload"), b"POST-MOMENT-NEW-ROLLING").unwrap();
    let l1 = start_game_with_resume(
        &app,
        0,
        gid,
        openbox_emulators::resume::ResumeRequest::Moment {
            moment_id: "m1".to_owned(),
            resume_state: moment_meta,
        },
        LaunchOptions::default(),
    )
    .unwrap();
    assert_eq!(l1["resumed_from_state"], json!(true));
    assert_eq!(l1["state_file"], json!("moments/m1.state"));
    let lid1 = l1["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(Duration::from_secs(5), || {
        app.is_session_finalized(&lid1)
    }));
    assert_eq!(
        fs::read(ctrl.join("loaded_state.txt")).unwrap(),
        moment_bytes
    );

    // 2. Legacy `moments.rs` bridge (`inject_resume_args` + `start_game_with_extra_args`)
    // ALSO loads `moments/m1.state` cleanly without being clobbered by CleanPlay arming!
    let _ = discard_resume_state(&game, &app.data_dir);
    let settings_map = st["settings"].as_object().cloned().unwrap_or_default();
    let profiles = st["profiles"].as_object().cloned().unwrap_or_default();
    let extra = inject_resume_args(
        &game,
        &[],
        &profiles,
        &settings_map,
        &adapters,
        Some("moments/m1.state"),
        &app.data_dir,
        true,
    )
    .unwrap();
    let l2 = start_game_with_extra_args(&app, 0, gid, &extra).unwrap();
    let lid2 = l2["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(Duration::from_secs(5), || {
        app.is_session_finalized(&lid2)
    }));
    let cfg2 = fs::read_to_string(ctrl.join("last_cfg.txt")).unwrap();
    assert!(
        cfg2.contains("savestate_auto_load = \"true\""),
        "pre-armed Moment resume must not be overwritten by CleanPlay: {cfg2}"
    );
    assert_eq!(
        fs::read(ctrl.join("loaded_state.txt")).unwrap(),
        moment_bytes
    );

    // 3. Unavailable Moment MUST refuse cleanly and NEVER fall back to rolling state.
    let bad_moment = json!({
        "immutable": true,
        "adapter_id": "test-ra-life",
        "emulator_version": emulator_fingerprint(Some(adapter)),
        "file": "moments/missing.state",
        "size": 10,
    });
    let err = start_game_with_resume(
        &app,
        0,
        gid,
        openbox_emulators::resume::ResumeRequest::Moment {
            moment_id: "m-missing".to_owned(),
            resume_state: bad_moment,
        },
        LaunchOptions::default(),
    )
    .unwrap_err();
    assert_eq!(err.code, "MOMENT_RESUME_MISSING");

    // 4. Full HTTP `POST /api/v2/moments/resume` unified through `launch_engine::start_game_with_resume`:
    //    - Valid Moment resumes even with rolling state discarded
    //    - Note-only Moment returns 404 MOMENT_RESUME_MISSING without spawning
    //    - Stale Moment returns 409 MOMENT_RESUME_STALE without spawning
    //    - Tampered SHA-256 Moment returns 400 MOMENT_RESUME_INVALID without spawning
    let router = build_router(HttpState::new(Arc::clone(&app), None));
    let moment_sha = openbox_emulators::resume::streaming_sha256_bounded(
        &sdir.join(MOMENTS_DIRNAME).join("m1.state"),
        1024 * 1024,
    )
    .unwrap()
    .0;
    app.transact_state(|st| {
        st["games"][0]["moments"] = json!([
            {
                "moment_id": "mom-http-valid",
                "title": "Before Boss",
                "note": "Check gear",
                "trigger": "manual",
                "created_at": "2026-12-25T00:00:00Z",
                "resume_state": {
                    "immutable": true,
                    "adapter_id": "test-ra-life",
                    "emulator_version": emulator_fingerprint(Some(adapter)),
                    "file": "moments/m1.state",
                    "sha256": moment_sha,
                    "size": moment_bytes.len(),
                }
            },
            {
                "moment_id": "mom-http-note",
                "title": "Note Only",
                "note": "No state attached",
                "trigger": "manual",
                "created_at": "2026-12-25T00:00:00Z",
                "resume_state": Value::Null,
            },
            {
                "moment_id": "mom-http-stale",
                "title": "Old Build",
                "note": "",
                "trigger": "manual",
                "created_at": "2026-12-25T00:00:00Z",
                "resume_state": {
                    "immutable": true,
                    "adapter_id": "test-ra-life",
                    "emulator_version": "older-core-fingerprint",
                    "file": "moments/m1.state",
                    "sha256": moment_sha,
                    "size": moment_bytes.len(),
                }
            },
            {
                "moment_id": "mom-http-corrupt",
                "title": "Corrupt Hash",
                "note": "",
                "trigger": "manual",
                "created_at": "2026-12-25T00:00:00Z",
                "resume_state": {
                    "immutable": true,
                    "adapter_id": "test-ra-life",
                    "emulator_version": emulator_fingerprint(Some(adapter)),
                    "file": "moments/m1.state",
                    "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
                    "size": moment_bytes.len(),
                }
            }
        ]);
        Ok(())
    })
    .unwrap();
    let _ = discard_resume_state(&game, &app.data_dir);
    assert!(load_meta(&game, &app.data_dir).is_none());

    let (ok_code, ok_body) = http_json(
        &router,
        Method::POST,
        "/api/v2/moments/resume",
        Some(json!({"game_id": gid, "moment_id": "mom-http-valid"})),
    )
    .await;
    assert_eq!(ok_code, StatusCode::OK, "moment resume ok: {ok_body}");
    assert_eq!(ok_body["resumed_from_state"], json!(true));
    assert_eq!(ok_body["moment_id"], json!("mom-http-valid"));
    assert_eq!(ok_body["state_file"], json!("moments/m1.state"));
    let lid_http = ok_body["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(Duration::from_secs(5), || {
        app.is_session_finalized(&lid_http)
    }));
    assert_eq!(
        fs::read(ctrl.join("loaded_state.txt")).unwrap(),
        moment_bytes
    );

    let spawns_before = fs::read_to_string(ctrl.join("spawn_count.txt"))
        .unwrap()
        .lines()
        .count();
    let (note_code, note_body) = http_json(
        &router,
        Method::POST,
        "/api/v2/moments/resume",
        Some(json!({"game_id": gid, "moment_id": "mom-http-note"})),
    )
    .await;
    assert_eq!(note_code, StatusCode::NOT_FOUND, "note body: {note_body}");
    assert_eq!(note_body["code"], json!("MOMENT_RESUME_MISSING"));

    let (stale_code, stale_body) = http_json(
        &router,
        Method::POST,
        "/api/v2/moments/resume",
        Some(json!({"game_id": gid, "moment_id": "mom-http-stale"})),
    )
    .await;
    assert_eq!(stale_code, StatusCode::CONFLICT, "stale body: {stale_body}");
    assert_eq!(stale_body["code"], json!("MOMENT_RESUME_STALE"));

    let (corrupt_code, corrupt_body) = http_json(
        &router,
        Method::POST,
        "/api/v2/moments/resume",
        Some(json!({"game_id": gid, "moment_id": "mom-http-corrupt"})),
    )
    .await;
    assert_eq!(
        corrupt_code,
        StatusCode::BAD_REQUEST,
        "corrupt body: {corrupt_body}"
    );
    assert_eq!(corrupt_body["code"], json!("MOMENT_RESUME_INVALID"));

    let spawns_after = fs::read_to_string(ctrl.join("spawn_count.txt"))
        .unwrap()
        .lines()
        .count();
    assert_eq!(
        spawns_after, spawns_before,
        "refused Moment resumes must never spawn the emulator"
    );
}

#[tokio::test]
async fn b1_custom_launch_precedence_refuses_resume_without_rediscovering_adapter() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    fs::write(root.join("index.html"), "<!doctype html>").unwrap();
    let ctrl = root.join("ctrl");
    fs::create_dir_all(&ctrl).unwrap();
    let fake_ra = root.join("fake_retroarch.sh");
    write_controlled_retroarch(&fake_ra, &ctrl);
    write_ra_adapter_def(root, &fake_ra);

    let custom_runner = root.join("custom_runner.sh");
    write_executable(&custom_runner, "#!/bin/sh\nexit 0\n");

    let rom = root.join("EarthBound.sfc");
    fs::write(&rom, b"ROM").unwrap();

    let app = AppState::new(
        Some(root.join("data")),
        root.to_path_buf(),
        Some("tok-b-life".to_owned()),
    );
    let mut st = openbox_core::default_state();
    st["games"] = json!([
        {
            "game_id": "g-custom-prec",
            "name": "EarthBound",
            "platform": "SNES",
            "path": rom.to_string_lossy(),
            "emulator_adapter_id": "test-ra-life",
            "launch": format!("{} {{path}}", custom_runner.to_string_lossy()),
        }
    ]);
    app.store.save(&st).unwrap();
    let router = build_router(HttpState::new(Arc::clone(&app), None));

    let (code, body) = http_json(
        &router,
        Method::POST,
        "/api/v2/resume",
        Some(json!({"game_id": "g-custom-prec"})),
    )
    .await;
    assert_eq!(code, StatusCode::BAD_REQUEST, "body: {body}");
    assert_eq!(body["code"], json!("RESUME_UNSUPPORTED"));
    assert!(
        !ctrl.join("spawn_count.txt").exists(),
        "must never rediscover or spawn RetroArch when custom command won"
    );
}

#[tokio::test]
async fn b4_recap_resume_state_available_is_false_for_corrupt_stale_or_hardcore_state() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    fs::write(root.join("index.html"), "<!doctype html>").unwrap();
    let ctrl = root.join("ctrl");
    fs::create_dir_all(&ctrl).unwrap();
    // Controlled RetroArch that exits cleanly WITHOUT writing a new auto-state when `no_write` exists.
    let fake_ra = root.join("fake_retroarch_noop.sh");
    write_executable(&fake_ra, "#!/bin/sh\nexit 0\n");
    write_ra_adapter_def(root, &fake_ra);

    let rom = root.join("FF6.sfc");
    fs::write(&rom, b"ROM").unwrap();

    let app = AppState::new(
        Some(root.join("data")),
        root.to_path_buf(),
        Some("tok-b-life".to_owned()),
    );
    let mut st = openbox_core::default_state();
    st["games"] = json!([
        {
            "game_id": "g-recap-truth",
            "name": "Final Fantasy VI",
            "platform": "SNES",
            "path": rom.to_string_lossy(),
            "emulator_adapter_id": "test-ra-life",
        }
    ]);
    app.store.save(&st).unwrap();
    let router = build_router(HttpState::new(Arc::clone(&app), None));
    let gid = "g-recap-truth";
    let game = app.load_state().unwrap()["games"][0].clone();
    let adapters = load_adapters(&app.root_dir, Some(&app.data_dir));
    let adapter = adapters
        .iter()
        .find(|a| a.adapter_id == "test-ra-life")
        .unwrap();
    let sdir = state_dir_for(&game, &app.data_dir).unwrap();
    fs::create_dir_all(sdir.join(GENERATIONS_DIRNAME)).unwrap();

    // 1. Corrupt state.json (swapped file bytes / SHA-256 mismatch): recap MUST report false!
    let rel = format!("{GENERATIONS_DIRNAME}/cap-corrupt.state");
    fs::write(sdir.join(&rel), b"TAMPERED-BYTES").unwrap();
    fs::write(
        sdir.join(STATE_META),
        json!({
            "schema_version": 2,
            "game_id": gid,
            "adapter_id": "test-ra-life",
            "emulator_version": emulator_fingerprint(Some(adapter)),
            "kind": "retroarch",
            "slot": "",
            "capture_id": "cap-corrupt",
            "file": rel,
            "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
            "size": 14,
        })
        .to_string(),
    )
    .unwrap();
    let l1 = start_game(&app, 0, gid).unwrap();
    let lid1 = l1["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(Duration::from_secs(5), || {
        app.is_session_finalized(&lid1)
    }));
    let (s1, r1) = http_json(
        &router,
        Method::GET,
        &format!("/api/v2/sessions/recap?launch_id={lid1}"),
        None,
    )
    .await;
    assert_eq!(s1, StatusCode::OK);
    assert_eq!(
        r1["resume_state_available"],
        json!(false),
        "corrupt state.json must report resume_state_available=false in recap: {r1}"
    );

    // 2. Stale state (different emulator_version / core): recap MUST report false!
    let valid_bytes = b"VALID-BYTES-STALE-CORE";
    let valid_sha = openbox_emulators::resume::streaming_sha256_bounded(
        &{
            let p = sdir.join(&rel);
            fs::write(&p, valid_bytes).unwrap();
            p
        },
        1024 * 1024,
    )
    .unwrap()
    .0;
    fs::write(
        sdir.join(STATE_META),
        json!({
            "schema_version": 2,
            "game_id": gid,
            "adapter_id": "test-ra-life",
            "emulator_version": "older-core-build-fingerprint",
            "kind": "retroarch",
            "slot": "",
            "capture_id": "cap-stale",
            "file": rel,
            "sha256": valid_sha,
            "size": valid_bytes.len(),
        })
        .to_string(),
    )
    .unwrap();
    let l2 = start_game(&app, 0, gid).unwrap();
    let lid2 = l2["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(Duration::from_secs(5), || {
        app.is_session_finalized(&lid2)
    }));
    let (s2, r2) = http_json(
        &router,
        Method::GET,
        &format!("/api/v2/sessions/recap?launch_id={lid2}"),
        None,
    )
    .await;
    assert_eq!(s2, StatusCode::OK);
    assert_eq!(
        r2["resume_state_available"],
        json!(false),
        "stale state must report resume_state_available=false in recap: {r2}"
    );

    // 3. Valid matching state, but RetroAchievements Hardcore mode enabled: recap MUST report false!
    fs::write(
        sdir.join(STATE_META),
        json!({
            "schema_version": 2,
            "game_id": gid,
            "adapter_id": "test-ra-life",
            "emulator_version": emulator_fingerprint(Some(adapter)),
            "kind": "retroarch",
            "slot": "",
            "capture_id": "cap-hc",
            "file": rel,
            "sha256": valid_sha,
            "size": valid_bytes.len(),
        })
        .to_string(),
    )
    .unwrap();
    app.transact_state(|st| {
        st["settings"]["ra_hardcore"] = json!(true);
        Ok(())
    })
    .unwrap();
    let l3 = start_game(&app, 0, gid).unwrap();
    let lid3 = l3["launch_id"].as_str().unwrap().to_owned();
    assert!(wait_until(Duration::from_secs(5), || {
        app.is_session_finalized(&lid3)
    }));
    let (s3, r3) = http_json(
        &router,
        Method::GET,
        &format!("/api/v2/sessions/recap?launch_id={lid3}"),
        None,
    )
    .await;
    assert_eq!(s3, StatusCode::OK);
    assert_eq!(
        r3["resume_state_available"],
        json!(false),
        "hardcore-blocked state must report resume_state_available=false in recap: {r3}"
    );
}

#[test]
fn b2_real_flatpak_retroarch_and_mame_flag_probe() {
    let flatpak_ok = Command::new("flatpak")
        .arg("--version")
        .output()
        .is_ok_and(|o| o.status.success());
    if !flatpak_ok {
        return;
    }

    let installed = Command::new("flatpak")
        .args(["list", "--app", "--columns=application"])
        .output()
        .ok()
        .filter(|o| o.status.success())
        .map(|o| String::from_utf8_lossy(&o.stdout).into_owned())
        .unwrap_or_default();

    // 1. Real Flatpak RetroArch probe: verify `-s` is SRAM (`*.srm`), `-S` is savestate,
    // `--appendconfig` is supported, and RetroArch accepts our generated `resume.cfg`.
    if installed
        .lines()
        .any(|l| l.trim() == "org.libretro.RetroArch")
    {
        let help = Command::new("flatpak")
            .args([
                "run",
                "--command=retroarch",
                "org.libretro.RetroArch",
                "--help",
            ])
            .output()
            .expect("flatpak retroarch --help");
        assert!(help.status.success());
        let text = format!(
            "{}\n{}",
            String::from_utf8_lossy(&help.stdout),
            String::from_utf8_lossy(&help.stderr)
        );
        assert!(
            text.contains("-s, --save") && text.contains("*.srm"),
            "RetroArch -s must map to SRAM (*.srm): {text}"
        );
        assert!(
            text.contains("-S, --savestate") && text.contains("*.state"),
            "RetroArch -S must map to savestate (*.state): {text}"
        );
        assert!(
            text.contains("--appendconfig"),
            "RetroArch must support --appendconfig: {text}"
        );

        let tmp = tempfile::tempdir().unwrap();
        let cfg = tmp.path().join("resume.cfg");
        fs::write(
            &cfg,
            format!(
                "savestate_directory = \"{}\"\nsavestate_auto_save = \"true\"\nsavestate_auto_load = \"false\"\n",
                tmp.path().to_string_lossy()
            ),
        )
        .unwrap();
        let ver = Command::new("flatpak")
            .args([
                "run",
                "--command=retroarch",
                "org.libretro.RetroArch",
                "--appendconfig",
                &cfg.to_string_lossy(),
                "--version",
            ])
            .output()
            .expect("flatpak retroarch --appendconfig --version");
        assert!(
            ver.status.success(),
            "RetroArch rejected generated resume.cfg: {}",
            String::from_utf8_lossy(&ver.stderr)
        );
    }

    // 2. Real Flatpak MAME probe: verify `-autosave -state_directory <dir>` vs `-state <slot>`.
    if installed.lines().any(|l| l.trim() == "org.mamedev.MAME") {
        let tmp = tempfile::tempdir().unwrap();
        let dir_str = tmp.path().to_string_lossy().into_owned();

        let clean = Command::new("flatpak")
            .args([
                "run",
                "--command=mame",
                "org.mamedev.MAME",
                "-autosave",
                "-state_directory",
                &dir_str,
                "-showconfig",
            ])
            .output()
            .expect("flatpak mame clean -showconfig");
        assert!(clean.status.success());
        let clean_out = String::from_utf8_lossy(&clean.stdout);
        assert!(
            clean_out
                .lines()
                .any(|l| l.starts_with("autosave") && l.trim_end().ends_with('1')),
            "MAME clean config must enable autosave: {clean_out}"
        );
        assert!(
            clean_out
                .lines()
                .any(|l| l.starts_with("state_directory") && l.contains(&dir_str)),
            "MAME clean config must set state_directory: {clean_out}"
        );
        let clean_state_line = clean_out
            .lines()
            .find(|l| l.starts_with("state "))
            .unwrap_or("");
        assert_eq!(
            clean_state_line.trim(),
            "state",
            "MAME clean play must leave `-state` empty: {clean_state_line}"
        );

        let resume = Command::new("flatpak")
            .args([
                "run",
                "--command=mame",
                "org.mamedev.MAME",
                "-autosave",
                "-state_directory",
                &dir_str,
                "-state",
                "openbox-resume",
                "-showconfig",
            ])
            .output()
            .expect("flatpak mame resume -showconfig");
        assert!(resume.status.success());
        let resume_out = String::from_utf8_lossy(&resume.stdout);
        assert!(
            resume_out
                .lines()
                .any(|l| l.starts_with("state ") && l.trim_end().ends_with("openbox-resume")),
            "MAME explicit resume must bind `-state openbox-resume`: {resume_out}"
        );
    }
}
