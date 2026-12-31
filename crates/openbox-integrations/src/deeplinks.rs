//! `openbox://` URI parsing and local launcher helpers (`pkg/parity/parity_deeplinks.py`).

use std::fs;
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::LazyLock;
use std::time::{Duration, Instant};

use futures_util::StreamExt;
use openbox_metadata::http::{HttpRequestOpts, HttpResponse, block_on_io, quote_path};
use openbox_platform::{open_url, which};
use reqwest::redirect::Policy;
use serde_json::{Map, Value, json};
use url::Url;

pub const SCHEME: &str = "openbox";

static LOOPBACK_CLIENT: LazyLock<Result<reqwest::Client, String>> = LazyLock::new(|| {
    reqwest::Client::builder()
        .no_proxy()
        .redirect(Policy::none())
        .user_agent("OpenBox/1")
        .build()
        .map_err(|e| e.to_string())
});

fn loopback_request(
    method: reqwest::Method,
    url: &str,
    headers: &[(&str, String)],
    body: Option<Vec<u8>>,
    opts: HttpRequestOpts,
) -> Result<HttpResponse, String> {
    let parsed = Url::parse(url).map_err(|_| "Invalid local server URL.".to_owned())?;
    if parsed.scheme() != "http" {
        return Err("Local server URL must use http://.".to_owned());
    }
    let host = parsed
        .host_str()
        .unwrap_or("")
        .trim_matches(|c| c == '[' || c == ']')
        .to_ascii_lowercase();
    if !matches!(host.as_str(), "127.0.0.1" | "localhost" | "::1") {
        return Err("Local IPC may only target loopback.".to_owned());
    }
    let client = LOOPBACK_CLIENT.clone()?;
    let hdrs: Vec<(String, String)> = headers
        .iter()
        .map(|(k, v)| ((*k).to_owned(), v.clone()))
        .collect();
    block_on_io(async move {
        let mut req = client
            .request(method, parsed)
            .timeout(Duration::from_secs(opts.timeout_secs.max(1)));
        for (k, v) in &hdrs {
            req = req.header(k.as_str(), v.as_str());
        }
        if let Some(b) = body {
            req = req.body(b);
        }
        let resp = req.send().await.map_err(|e| e.to_string())?;
        let status = resp.status().as_u16();
        let content_type = resp
            .headers()
            .get(reqwest::header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .split(';')
            .next()
            .unwrap_or("")
            .trim()
            .to_ascii_lowercase();
        let retry_after = resp
            .headers()
            .get(reqwest::header::RETRY_AFTER)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .trim()
            .to_owned();
        let mut buf = Vec::new();
        let mut stream = resp.bytes_stream();
        while let Some(chunk) = stream.next().await {
            let bytes = chunk.map_err(|e| e.to_string())?;
            if buf.len().saturating_add(bytes.len()) > opts.max_bytes {
                return Err("Response exceeded maximum allowed size.".to_owned());
            }
            buf.extend_from_slice(&bytes);
        }
        Ok(HttpResponse {
            status,
            content_type,
            retry_after,
            body: buf,
        })
    })
}

/// Strip `prefix` from `text` when it matches case-insensitively.
///
/// RFC 3986 §3.1 makes URI schemes case-insensitive, so `OPENBOX://bigbox` must parse
/// exactly like `openbox://bigbox` (RH-186). Only the ASCII form is folded: the scheme
/// itself is ASCII, so slicing by its byte length stays on a char boundary.
fn strip_scheme<'a>(text: &'a str, prefix: &str) -> Option<&'a str> {
    let head = text.get(..prefix.len())?;
    if head.eq_ignore_ascii_case(prefix) {
        text.get(prefix.len()..)
    } else {
        None
    }
}

/// Percent-decode one URI path segment and trim surrounding whitespace.
fn decode_id(raw: &str) -> String {
    percent_encoding::percent_decode_str(raw)
        .decode_utf8_lossy()
        .trim()
        .to_owned()
}

pub fn parse_uri(uri: &str) -> Map<String, Value> {
    let mut text = uri.trim().to_owned();
    let prefix_slashes = format!("{SCHEME}://");
    let prefix_colon = format!("{SCHEME}:");
    let slashed_rest = strip_scheme(&text, &prefix_slashes).map(str::to_owned);
    let colon_rest = strip_scheme(&text, &prefix_colon).map(str::to_owned);
    if let Some(rest) = slashed_rest {
        if let Some((authority, path)) = rest.split_once('/') {
            let bare = authority.to_lowercase();
            if !matches!(bare.as_str(), "" | "localhost" | "openbox")
                && (authority.contains('.') || authority.contains(':'))
            {
                let mut m = Map::new();
                m.insert("action".into(), json!("unknown"));
                return m;
            }
            text = if !matches!(bare.as_str(), "" | "localhost" | "openbox") {
                rest.to_owned()
            } else {
                path.to_owned()
            };
        } else {
            let authority = rest;
            if !authority.is_empty() && (authority.contains('.') || authority.contains(':')) {
                let mut m = Map::new();
                m.insert("action".into(), json!("unknown"));
                return m;
            }
            let bare = authority.to_lowercase();
            text = if matches!(bare.as_str(), "" | "localhost" | "openbox") {
                String::new()
            } else {
                authority.to_owned()
            };
        }
    } else if let Some(rest) = colon_rest {
        text = rest;
    }
    let trimmed = text.trim_start_matches('/');
    if trimmed.is_empty() {
        let mut m = Map::new();
        m.insert("action".into(), json!("start"));
        return m;
    }
    let (action_raw, remainder) = match trimmed.split_once('/') {
        Some((a, r)) => (a, r),
        None => (trimmed, ""),
    };
    let action = action_raw.to_lowercase();
    let mut payload = Map::new();
    payload.insert("action".into(), json!(action));
    match action.as_str() {
        "showgame" | "game" => {
            // Percent-decode every id like `launch` does: `build_launch_url` re-quotes
            // the value, so an undecoded id double-encodes (`%20` -> `%2520`) (RH-186).
            payload.insert("id".into(), json!(decode_id(remainder)));
        }
        "search" => {
            let decoded = percent_encoding::percent_decode_str(remainder)
                .decode_utf8_lossy()
                .into_owned();
            payload.insert("query".into(), json!(decoded));
        }
        "launch" => {
            payload.insert("id".into(), json!(decode_id(remainder)));
        }
        "resume" | "moment" | "clip" => {
            payload.insert("id".into(), json!(decode_id(remainder)));
        }
        "bigbox" | "fullscreen" => {
            payload.insert("mode".into(), json!("bigbox"));
        }
        "settings" => {
            let panel = remainder.trim();
            payload.insert(
                "panel".into(),
                json!(if panel.is_empty() { "general" } else { panel }),
            );
        }
        _ => {}
    }
    payload
}

pub fn build_launch_url(base_url: &str, action: &str, id: &str, query: &str) -> String {
    let base = base_url.trim_end_matches('/');
    match action {
        "start" => base.to_owned(),
        "showgame" | "launch" | "game" => {
            format!("{base}/?deeplink=showgame&id={}", quote_path(id))
        }
        "search" => format!("{base}/?deeplink=search&q={}", quote_path(query)),
        "bigbox" | "fullscreen" => format!("{base}/?deeplink=bigbox"),
        "settings" => format!("{base}/?deeplink=settings"),
        "resume" | "moment" | "clip" => {
            format!("{base}/?deeplink={action}&id={}", quote_path(id))
        }
        _ => base.to_owned(),
    }
}

pub fn read_port_file(data_dir: &Path) -> u16 {
    fs::read_to_string(data_dir.join("server.port"))
        .ok()
        .and_then(|s| s.trim().parse::<u16>().ok())
        .unwrap_or(0)
}

pub fn read_token_file(data_dir: &Path) -> String {
    fs::read_to_string(data_dir.join("server.token"))
        .ok()
        .map(|s| s.trim().to_owned())
        .unwrap_or_default()
}

pub(crate) fn server_responds(host: &str, port: u16, token: &str) -> bool {
    if port == 0 || token.is_empty() {
        return false;
    }
    let url = format!("http://{host}:{port}/api/v2/version");
    let headers = [("X-OpenBox-Token", token.to_owned())];
    loopback_request(
        reqwest::Method::GET,
        &url,
        &headers,
        None,
        HttpRequestOpts::new(2, 64 * 1024),
    )
    .map(|r| r.status == 200)
    .unwrap_or(false)
}

fn start_server_and_wait(data_dir: &Path, host: &str) -> (u16, String) {
    let cur_port = read_port_file(data_dir);
    let cur_tok = read_token_file(data_dir);
    if server_responds(host, cur_port, &cur_tok) {
        return (cur_port, cur_tok);
    }
    for name in ["server.port", "server.token"] {
        let p = data_dir.join(name);
        if let Ok(m) = fs::symlink_metadata(&p)
            && !m.file_type().is_symlink()
            && m.is_file()
        {
            let _ = fs::remove_file(&p);
        }
    }
    let Ok(exe) = std::env::current_exe() else {
        return (0, String::new());
    };
    let mut cmd = Command::new(exe);
    cmd.arg("--no-browser")
        .env("OPENBOX_DATA_DIR", data_dir)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    let spawn_ok = cmd.spawn().is_ok();
    if !spawn_ok {
        return (0, String::new());
    }
    let deadline = Instant::now() + Duration::from_secs(15);
    while Instant::now() < deadline {
        let p = read_port_file(data_dir);
        let t = read_token_file(data_dir);
        if server_responds(host, p, &t) {
            return (p, t);
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    (0, String::new())
}

pub fn dispatch_uri(uri: &str, data_dir: &Path, open_browser: bool) -> Option<i32> {
    let host = "127.0.0.1";
    let mut port = read_port_file(data_dir);
    let mut token = read_token_file(data_dir);
    let parsed = parse_uri(uri);
    let action = parsed
        .get("action")
        .and_then(Value::as_str)
        .unwrap_or("start");
    if action == "start" {
        // Stale `server.port`/`server.token` files outlive a crashed server, so a start
        // link must prove the server answers before opening a dead tab. Returning `None`
        // boots the server instead (RH-186).
        if token.is_empty() || port == 0 || !server_responds(host, port, &token) {
            return None;
        }
        if open_browser {
            let _ = open_url(&format!("http://{host}:{port}/?token={token}"));
        }
        return Some(0);
    }
    let needs_token = matches!(action, "launch" | "resume");
    if port == 0
        || (needs_token && token.is_empty())
        || (!token.is_empty() && !server_responds(host, port, &token))
    {
        let (p, t) = start_server_and_wait(data_dir, host);
        port = p;
        token = t;
        if port == 0 {
            eprintln!("OpenBox could not start its local server.");
            return Some(1);
        }
    }
    let id = parsed
        .get("id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let query = parsed.get("query").and_then(Value::as_str).unwrap_or("");
    let base = format!("http://{host}:{port}");
    match action {
        "launch" | "resume" => {
            if id.is_empty() {
                eprintln!("Game id is required.");
                return Some(1);
            }
            // An all-digit id that overflows `i64` must not silently become index 0,
            // which launched the wrong game; fall back to the stable-id form (RH-186).
            let body = if id.chars().all(|c| c.is_ascii_digit()) {
                match id.parse::<i64>() {
                    Ok(n) => json!({"id": n}),
                    Err(_) => json!({"game_id": id}),
                }
            } else {
                json!({"game_id": id})
            };
            let route = if action == "launch" {
                "/api/v2/launch"
            } else {
                "/api/v2/resume"
            };
            let headers = [
                ("X-OpenBox-Token", token),
                ("Content-Type", "application/json".to_owned()),
            ];
            let payload = serde_json::to_vec(&body).unwrap_or_default();
            match loopback_request(
                reqwest::Method::POST,
                &format!("{base}{route}"),
                &headers,
                Some(payload),
                HttpRequestOpts::new(30, 4 * 1024 * 1024),
            ) {
                Ok(r) if r.status < 400 => Some(0),
                Ok(r) => {
                    eprintln!(
                        "Request failed ({}): {}",
                        r.status,
                        String::from_utf8_lossy(&r.body)
                    );
                    Some(1)
                }
                Err(e) => {
                    eprintln!("{e}");
                    Some(1)
                }
            }
        }
        "showgame" | "game" | "moment" | "clip" | "search" | "bigbox" | "fullscreen"
        | "settings" => {
            let url = build_launch_url(&base, action, id, query);
            if open_browser {
                let _ = open_url(&url);
            } else {
                println!("{url}");
            }
            Some(0)
        }
        other => {
            eprintln!("Unknown deeplink action: {other}");
            Some(1)
        }
    }
}

/// Upper bound on how long the picker may stay open, mirroring the Python launcher's
/// `subprocess` timeout.
const LAUNCHER_TIMEOUT: Duration = Duration::from_secs(30);

pub fn run_keyboard_launcher(app_root: &Path) -> i32 {
    let picker = ["rofi", "wofi", "dmenu"]
        .into_iter()
        .find(|cand| which(cand).is_some());
    let Some(picker) = picker else {
        eprintln!("Install rofi, wofi, or dmenu for the keyboard launcher.");
        return 1;
    };
    for cand in [
        app_root.join("scripts/openbox-launcher.sh"),
        app_root.join("openbox-launcher.sh"),
    ] {
        if cand.is_file() {
            return Command::new(cand)
                .arg(picker)
                .status()
                .map(|s| s.code().unwrap_or(1))
                .unwrap_or(1);
        }
    }
    let menu = "#bigbox\tOpen Big Box\n#settings\tOpen Settings\n/search\tSearch library\n/refresh\tRefresh library imports";
    let mut cmd = match picker {
        "rofi" => {
            let mut c = Command::new("rofi");
            c.args([
                "-dmenu",
                "-i",
                "-p",
                "OpenBox",
                "-kb-custom-1",
                "Control-Return",
            ]);
            c
        }
        "wofi" => {
            let mut c = Command::new("wofi");
            c.args(["--dmenu", "--prompt", "OpenBox"]);
            c
        }
        _ => {
            let mut c = Command::new("dmenu");
            c.args(["-i", "-p", "OpenBox"]);
            c
        }
    };
    let Ok(mut child) = cmd
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
    else {
        return 0;
    };
    if let Some(mut stdin) = child.stdin.take() {
        use std::io::Write;
        let _ = stdin.write_all(menu.as_bytes());
    }
    // Drain stdout on its own thread so a picker that writes more than a pipe buffer
    // cannot deadlock the bounded wait below.
    let stdout = child.stdout.take();
    let reader = std::thread::spawn(move || {
        use std::io::Read;
        let mut buf = String::new();
        if let Some(mut out) = stdout {
            let _ = out.read_to_string(&mut buf);
        }
        buf
    });
    // A picker left open (no tty, hung dmenu) must not hang the launcher forever; the
    // Python launcher bounds it at 30s too (RH-186).
    let deadline = Instant::now() + LAUNCHER_TIMEOUT;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    break None;
                }
                std::thread::sleep(Duration::from_millis(25));
            }
            Err(_) => {
                let _ = child.kill();
                break None;
            }
        }
    };
    let selection = reader.join().unwrap_or_default().trim().to_owned();
    let Some(status) = status else {
        return 0;
    };
    if !status.success() {
        return 0;
    }
    if selection.starts_with("#bigbox") {
        println!("openbox://bigbox");
    } else if selection.starts_with("#settings") {
        println!("openbox://settings");
    } else if selection.starts_with("/search") {
        // Without this branch the menu entry printed its raw "#search<TAB>label" line,
        // which is not a deeplink (RH-186). Mirrors parity_deeplinks.py.
        let query = read_search_query();
        if !query.is_empty() {
            println!("openbox://search/{}", quote_path(&query));
        }
    } else if selection.starts_with("/refresh") {
        println!("openbox://start");
    } else if !selection.is_empty() {
        println!("{selection}");
    }
    0
}

/// Ask for a search query on stdin, or return `""` when stdin is not a terminal.
fn read_search_query() -> String {
    use std::io::{BufRead, Write};
    print!("Search: ");
    let _ = std::io::stdout().flush();
    let mut line = String::new();
    match std::io::stdin().lock().read_line(&mut line) {
        Ok(0) | Err(_) => String::new(),
        Ok(_) => line.trim().to_owned(),
    }
}

pub fn launcher_menu_items(games: &[Value]) -> Vec<Value> {
    let mut items = vec![
        json!({"id": "bigbox", "label": "Open Big Box"}),
        json!({"id": "settings", "label": "Open Settings"}),
        json!({"id": "search", "label": "Search library"}),
    ];
    for (idx, game) in games.iter().take(40).enumerate() {
        if let Some(name) = game
            .get("name")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        {
            let id = game.get("id").and_then(Value::as_i64).unwrap_or(idx as i64);
            items.push(json!({"id": format!("launch:{id}"), "label": name}));
        }
    }
    items
}
