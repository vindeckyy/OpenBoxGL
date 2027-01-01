//! End-to-end Rust HTTP parity & integration tests for GitHub issue #101:
//! - Layered ROM platform detection (PSP/PS1/PS2 ISO9660 headers, `/PlayStation/PSP/` folder,
//!   zipped GBA/SNES with `archive_member` + `extract_archive`, MAME `.zip` preservation,
//!   `inspect_archives_on_import = false`).
//! - Settings validation on `POST /api/v2/settings` for `inspect_archives_on_import` and
//!   `relink_moved_on_import`.
//! - Moved-file relinking (`auto`, `ask` + `POST /api/v2/import/relink`, and ambiguous relink
//!   no-duplicate guarantee).
//! - `POST /api/v2/library/reset` (confirm gate, backup, wipe + `redo_imports: true`),
//!   `POST /api/v2/import/run` (`202`), and `GET /api/v2/import/progress` (`200`).

use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};

use axum::Router;
use axum::body::Body;
use http::{Method, Request, StatusCode, header};
use http_body_util::BodyExt;
use openbox_http::{HttpState, build_router};
use openbox_runtime::AppState;
use serde_json::{Value, json};
use tempfile::TempDir;
use tower::ServiceExt;

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap()
        .to_path_buf()
}

fn setup_app(tmp: &TempDir) -> (Router, Arc<AppState>, String) {
    let data_dir = tmp.path().join("data");
    fs::create_dir_all(&data_dir).unwrap();
    let app = AppState::new(Some(data_dir), repo_root(), Some("tok-101-it".to_owned()));
    app.store.save(&openbox_core::default_state()).unwrap();
    let token = app.token.clone();
    let router = build_router(HttpState::new(Arc::clone(&app), None));
    (router, app, token)
}

async fn req_json(
    router: &Router,
    token: &str,
    method: Method,
    uri: &str,
    body: Option<Value>,
) -> (StatusCode, Value) {
    let mut builder = Request::builder()
        .method(method)
        .uri(uri)
        .header(header::HOST, "127.0.0.1:8765")
        .header("X-OpenBox-Token", token);
    let payload = if let Some(val) = body {
        builder = builder.header(header::CONTENT_TYPE, "application/json");
        Body::from(val.to_string())
    } else {
        Body::empty()
    };
    let resp = router
        .clone()
        .oneshot(builder.body(payload).unwrap())
        .await
        .unwrap();
    let status = resp.status();
    let bytes = resp.into_body().collect().await.unwrap().to_bytes();
    let parsed: Value = serde_json::from_slice(&bytes).unwrap();
    (status, parsed)
}

fn crc32(data: &[u8]) -> u32 {
    let mut crc = 0xffff_ffff_u32;
    for &b in data {
        crc ^= u32::from(b);
        for _ in 0..8 {
            crc = if crc & 1 != 0 {
                (crc >> 1) ^ 0xedb8_8320
            } else {
                crc >> 1
            };
        }
    }
    !crc
}

fn write_stored_zip(path: &Path, entries: &[(&str, &[u8])]) {
    let mut out = Vec::new();
    let mut central = Vec::new();
    for &(name, data) in entries {
        let name_b = name.as_bytes();
        let offset = out.len() as u32;
        let crc = crc32(data);
        let len = data.len() as u32;

        // Local file header (method 0 = stored)
        out.extend_from_slice(&0x0403_4b50_u32.to_le_bytes());
        out.extend_from_slice(&20_u16.to_le_bytes());
        out.extend_from_slice(&0_u16.to_le_bytes());
        out.extend_from_slice(&0_u16.to_le_bytes());
        out.extend_from_slice(&0_u16.to_le_bytes());
        out.extend_from_slice(&0_u16.to_le_bytes());
        out.extend_from_slice(&crc.to_le_bytes());
        out.extend_from_slice(&len.to_le_bytes());
        out.extend_from_slice(&len.to_le_bytes());
        out.extend_from_slice(&(name_b.len() as u16).to_le_bytes());
        out.extend_from_slice(&0_u16.to_le_bytes());
        out.extend_from_slice(name_b);
        out.extend_from_slice(data);

        // Central directory header
        central.extend_from_slice(&0x0201_4b50_u32.to_le_bytes());
        central.extend_from_slice(&20_u16.to_le_bytes());
        central.extend_from_slice(&20_u16.to_le_bytes());
        central.extend_from_slice(&0_u16.to_le_bytes());
        central.extend_from_slice(&0_u16.to_le_bytes());
        central.extend_from_slice(&0_u16.to_le_bytes());
        central.extend_from_slice(&0_u16.to_le_bytes());
        central.extend_from_slice(&crc.to_le_bytes());
        central.extend_from_slice(&len.to_le_bytes());
        central.extend_from_slice(&len.to_le_bytes());
        central.extend_from_slice(&(name_b.len() as u16).to_le_bytes());
        central.extend_from_slice(&0_u16.to_le_bytes());
        central.extend_from_slice(&0_u16.to_le_bytes());
        central.extend_from_slice(&0_u16.to_le_bytes());
        central.extend_from_slice(&0_u16.to_le_bytes());
        central.extend_from_slice(&0_u32.to_le_bytes());
        central.extend_from_slice(&offset.to_le_bytes());
        central.extend_from_slice(name_b);
    }
    let cd_offset = out.len() as u32;
    let cd_size = central.len() as u32;
    out.extend_from_slice(&central);

    // End of central directory
    out.extend_from_slice(&0x0605_4b50_u32.to_le_bytes());
    out.extend_from_slice(&0_u16.to_le_bytes());
    out.extend_from_slice(&0_u16.to_le_bytes());
    out.extend_from_slice(&(entries.len() as u16).to_le_bytes());
    out.extend_from_slice(&(entries.len() as u16).to_le_bytes());
    out.extend_from_slice(&cd_size.to_le_bytes());
    out.extend_from_slice(&cd_offset.to_le_bytes());
    out.extend_from_slice(&0_u16.to_le_bytes());

    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).unwrap();
    }
    fs::write(path, out).unwrap();
}

fn make_iso9660(system_id: &str, root_entries: &[(&str, &[u8])]) -> Vec<u8> {
    let sector = 2048usize;
    let root_lba = 18u32;
    let mut next_lba = 19u32;
    let mut root_dir = Vec::new();
    let mut file_blobs: Vec<(u32, Vec<u8>)> = Vec::new();

    for &(name, data) in root_entries {
        let name_b = name.as_bytes();
        let entry_len = (33 + name_b.len() + ((33 + name_b.len()) % 2)) as u8;
        let mut rec = vec![0u8; entry_len as usize];
        rec[0] = entry_len;
        let lba = next_lba;
        let sectors = data.len().div_ceil(sector).max(1) as u32;
        next_lba += sectors;
        rec[2..6].copy_from_slice(&lba.to_le_bytes());
        rec[10..14].copy_from_slice(&(data.len() as u32).to_le_bytes());
        rec[32] = name_b.len() as u8;
        rec[33..33 + name_b.len()].copy_from_slice(name_b);
        root_dir.extend_from_slice(&rec);
        file_blobs.push((lba, data.to_vec()));
    }

    let mut image = vec![0u8; (next_lba as usize) * sector];
    let pvd = &mut image[16 * sector..17 * sector];
    pvd[0] = 1;
    pvd[1..6].copy_from_slice(b"CD001");
    pvd[6] = 1;
    let sys_b = system_id.as_bytes();
    pvd[8..8 + sys_b.len().min(32)].copy_from_slice(&sys_b[..sys_b.len().min(32)]);
    pvd[156] = 34;
    pvd[156 + 2..156 + 6].copy_from_slice(&root_lba.to_le_bytes());
    pvd[156 + 10..156 + 14].copy_from_slice(&(sector as u32).to_le_bytes());

    let root_slice = &mut image[root_lba as usize * sector..(root_lba as usize + 1) * sector];
    root_slice[..root_dir.len().min(sector)]
        .copy_from_slice(&root_dir[..root_dir.len().min(sector)]);
    for (lba, blob) in file_blobs {
        let start = lba as usize * sector;
        image[start..start + blob.len()].copy_from_slice(&blob);
    }
    image
}

fn game_by_name<'a>(games: &'a [Value], needle: &str) -> &'a Value {
    games
        .iter()
        .find(|g| g["path"].as_str().is_some_and(|p| p.contains(needle)))
        .unwrap_or_else(|| panic!("game containing {needle:?} not found in {games:?}"))
}

#[tokio::test]
async fn detection_archives_mame_and_inspect_setting_over_http() {
    let tmp = TempDir::new().unwrap();
    let (router, app, token) = setup_app(&tmp);

    // Invalid settings rejected with 400
    let (st, _) = req_json(
        &router,
        &token,
        Method::POST,
        "/api/v2/settings",
        Some(json!({"inspect_archives_on_import": "yes"})),
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST);
    let (st, _) = req_json(
        &router,
        &token,
        Method::POST,
        "/api/v2/settings",
        Some(json!({"relink_moved_on_import": "invalid"})),
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST);

    // Valid settings accepted and persisted
    let (st, saved) = req_json(
        &router,
        &token,
        Method::POST,
        "/api/v2/settings",
        Some(json!({"inspect_archives_on_import": true, "relink_moved_on_import": "auto"})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(saved["inspect_archives_on_import"], json!(true));
    assert_eq!(saved["relink_moved_on_import"], json!("auto"));

    let roms = tmp.path().join("roms");
    fs::create_dir_all(roms.join("PlayStation").join("PSP")).unwrap();
    fs::create_dir_all(roms.join("mame")).unwrap();

    // PSP ISO header + `/PlayStation/PSP/` folder
    fs::write(
        roms.join("PlayStation").join("PSP").join("Lumines.iso"),
        make_iso9660("PSP GAME", &[("PSP_GAME", b"")]),
    )
    .unwrap();
    // PS1 ISO header
    fs::write(
        roms.join("Crash.iso"),
        make_iso9660(
            "PLAYSTATION",
            &[("SYSTEM.CNF", b"BOOT = cdrom:\\SLUS_000.01;1")],
        ),
    )
    .unwrap();
    // PS2 ISO header
    fs::write(
        roms.join("Shadow.iso"),
        make_iso9660(
            "PLAYSTATION",
            &[("SYSTEM.CNF", b"BOOT2 = cdrom0:\\SLUS_212.88;1")],
        ),
    )
    .unwrap();
    // Zipped GBA + SNES ROMs
    write_stored_zip(&roms.join("Minish.zip"), &[("Minish Cap.gba", b"GBA")]);
    write_stored_zip(&roms.join("Chrono.zip"), &[("Chrono Trigger.sfc", b"SFC")]);
    // MAME zip must remain Arcade and not set extract_archive
    write_stored_zip(
        &roms.join("mame").join("sf2.zip"),
        &[
            ("p1.bin", b"1"),
            ("p2.bin", b"2"),
            ("p3.bin", b"3"),
            ("p4.bin", b"4"),
            ("p5.bin", b"5"),
        ],
    );

    let (st, imported) = req_json(
        &router,
        &token,
        Method::POST,
        "/api/v2/import",
        Some(json!({"folder": roms.to_string_lossy()})),
    )
    .await;
    assert_eq!(st, StatusCode::OK, "import response: {imported}");
    assert_eq!(imported["added"], json!(6));

    let state = app.load_state_view().unwrap();
    let games = state["games"].as_array().unwrap();
    assert_eq!(game_by_name(games, "Lumines.iso")["platform"], json!("PSP"));
    assert_eq!(
        game_by_name(games, "Crash.iso")["platform"],
        json!("PlayStation")
    );
    assert_eq!(
        game_by_name(games, "Shadow.iso")["platform"],
        json!("PlayStation 2")
    );
    let gba = game_by_name(games, "Minish.zip");
    assert_eq!(gba["platform"], json!("Game Boy Advance"));
    assert_eq!(gba["archive_member"], json!("Minish Cap.gba"));
    assert_eq!(gba["extract_archive"], json!(true));
    let snes = game_by_name(games, "Chrono.zip");
    assert_eq!(snes["platform"], json!("SNES"));
    assert_eq!(snes["archive_member"], json!("Chrono Trigger.sfc"));
    assert_eq!(snes["extract_archive"], json!(true));
    let mame = game_by_name(games, "sf2.zip");
    assert_eq!(mame["platform"], json!("Arcade"));
    assert_ne!(mame["extract_archive"], json!(true));

    // Disable inspect_archives_on_import via settings and import a fresh zip
    let (st, saved) = req_json(
        &router,
        &token,
        Method::POST,
        "/api/v2/settings",
        Some(json!({"inspect_archives_on_import": false})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(saved["inspect_archives_on_import"], json!(false));

    let off_dir = tmp.path().join("off_roms");
    write_stored_zip(&off_dir.join("Zelda.zip"), &[("Zelda.gba", b"GBA")]);
    let (st, off_imp) = req_json(
        &router,
        &token,
        Method::POST,
        "/api/v2/import",
        Some(json!({"folder": off_dir.to_string_lossy()})),
    )
    .await;
    assert_eq!(st, StatusCode::OK, "off import: {off_imp}");
    let state2 = app.load_state_view().unwrap();
    let zelda = game_by_name(state2["games"].as_array().unwrap(), "Zelda.zip");
    assert_ne!(zelda["extract_archive"], json!(true));
    assert!(
        zelda.get("archive_member").is_none()
            || zelda["archive_member"].is_null()
            || zelda["archive_member"] == json!("")
    );
}

#[tokio::test]
async fn relink_auto_ask_and_ambiguous_no_duplicate_over_http() {
    let tmp = TempDir::new().unwrap();
    let (router, app, token) = setup_app(&tmp);

    let moved_dir = tmp.path().join("moved");
    fs::create_dir_all(&moved_dir).unwrap();
    let auto_rom = moved_dir.join("SuperMetroid.sfc");
    let ask_rom = moved_dir.join("EarthBound.sfc");
    let amb_rom = moved_dir.join("ChronoCross.iso");
    fs::write(&auto_rom, b"SFC1").unwrap();
    fs::write(&ask_rom, b"SFC2").unwrap();
    fs::write(
        &amb_rom,
        make_iso9660(
            "PLAYSTATION",
            &[("SYSTEM.CNF", b"BOOT = cdrom:\\SLUS_010.40;1")],
        ),
    )
    .unwrap();

    let mut init = openbox_core::default_state();
    init["games"] = json!([
        {
            "game_id": "g-auto",
            "name": "Super Metroid",
            "platform": "SNES",
            "path": tmp.path().join("old1/SuperMetroid.sfc").to_string_lossy(),
            "playtime_minutes": 120,
        },
        {
            "game_id": "g-ask",
            "name": "EarthBound",
            "platform": "SNES",
            "path": tmp.path().join("old2/EarthBound.sfc").to_string_lossy(),
        },
        {
            "game_id": "g-amb-1",
            "name": "Chrono Cross A",
            "platform": "PlayStation",
            "path": tmp.path().join("old3/ChronoCross.iso").to_string_lossy(),
        },
        {
            "game_id": "g-amb-2",
            "name": "Chrono Cross B",
            "platform": "PlayStation",
            "path": tmp.path().join("old4/ChronoCross.iso").to_string_lossy(),
        },
    ]);
    app.store.save(&init).unwrap();

    // 1. Auto mode relinks unique match in-place and holds ambiguous match without duplicating
    let auto_dir = tmp.path().join("auto_scan");
    fs::create_dir_all(&auto_dir).unwrap();
    let auto_copy = auto_dir.join("SuperMetroid.sfc");
    let amb_copy = auto_dir.join("ChronoCross.iso");
    fs::copy(&auto_rom, &auto_copy).unwrap();
    fs::copy(&amb_rom, &amb_copy).unwrap();

    let (st, res_auto) = req_json(
        &router,
        &token,
        Method::POST,
        "/api/v2/import",
        Some(json!({"folder": auto_dir.to_string_lossy(), "relink_mode": "auto"})),
    )
    .await;
    assert_eq!(st, StatusCode::OK, "auto import: {res_auto}");
    assert_eq!(res_auto["relinked"], json!(1));
    assert_eq!(res_auto["added"], json!(0));
    assert_eq!(res_auto["ambiguous_relinks"].as_array().unwrap().len(), 1);

    let st_after_auto = app.load_state_view().unwrap();
    let games_auto = st_after_auto["games"].as_array().unwrap();
    assert_eq!(games_auto.len(), 4, "ambiguous match must not duplicate");
    assert_eq!(games_auto[0]["path"], json!(auto_copy.to_string_lossy()));
    assert_eq!(games_auto[0]["playtime_minutes"], json!(120));

    // 2. Ask mode returns pending_relinks without mutating until POST /api/v2/import/relink
    let ask_dir = tmp.path().join("ask_scan");
    fs::create_dir_all(&ask_dir).unwrap();
    let ask_copy = ask_dir.join("EarthBound.sfc");
    fs::copy(&ask_rom, &ask_copy).unwrap();

    let (st, _) = req_json(
        &router,
        &token,
        Method::POST,
        "/api/v2/settings",
        Some(json!({"relink_moved_on_import": "ask"})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);

    let (st, res_ask) = req_json(
        &router,
        &token,
        Method::POST,
        "/api/v2/import",
        Some(json!({"folder": ask_dir.to_string_lossy()})),
    )
    .await;
    assert_eq!(st, StatusCode::OK, "ask import: {res_ask}");
    assert_eq!(res_ask["relinked"], json!(0));
    assert_eq!(res_ask["added"], json!(0));
    assert_eq!(res_ask["pending_relinks"].as_array().unwrap().len(), 1);

    // Apply explicit relink for EarthBound and verify in-place path update
    let (st, relinked) = req_json(
        &router,
        &token,
        Method::POST,
        "/api/v2/import/relink",
        Some(json!({
            "selections": [{
                "game_id": "g-ask",
                "new_path": ask_copy.to_string_lossy(),
            }]
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK, "relink resp: {relinked}");
    assert_eq!(relinked["relinked"], json!(1));

    let final_state = app.load_state_view().unwrap();
    let final_games = final_state["games"].as_array().unwrap();
    assert_eq!(final_games.len(), 4);
    let eb = final_games
        .iter()
        .find(|g| g["game_id"] == json!("g-ask"))
        .unwrap();
    assert_eq!(eb["path"], json!(ask_copy.to_string_lossy()));
}

#[tokio::test]
async fn library_reset_redo_import_run_and_progress_over_http() {
    let tmp = TempDir::new().unwrap();
    let (router, app, token) = setup_app(&tmp);

    let rom_dir = tmp.path().join("watch_roms");
    fs::create_dir_all(&rom_dir).unwrap();
    let rom = rom_dir.join("Zelda.sfc");
    fs::write(&rom, b"SFC").unwrap();

    let mut init = openbox_core::default_state();
    init["settings"]["watch_folders"] = json!([rom_dir.to_string_lossy()]);
    init["games"] = json!([{
        "game_id": "g-stale",
        "name": "Stale Game",
        "platform": "SNES",
        "path": tmp.path().join("missing.sfc").to_string_lossy(),
    }]);
    init["playlists"] = json!([{
        "name": "Favorites",
        "type": "manual",
        "members": ["g-stale"],
    }]);
    app.store.save(&init).unwrap();

    // Missing confirm=true -> 400
    let (st, _) = req_json(
        &router,
        &token,
        Method::POST,
        "/api/v2/library/reset",
        Some(json!({"confirm": false})),
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST);

    // Valid reset with backup + redo_imports -> 200
    let (st, reset_body) = req_json(
        &router,
        &token,
        Method::POST,
        "/api/v2/library/reset",
        Some(json!({
            "confirm": true,
            "create_backup": true,
            "delete_media": false,
            "redo_imports": true,
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK, "reset body: {reset_body}");
    assert_eq!(reset_body["ok"], json!(true));
    assert_eq!(reset_body["removed"], json!(1));
    assert_eq!(reset_body["redo_started"], json!(true));
    assert!(Path::new(reset_body["backup_path"].as_str().unwrap()).is_file());

    // Poll GET /api/v2/import/progress until succeeded
    let deadline = Instant::now() + Duration::from_secs(5);
    let final_progress = loop {
        let (pst, pv) = req_json(
            &router,
            &token,
            Method::GET,
            "/api/v2/import/progress",
            None,
        )
        .await;
        assert_eq!(pst, StatusCode::OK);
        if pv["active"] == json!(false) && pv["state"] == json!("succeeded") {
            break pv;
        }
        assert!(Instant::now() < deadline, "redo import timed out: {pv}");
        tokio::time::sleep(Duration::from_millis(20)).await;
    };
    assert_eq!(final_progress["added"], json!(1));

    let st_after = app.load_state_view().unwrap();
    assert_eq!(st_after["games"].as_array().unwrap().len(), 1);
    assert_eq!(st_after["games"][0]["path"], json!(rom.to_string_lossy()));
    assert_eq!(st_after["playlists"][0]["members"], json!([]));

    // Trigger POST /api/v2/import/run and confirm 202 + progress completion with skipped=1
    let (rst, run_body) = req_json(
        &router,
        &token,
        Method::POST,
        "/api/v2/import/run",
        Some(json!({"mode": "watch"})),
    )
    .await;
    assert_eq!(rst, StatusCode::ACCEPTED, "run body: {run_body}");
    assert_eq!(run_body["ok"], json!(true));
    assert_eq!(run_body["mode"], json!("watch"));

    let run_job_id = run_body["job_id"].as_str().unwrap().to_owned();
    let deadline2 = Instant::now() + Duration::from_secs(5);
    let run_progress = loop {
        let (pst, pv) = req_json(
            &router,
            &token,
            Method::GET,
            "/api/v2/import/progress",
            None,
        )
        .await;
        assert_eq!(pst, StatusCode::OK);
        if pv["job_id"] == json!(run_job_id)
            && pv["active"] == json!(false)
            && pv["state"] == json!("succeeded")
        {
            break pv;
        }
        assert!(Instant::now() < deadline2, "watch import timed out: {pv}");
        tokio::time::sleep(Duration::from_millis(20)).await;
    };
    assert_eq!(run_progress["added"], json!(0));
    assert_eq!(run_progress["skipped"], json!(1));
    assert_eq!(run_progress["type"], json!("import.scan"));
}

#[tokio::test]
async fn setup_commit_relinks_moved_local_rom_and_progress_if_new_does_not_clobber() {
    let tmp = TempDir::new().unwrap();
    let (router, app, token) = setup_app(&tmp);

    // 1. Setup Center preview + commit on a moved local ROM relinks path without adding bogus launcher
    let moved_dir = tmp.path().join("moved_setup");
    fs::create_dir_all(&moved_dir).unwrap();
    let moved_rom = moved_dir.join("Metroid.gba");
    fs::write(&moved_rom, b"GBA").unwrap();

    let mut init = openbox_core::default_state();
    init["games"] = json!([{
        "game_id": "g-metroid",
        "name": "Metroid",
        "platform": "Disc image",
        "path": tmp.path().join("old_setup/Metroid.gba").to_string_lossy(),
        "playtime_minutes": 45,
        "applications": [],
    }]);
    app.store.save(&init).unwrap();

    let (st, pv_resp) = req_json(
        &router,
        &token,
        Method::POST,
        "/api/v2/setup/preview",
        Some(json!({"sources": [{"type": "folder", "path": moved_dir.to_string_lossy()}]})),
    )
    .await;
    assert_eq!(st, StatusCode::ACCEPTED, "preview resp: {pv_resp}");
    let preview_id = pv_resp["preview_id"].as_str().unwrap().to_owned();

    let deadline = Instant::now() + Duration::from_secs(5);
    let ready_rev = loop {
        let (gst, doc) = req_json(
            &router,
            &token,
            Method::GET,
            &format!("/api/v2/setup/preview?preview_id={preview_id}"),
            None,
        )
        .await;
        assert_eq!(gst, StatusCode::OK);
        if doc["state"] == json!("ready") {
            break doc["revision"].as_u64().unwrap();
        }
        assert!(Instant::now() < deadline, "setup preview timed out: {doc}");
        tokio::time::sleep(Duration::from_millis(20)).await;
    };

    let (cst, commit_resp) = req_json(
        &router,
        &token,
        Method::POST,
        "/api/v2/setup/commit",
        Some(json!({
            "preview_id": preview_id,
            "revision": ready_rev,
            "emulator_choices": [],
        })),
    )
    .await;
    assert_eq!(cst, StatusCode::ACCEPTED, "commit resp: {commit_resp}");

    let deadline2 = Instant::now() + Duration::from_secs(5);
    loop {
        let state = app.load_state_view().unwrap();
        if state["games"][0]["path"] == json!(moved_rom.to_string_lossy()) {
            assert_eq!(state["games"].as_array().unwrap().len(), 1);
            assert_eq!(state["games"][0]["platform"], json!("Game Boy Advance"));
            assert_eq!(state["games"][0]["playtime_minutes"], json!(45));
            assert_eq!(state["games"][0]["applications"], json!([]));
            break;
        }
        assert!(
            Instant::now() < deadline2,
            "setup commit did not relink moved ROM: {:?}",
            state["games"]
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
    }

    // 2. init_import_progress_if_new must not clobber a completed snapshot with the same job_id
    openbox_imports::state_imports::set_import_progress(
        &app.data_dir,
        json!({"job_id": "race-1", "active": false, "state": "succeeded"}),
    );
    assert!(
        openbox_imports::state_imports::init_import_progress_if_new(
            &app.data_dir,
            json!({"job_id": "race-1", "active": true, "state": "queued"}),
        )
        .is_none()
    );
    let kept = openbox_imports::state_imports::get_import_progress(&app.data_dir);
    assert_eq!(kept["state"], json!("succeeded"));
    assert_eq!(kept["active"], json!(false));
    assert_eq!(kept["type"], json!("import.scan"));
}
