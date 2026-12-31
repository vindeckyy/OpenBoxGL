//! Steam Bridge (`shortcuts.vdf`), OBS WebSocket 5, highlight reels, Quick Resume,
//! Gameyfin client, high scores, deep links, tray recent writer, themes, and verified updates.

pub mod deeplinks;
pub mod gameyfin;
pub mod misc;
pub mod obs_bridge;
pub mod reels;
pub mod resume;
pub mod steam_bridge;
pub mod themes;
pub mod tray_recent;
pub mod updates;

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::fs;
    use tempfile::TempDir;

    #[test]
    fn steam_vdf_lossless_non_utf8_roundtrip_and_stale_guard() {
        // Construct raw shortcuts.vdf with non-UTF-8 bytes (0xFF 0xFE) in a foreign field
        let mut raw = Vec::new();
        raw.push(steam_bridge::TYPE_RECORD);
        raw.extend_from_slice(b"shortcuts\0");
        raw.push(steam_bridge::TYPE_RECORD);
        raw.extend_from_slice(b"0\0");
        raw.push(steam_bridge::TYPE_INT32);
        raw.extend_from_slice(b"appid\0");
        raw.extend_from_slice(&12345u32.to_le_bytes());
        raw.push(steam_bridge::TYPE_STRING);
        raw.extend_from_slice(b"ForeignField\0");
        raw.extend_from_slice(&[0x41, 0xff, 0xfe, 0x42, 0x00]);
        raw.push(steam_bridge::TYPE_END);
        raw.push(steam_bridge::TYPE_END);
        // Valve also closes the implicit root document object; without this
        // byte Steam treats the file as truncated.
        raw.push(steam_bridge::TYPE_END);

        let parsed =
            steam_bridge::parse_shortcuts_bytes(&raw, steam_bridge::MAX_SHORTCUTS_BYTES).unwrap();
        let reencoded =
            steam_bridge::encode_shortcuts(&parsed, steam_bridge::MAX_SHORTCUTS_BYTES, true)
                .unwrap();
        assert_eq!(
            raw, reencoded,
            "binary VDF roundtrip must preserve non-UTF-8 bytes verbatim"
        );

        // Preview + apply + stale detection on disk
        let tmp = TempDir::new().unwrap();
        let vdf_path = tmp.path().join("shortcuts.vdf");
        fs::write(&vdf_path, &raw).unwrap();

        let game = json!({"game_id": "g1", "name": "Chrono Trigger", "path": "/roms/ct.sfc"});
        let sc =
            steam_bridge::shortcut_from_game(game.as_object().unwrap(), Some("/usr/bin/openbox"))
                .unwrap();
        let plan = steam_bridge::preview_shortcuts(&vdf_path, &[sc]).unwrap();
        assert_eq!(plan["added"], 1);
        assert_eq!(plan["foreign_count"], 1);

        let applied = steam_bridge::commit_plan(&vdf_path, &plan, false).unwrap();
        assert_eq!(applied["written"], true);

        // Re-applying stale plan must fail with Stale error
        let err = steam_bridge::commit_plan(&vdf_path, &plan, false).unwrap_err();
        assert!(err.is_stale());
    }

    #[test]
    fn ed25519_rejects_placeholder_and_small_order_keys() {
        let msg = [0u8; 32];
        let sig = [0u8; 64];
        let err = updates::verify_ed25519_strict(&updates::PLACEHOLDER_PUBLIC_KEY, &sig, &msg)
            .unwrap_err();
        assert!(err.contains("placeholder"));

        // Identity / small-order key rejected
        let mut small = [0u8; 32];
        small[0] = 1;
        assert!(updates::verify_ed25519_strict(&small, &sig, &msg).is_err());

        // Embedded openbox-release.pub is 32 bytes
        assert_eq!(updates::EMBEDDED_PUBLIC_KEY.len(), 32);
    }

    #[test]
    fn obs_auth_and_deeplinks_and_tray_recent() {
        let auth = obs_bridge::build_authentication(Some("secret"), "salt", "challenge").unwrap();
        assert!(!auth.is_empty());
        assert!(
            obs_bridge::parse_endpoint(Some("wss://127.0.0.1:4455"), "127.0.0.1", 4455).is_err()
        );
        let (h, p, t) =
            obs_bridge::parse_endpoint(Some("127.0.0.1:4455"), "127.0.0.1", 4455).unwrap();
        assert_eq!((h.as_str(), p, t.as_str()), ("127.0.0.1", 4455, "/"));

        let parsed = deeplinks::parse_uri("openbox://search/chrono%20trigger");
        assert_eq!(parsed["action"], "search");
        assert_eq!(parsed["query"], "chrono trigger");
        assert_eq!(
            deeplinks::parse_uri("openbox://evil.example/launch/1")["action"],
            "unknown"
        );

        // RH-186: URI schemes are case-insensitive (RFC 3986 3.1).
        for uri in ["OPENBOX://bigbox", "OpenBox://bigbox", "OPENBOX:/bigbox"] {
            let parsed = deeplinks::parse_uri(uri);
            assert_eq!(parsed["action"], "bigbox", "{uri}");
            assert_eq!(parsed["mode"], "bigbox", "{uri}");
        }

        // RH-186: every id action percent-decodes, so `build_launch_url` does not
        // double-encode the value it re-quotes.
        for action in ["showgame", "game", "launch", "resume", "moment", "clip"] {
            let uri = format!("openbox://{action}/super%20mario");
            let parsed = deeplinks::parse_uri(&uri);
            assert_eq!(parsed["id"], "super mario", "{uri}");
            assert_eq!(parsed["action"], action, "{uri}");
        }

        let tmp = TempDir::new().unwrap();
        let state = json!({
            "games": [{"game_id": "g1", "name": "Super\tMario\nWorld", "last_played": "2026-01-02T00:00:00"}],
            "history": []
        });
        let out = tray_recent::write_recent_games(tmp.path(), &state, 8).unwrap();
        assert_eq!(fs::read_to_string(out).unwrap(), "Super Mario World\tg1\n");

        // RH-187: `limit == 0` returned one entry, a numeric `id` was not indexed, and a
        // `game_id` carrying delimiters injected extra lines into the file.
        assert!(tray_recent::recent_games(&state, 0).is_empty());
        let numeric = json!({
            "games": [{"id": 7, "name": "Numeric", "last_played": "2026-01-03T00:00:00"}],
            "history": []
        });
        assert_eq!(
            tray_recent::recent_games(&numeric, 8),
            vec![("Numeric".to_owned(), "7".to_owned())]
        );
        let injected = json!({
            "games": [{
                "game_id": "g1\t9\nEVIL",
                "name": "Sneaky",
                "last_played": "2026-01-04T00:00:00",
            }],
            "history": []
        });
        let out = tray_recent::write_recent_games(tmp.path(), &injected, 8).unwrap();
        assert_eq!(fs::read_to_string(out).unwrap(), "Sneaky\tg19EVIL\n");
    }

    #[test]
    fn reels_builds_html_fallback_and_themes_sanitizes_css() {
        let tmp = TempDir::new().unwrap();
        let res = reels::create_reel(
            json!({"game_id": "g1", "name": "Test Game"}).as_object(),
            tmp.path(),
            None,
        )
        .unwrap();
        assert_eq!(res["format"], "html");
        assert_eq!(res["fallback"], true);

        let bad_css = tmp.path().join("bad.css");
        fs::write(&bad_css, "@import url('https://evil.test/x.css');").unwrap();
        assert!(themes::import_theme_file(&bad_css.to_string_lossy(), tmp.path()).is_err());

        let good_css = tmp.path().join("neon.css");
        fs::write(&good_css, ":root { --bg: #112233; }").unwrap();
        let name = themes::import_theme_file(&good_css.to_string_lossy(), tmp.path()).unwrap();
        assert_eq!(name, "neon");
        let bg = themes::write_native_background("neon", tmp.path(), tmp.path());
        assert_eq!(bg, "#112233");
    }

    #[test]
    fn deeplinks_launcher_menu_uses_index_fallback_and_loopback_responds() {
        let games = vec![
            json!({"name": "Chrono Trigger"}),
            json!({"name": "Super Metroid"}),
            json!({"id": 42, "name": "Explicit ID"}),
        ];
        let items = deeplinks::launcher_menu_items(&games);
        assert_eq!(items[3]["id"], "launch:0");
        assert_eq!(items[4]["id"], "launch:1");
        assert_eq!(items[5]["id"], "launch:42");

        // Verify loopback health probe against a real local listener
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                use std::io::{Read, Write};
                let mut buf = [0u8; 512];
                let _ = stream.read(&mut buf);
                let _ = stream.write_all(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}",
                );
            }
        });
        assert!(deeplinks::server_responds("127.0.0.1", port, "tok-123"));
        let _ = handle.join();
    }

    #[test]
    fn gameyfin_handles_disposition_traversal_case_insensitive_ct_and_401_retry() {
        use std::io::{Read, Write};
        use std::sync::atomic::{AtomicUsize, Ordering};
        let tmp = TempDir::new().unwrap();
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let calls = std::sync::Arc::new(AtomicUsize::new(0));
        let calls_srv = std::sync::Arc::clone(&calls);

        let srv = std::thread::spawn(move || {
            for stream in listener.incoming().take(5) {
                let Ok(mut s) = stream else { break };
                let mut buf = [0u8; 2048];
                let n = s.read(&mut buf).unwrap_or(0);
                let req = String::from_utf8_lossy(&buf[..n]).into_owned();
                let n_call = calls_srv.fetch_add(1, Ordering::SeqCst);
                let resp = if req.starts_with("POST /login") {
                    "HTTP/1.1 200 OK\r\nSet-Cookie: JSESSIONID=abc\r\nContent-Length: 2\r\n\r\n{}"
                        .to_owned()
                } else if req.starts_with("POST /connect/GameEndpoint/getAll") && n_call == 1 {
                    "HTTP/1.1 401 Unauthorized\r\nContent-Length: 3\r\n\r\nerr".to_owned()
                } else if req.starts_with("POST /connect/GameEndpoint/getAll") {
                    "HTTP/1.1 200 OK\r\nContent-Type: Application/JSON\r\nContent-Length: 2\r\n\r\n[]".to_owned()
                } else if req.starts_with("POST /connect/BadEndpoint/fail") {
                    "HTTP/1.1 500 Internal Server Error\r\nContent-Length: 4\r\n\r\nbad!".to_owned()
                } else {
                    "HTTP/1.1 200 OK\r\nContent-Disposition: attachment; filename=\"..\\..\\.hidden\\rom.zip\"\r\nContent-Length: 4\r\n\r\nDATA".to_owned()
                };
                let _ = s.write_all(resp.as_bytes());
            }
        });

        let mut client =
            gameyfin::GameyfinClient::new(&format!("http://127.0.0.1:{port}"), "u", "p").unwrap();
        // First connect triggers login -> 401 -> re-login -> 200 Application/JSON
        let list = client.list_games().unwrap();
        assert!(list.is_empty());
        assert_eq!(calls.load(Ordering::SeqCst), 4);

        // 500 error does NOT retry login (only 1 call added, total 5)
        assert!(client.connect("BadEndpoint", "fail", None).is_err());
        assert_eq!(calls.load(Ordering::SeqCst), 5);
        let _ = srv.join();

        let _ = fs::create_dir_all(tmp.path());
    }
}
