//! OBS WebSocket 5.x client for Record That (`pkg/parity/parity_obs_bridge.py`).

use std::time::Duration;

use base64::Engine;
use base64::engine::general_purpose::STANDARD as B64;
use futures_util::{SinkExt, StreamExt};
use openbox_metadata::http::block_on_io;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use tokio::time::timeout;
use tokio_tungstenite::tungstenite::Message;
use url::Url;
use uuid::Uuid;

pub const DEFAULT_HOST: &str = "127.0.0.1";
pub const DEFAULT_PORT: u16 = 4455;
pub const DEFAULT_TIMEOUT_SECS: f64 = 5.0;
pub const MAX_TIMEOUT_SECS: f64 = 30.0;
/// Cap on buffered `op: 5` events while a request response is pending.
pub const MAX_BUFFERED_EVENTS: usize = 64;
pub const RPC_VERSION: u32 = 1;
/// Explicit opt-in for a deployment that really talks to a remote OBS host.
pub const ALLOW_REMOTE_ENV: &str = "OPENBOX_ALLOW_REMOTE_OBS";

/// OBS is a local integration: any other host would turn a saved setting into
/// an SSRF primitive (metadata IPs, internal services) or ship the SHA-256
/// challenge response to a remote peer.
const LOOPBACK_HOSTS: [&str; 3] = ["127.0.0.1", "::1", "localhost"];

#[derive(Debug, Clone, thiserror::Error)]
pub enum ObsError {
    #[error("{0}")]
    InvalidConfig(String),
    #[error("{0}")]
    Unavailable(String),
    #[error("{0}")]
    Timeout(String),
    #[error("{0}")]
    Protocol(String),
    #[error("{0}")]
    Authentication(String),
    #[error("{0}")]
    Request(String),
}

fn invalid_config(message: &str) -> ObsError {
    ObsError::InvalidConfig(message.to_owned())
}

/// True for characters that cannot be rendered into a `Host` header or an HTTP
/// request line: whitespace (including the ASCII space), controls, and
/// non-ASCII.
fn has_unsafe_chars(value: &str) -> bool {
    value.chars().any(|c| c <= ' ' || c >= '\u{7f}')
}

fn remote_obs_flag(value: Option<&str>) -> bool {
    matches!(
        value.unwrap_or("").trim().to_ascii_lowercase().as_str(),
        "1" | "true" | "yes" | "on"
    )
}

fn remote_obs_allowed() -> bool {
    remote_obs_flag(std::env::var(ALLOW_REMOTE_ENV).ok().as_deref())
}

fn validate_host(host: &str, allow_remote: bool) -> Result<(), ObsError> {
    if host.is_empty() || has_unsafe_chars(host) {
        return Err(invalid_config("OBS host is invalid."));
    }
    let normalized = host
        .trim_matches(|c| c == '[' || c == ']')
        .to_ascii_lowercase();
    if allow_remote || LOOPBACK_HOSTS.contains(&normalized.as_str()) {
        return Ok(());
    }
    Err(invalid_config(
        "OBS WebSocket endpoint must target the local machine.",
    ))
}

fn validate_request_target(target: &str) -> Result<(), ObsError> {
    if !target.starts_with('/') || has_unsafe_chars(target) {
        return Err(invalid_config("OBS WebSocket endpoint path is invalid."));
    }
    Ok(())
}

fn validate_port(port: u16) -> Result<(), ObsError> {
    if port == 0 {
        return Err(invalid_config("OBS port must be between 1 and 65535."));
    }
    Ok(())
}

pub fn parse_endpoint(
    endpoint: Option<&str>,
    default_host: &str,
    default_port: u16,
) -> Result<(String, u16, String), ObsError> {
    let allow_remote = remote_obs_allowed();
    let fallback_host = default_host.trim();
    validate_host(fallback_host, allow_remote)?;
    validate_port(default_port)?;
    let raw = endpoint.unwrap_or("").trim();
    if raw.is_empty() {
        return Ok((fallback_host.to_owned(), default_port, "/".to_owned()));
    }
    // `Url::parse` percent-encodes or drops raw whitespace, so reject it before
    // parsing instead of validating a rewritten URL.
    if has_unsafe_chars(raw) {
        return Err(invalid_config("OBS WebSocket endpoint is invalid."));
    }
    let normalized = if raw.contains("://") {
        raw.to_owned()
    } else {
        format!("ws://{raw}")
    };
    let parsed = Url::parse(&normalized).map_err(|error| match error {
        url::ParseError::InvalidPort => {
            invalid_config("OBS WebSocket endpoint has an invalid port.")
        }
        _ => invalid_config("OBS WebSocket endpoint is invalid."),
    })?;
    if !parsed.scheme().eq_ignore_ascii_case("ws") {
        return Err(invalid_config("OBS WebSocket endpoint must use ws://."));
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(invalid_config(
            "OBS WebSocket credentials belong in settings, not the URL.",
        ));
    }
    if parsed.fragment().is_some() {
        return Err(invalid_config(
            "OBS WebSocket endpoint must not contain a fragment.",
        ));
    }
    if parsed.query().is_some() {
        return Err(invalid_config(
            "OBS WebSocket endpoint must not contain a query string.",
        ));
    }
    let host = parsed
        .host_str()
        .ok_or_else(|| invalid_config("OBS WebSocket endpoint has no host."))?
        .to_owned();
    validate_host(&host, allow_remote)?;
    let port = parsed.port().unwrap_or(default_port);
    validate_port(port)?;
    let mut target = parsed.path().to_owned();
    if target.is_empty() {
        target = "/".to_owned();
    }
    validate_request_target(&target)?;
    Ok((host, port, target))
}

pub fn build_authentication(
    password: Option<&str>,
    salt: &str,
    challenge: &str,
) -> Result<String, ObsError> {
    let Some(pw) = password else {
        return Err(ObsError::Authentication(
            "OBS requires a WebSocket password.".to_owned(),
        ));
    };
    let mut h1 = Sha256::new();
    h1.update(pw.as_bytes());
    h1.update(salt.as_bytes());
    let secret = B64.encode(h1.finalize());

    let mut h2 = Sha256::new();
    h2.update(secret.as_bytes());
    h2.update(challenge.as_bytes());
    Ok(B64.encode(h2.finalize()))
}

pub fn replay_enabled(settings: Option<&Map<String, Value>>) -> bool {
    let Some(map) = settings else {
        return false;
    };
    match map.get("obs_replay_enabled") {
        Some(Value::Bool(b)) => *b,
        Some(Value::String(s)) => {
            matches!(
                s.trim().to_lowercase().as_str(),
                "1" | "true" | "yes" | "on"
            )
        }
        Some(Value::Number(n)) => n.as_f64().is_some_and(|x| x != 0.0),
        _ => false,
    }
}

/// A numeric setting, accepting a JSON number or a numeric string (`"4455"`).
fn numeric_setting(value: &Value) -> Option<f64> {
    match value {
        Value::Number(n) => n.as_f64(),
        Value::String(s) => s.trim().parse::<f64>().ok(),
        _ => None,
    }
}

fn first_str<'a>(settings: &'a Map<String, Value>, keys: &[&str]) -> Option<&'a str> {
    for k in keys {
        if let Some(s) = settings.get(*k).and_then(Value::as_str)
            && !s.is_empty()
        {
            return Some(s);
        }
    }
    None
}

#[derive(Debug, Clone)]
pub struct ObsConfig {
    pub host: String,
    pub port: u16,
    pub target: String,
    pub password: Option<String>,
    pub timeout_secs: f64,
}

impl ObsConfig {
    pub fn from_settings(settings: &Map<String, Value>) -> Result<Self, ObsError> {
        let endpoint = first_str(
            settings,
            &["obs_websocket_url", "obs_ws_url", "obs_url", "obs_endpoint"],
        );
        let host = first_str(settings, &["obs_websocket_host", "obs_ws_host", "obs_host"])
            .unwrap_or(DEFAULT_HOST);
        // Settings reach this crate as user JSON, so `"4455"` is as likely as `4455`;
        // only accepting numbers silently ignored a string-encoded port.
        let port = ["obs_websocket_port", "obs_ws_port", "obs_port"]
            .iter()
            .find_map(|k| settings.get(*k).and_then(numeric_setting))
            .and_then(|p| {
                // 4455 and "4455" both mean port 4455; a fractional or out-of-range
                // value is not a port at all.
                (p.fract() == 0.0 && (1.0..=65535.0).contains(&p)).then_some(p as u16)
            })
            .unwrap_or(DEFAULT_PORT);
        let password = first_str(
            settings,
            &["obs_websocket_password", "obs_ws_password", "obs_password"],
        )
        .map(str::to_owned);
        let timeout_secs = ["obs_websocket_timeout", "obs_timeout"]
            .iter()
            .find_map(|k| settings.get(*k).and_then(numeric_setting))
            .filter(|t| t.is_finite() && *t > 0.0)
            .unwrap_or(DEFAULT_TIMEOUT_SECS)
            .min(MAX_TIMEOUT_SECS);
        let (h, p, t) = parse_endpoint(endpoint, host, port)?;
        Ok(Self {
            host: h,
            port: p,
            target: t,
            password,
            timeout_secs,
        })
    }

    pub fn ws_url(&self) -> String {
        let host_part = if self.host.contains(':') && !self.host.starts_with('[') {
            format!("[{}]", self.host)
        } else {
            self.host.clone()
        };
        format!("ws://{}:{}{}", host_part, self.port, self.target)
    }

    /// Re-validate the resolved endpoint before a socket is dialed, so a
    /// hand-built config cannot bypass `parse_endpoint`.
    pub fn validate(&self) -> Result<(), ObsError> {
        validate_host(&self.host, remote_obs_allowed())?;
        validate_port(self.port)?;
        validate_request_target(&self.target)?;
        if !(self.timeout_secs.is_finite() && self.timeout_secs > 0.0) {
            return Err(invalid_config("OBS timeout must be a positive number."));
        }
        Ok(())
    }
}

fn saved_replay_path(val: &Value) -> String {
    if let Some(s) = val.as_str() {
        return s.trim().to_owned();
    }
    let Some(obj) = val.as_object() else {
        return String::new();
    };
    for key in [
        "savedFilename",
        "saved_filename",
        "savedReplayPath",
        "saved_replay_path",
        "filename",
        "path",
    ] {
        if let Some(s) = obj.get(key).and_then(Value::as_str)
            && !s.trim().is_empty()
        {
            return s.trim().to_owned();
        }
    }
    String::new()
}

fn saved_replay_event(msg: &Value) -> Option<Value> {
    if msg.get("op").and_then(Value::as_u64) != Some(5) {
        return None;
    }
    let d = msg.get("d")?.as_object()?;
    if d.get("eventType").and_then(Value::as_str) != Some("ReplayBufferSaved") {
        return None;
    }
    let path = saved_replay_path(d.get("eventData")?);
    if path.is_empty() {
        None
    } else {
        Some(json!({"savedFilename": path}))
    }
}

/// Read one JSON text message from OBS before `deadline`.
///
/// The timeout used to be re-armed on every frame, so a peer that answered each `Ping`
/// with a `Pong` (or streamed `op: 5` events) could keep a capture request alive
/// forever. The deadline is absolute now: keep-alive frames consume the same budget.
async fn read_obs_json(
    ws: &mut tokio_tungstenite::WebSocketStream<
        tokio_tungstenite::MaybeTlsStream<tokio::net::TcpStream>,
    >,
    deadline: tokio::time::Instant,
) -> Result<Value, ObsError> {
    loop {
        let remaining = deadline.saturating_duration_since(tokio::time::Instant::now());
        if remaining.is_zero() {
            return Err(ObsError::Timeout(
                "OBS WebSocket operation timed out.".to_owned(),
            ));
        }
        let next = timeout(remaining, ws.next())
            .await
            .map_err(|_| ObsError::Timeout("OBS WebSocket operation timed out.".to_owned()))?;
        match next {
            Some(Ok(Message::Text(txt))) => {
                return serde_json::from_str::<Value>(&txt).map_err(|_| {
                    ObsError::Protocol("OBS WebSocket message is not valid JSON.".to_owned())
                });
            }
            Some(Ok(Message::Ping(data))) => {
                let _ = ws.send(Message::Pong(data)).await;
            }
            Some(Ok(Message::Pong(_))) => continue,
            Some(Ok(Message::Close(_))) | None => {
                return Err(ObsError::Unavailable(
                    "OBS WebSocket peer closed the connection.".to_owned(),
                ));
            }
            Some(Ok(_)) => {
                return Err(ObsError::Protocol(
                    "OBS WebSocket message is not JSON text.".to_owned(),
                ));
            }
            Some(Err(e)) => {
                return Err(ObsError::Unavailable(format!("OBS WebSocket error: {e}")));
            }
        }
    }
}

async fn obs_request_async(
    cfg: &ObsConfig,
    request_type: &str,
    request_data: Option<Value>,
    wait_for_replay_event: bool,
) -> Result<Value, ObsError> {
    let dur = Duration::from_secs_f64(cfg.timeout_secs);
    cfg.validate()?;
    let url = cfg.ws_url();
    // One budget for the handshake: Hello + Identify share it, so a chatty peer cannot
    // extend the handshake indefinitely.
    let handshake_deadline = tokio::time::Instant::now() + dur;
    let (mut ws, _) = timeout(dur, tokio_tungstenite::connect_async(&url))
        .await
        .map_err(|_| ObsError::Timeout("OBS WebSocket connection timed out.".to_owned()))?
        .map_err(|e| ObsError::Unavailable(format!("OBS WebSocket is unavailable: {e}")))?;

    // 1. Hello (op 0)
    let hello = read_obs_json(&mut ws, handshake_deadline).await?;
    if hello.get("op").and_then(Value::as_u64) != Some(0) {
        return Err(ObsError::Protocol(
            "OBS WebSocket Hello message is invalid.".to_owned(),
        ));
    }
    let hello_d = hello
        .get("d")
        .and_then(Value::as_object)
        .ok_or_else(|| ObsError::Protocol("OBS WebSocket Hello message is invalid.".to_owned()))?;

    let mut identify = Map::new();
    identify.insert("rpcVersion".into(), json!(RPC_VERSION));
    if let Some(auth) = hello_d.get("authentication").and_then(Value::as_object) {
        let salt = auth.get("salt").and_then(Value::as_str).unwrap_or("");
        let challenge = auth.get("challenge").and_then(Value::as_str).unwrap_or("");
        if salt.is_empty() || challenge.is_empty() {
            return Err(ObsError::Protocol(
                "OBS WebSocket authentication challenge is incomplete.".to_owned(),
            ));
        }
        let resp = build_authentication(cfg.password.as_deref(), salt, challenge)?;
        identify.insert("authentication".into(), Value::String(resp));
    }

    // 2. Identify (op 1) -> Identified (op 2)
    let id_msg = json!({"op": 1, "d": identify});
    ws.send(Message::Text(id_msg.to_string().into()))
        .await
        .map_err(|_| ObsError::Unavailable("OBS WebSocket send failed.".to_owned()))?;
    loop {
        let msg = read_obs_json(&mut ws, handshake_deadline).await?;
        match msg.get("op").and_then(Value::as_u64) {
            Some(2) => break,
            Some(5) => continue,
            _ => {
                return Err(ObsError::Protocol(
                    "OBS WebSocket Identify was not accepted.".to_owned(),
                ));
            }
        }
    }

    // 3. Request (op 6) -> RequestResponse (op 7)
    let req_id = Uuid::new_v4().to_string();
    let mut d = Map::new();
    d.insert("requestType".into(), json!(request_type));
    d.insert("requestId".into(), json!(req_id));
    if let Some(rd) = request_data {
        d.insert("requestData".into(), rd);
    }
    ws.send(Message::Text(json!({"op": 6, "d": d}).to_string().into()))
        .await
        .map_err(|_| ObsError::Unavailable("OBS WebSocket send failed.".to_owned()))?;

    let resp_deadline = tokio::time::Instant::now() + dur;
    let mut events = Vec::new();
    let response_data = loop {
        let remaining = resp_deadline.saturating_duration_since(tokio::time::Instant::now());
        if remaining.is_zero() {
            let _ = ws.close(None).await;
            return Err(ObsError::Timeout(
                "OBS WebSocket response timed out.".to_owned(),
            ));
        }
        let msg = read_obs_json(&mut ws, tokio::time::Instant::now() + remaining).await?;
        match msg.get("op").and_then(Value::as_u64) {
            Some(5) => {
                // A chatty event stream must not grow this buffer without bound while the
                // request response is pending (Python caps it at 64 as well).
                if events.len() >= MAX_BUFFERED_EVENTS {
                    events.remove(0);
                }
                events.push(msg);
                continue;
            }
            Some(7) => {
                let rd = msg.get("d").and_then(Value::as_object).ok_or_else(|| {
                    ObsError::Protocol("OBS request response opcode is invalid.".to_owned())
                })?;
                if rd.get("requestId").and_then(Value::as_str) != Some(req_id.as_str()) {
                    continue;
                }
                let ok = rd
                    .get("requestStatus")
                    .and_then(|s| s.get("result"))
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                if !ok {
                    let code = rd
                        .get("requestStatus")
                        .and_then(|s| s.get("code"))
                        .map(Value::to_string)
                        .unwrap_or_else(|| "unknown".to_owned());
                    return Err(ObsError::Request(format!(
                        "OBS request {request_type} failed ({code})"
                    )));
                }
                break rd.get("responseData").cloned().unwrap_or_else(|| json!({}));
            }
            _ => {
                return Err(ObsError::Protocol(
                    "OBS request response opcode is invalid.".to_owned(),
                ));
            }
        }
    };

    if wait_for_replay_event {
        if !saved_replay_path(&response_data).is_empty() {
            let _ = ws.close(None).await;
            return Ok(response_data);
        }
        for ev in &events {
            if let Some(found) = saved_replay_event(ev) {
                let _ = ws.close(None).await;
                return Ok(found);
            }
        }
        let replay_deadline = tokio::time::Instant::now() + dur;
        loop {
            let remaining = replay_deadline.saturating_duration_since(tokio::time::Instant::now());
            if remaining.is_zero() {
                let _ = ws.close(None).await;
                return Err(ObsError::Timeout("OBS replay event timed out.".to_owned()));
            }
            let msg = read_obs_json(&mut ws, tokio::time::Instant::now() + remaining).await?;
            if let Some(found) = saved_replay_event(&msg) {
                let _ = ws.close(None).await;
                return Ok(found);
            }
        }
    }

    let _ = ws.close(None).await;
    Ok(response_data)
}

pub fn save_replay_buffer(settings: Option<&Map<String, Value>>) -> Option<Value> {
    let map = settings?;
    if !replay_enabled(Some(map)) {
        return None;
    }
    let cfg = ObsConfig::from_settings(map).ok()?;
    block_on_io(async { obs_request_async(&cfg, "SaveReplayBuffer", None, true).await }).ok()
}

pub fn arm_replay_buffer(settings: Option<&Map<String, Value>>) -> Option<Value> {
    let map = settings?;
    if !replay_enabled(Some(map)) {
        return None;
    }
    let cfg = ObsConfig::from_settings(map).ok()?;
    let status =
        block_on_io(async { obs_request_async(&cfg, "GetReplayBufferStatus", None, false).await })
            .ok()?;
    let active = [
        "outputActive",
        "replayBufferActive",
        "replay_buffer_active",
        "active",
    ]
    .iter()
    .any(|k| status.get(*k).and_then(Value::as_bool) == Some(true));
    if active {
        return Some(json!({"armed": true, "owned": false, "status": status}));
    }
    let started =
        block_on_io(async { obs_request_async(&cfg, "StartReplayBuffer", None, false).await })
            .ok()?;
    Some(json!({"armed": true, "owned": true, "status": started}))
}

pub fn disarm_replay_buffer(settings: Option<&Map<String, Value>>) -> Option<Value> {
    let map = settings?;
    if !replay_enabled(Some(map)) {
        return None;
    }
    let cfg = ObsConfig::from_settings(map).ok()?;
    block_on_io(async { obs_request_async(&cfg, "StopReplayBuffer", None, false).await }).ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn string_encoded_port_and_timeout_settings_are_honoured() {
        // RH-144: only JSON numbers were read, so `"4455"` from the settings UI was ignored.
        let mut settings = Map::new();
        settings.insert("obs_websocket_port".to_owned(), json!("4455"));
        settings.insert("obs_websocket_timeout".to_owned(), json!("7.5"));
        let cfg = ObsConfig::from_settings(&settings).expect("config");
        assert_eq!(cfg.port, 4455);
        assert!((cfg.timeout_secs - 7.5).abs() < f64::EPSILON);

        let mut numbers = Map::new();
        numbers.insert("obs_websocket_port".to_owned(), json!(4460));
        numbers.insert("obs_websocket_timeout".to_owned(), json!(3));
        let cfg = ObsConfig::from_settings(&numbers).expect("config");
        assert_eq!(cfg.port, 4460);
        assert!((cfg.timeout_secs - 3.0).abs() < f64::EPSILON);

        // A fractional or out-of-range port is not a port.
        let mut bad = Map::new();
        bad.insert("obs_websocket_port".to_owned(), json!("4455.5"));
        assert_eq!(
            ObsConfig::from_settings(&bad).expect("config").port,
            DEFAULT_PORT
        );
        assert_eq!(numeric_setting(&json!(" 12 ")), Some(12.0));
        assert_eq!(numeric_setting(&json!("nope")), None);
    }

    #[test]
    fn buffered_events_are_capped() {
        // RH-144: `events` was unbounded while the request response was pending.
        assert_eq!(MAX_BUFFERED_EVENTS, 64);
    }

    #[test]
    fn endpoint_accepts_loopback_hosts() {
        assert_eq!(
            parse_endpoint(Some("ws://127.0.0.1:4455/"), DEFAULT_HOST, DEFAULT_PORT).unwrap(),
            ("127.0.0.1".to_owned(), 4455, "/".to_owned())
        );
        assert_eq!(
            parse_endpoint(Some("ws://[::1]:4455/obs"), DEFAULT_HOST, DEFAULT_PORT).unwrap(),
            ("[::1]".to_owned(), 4455, "/obs".to_owned())
        );
        assert_eq!(
            parse_endpoint(Some("localhost:4455"), DEFAULT_HOST, DEFAULT_PORT).unwrap(),
            ("localhost".to_owned(), 4455, "/".to_owned())
        );
        assert_eq!(
            parse_endpoint(None, DEFAULT_HOST, DEFAULT_PORT).unwrap(),
            (DEFAULT_HOST.to_owned(), DEFAULT_PORT, "/".to_owned())
        );
        // A percent-encoded space is inert path data, not a request-line token.
        assert_eq!(
            parse_endpoint(
                Some("ws://127.0.0.1:4455/a%20b"),
                DEFAULT_HOST,
                DEFAULT_PORT
            )
            .unwrap()
            .2,
            "/a%20b".to_owned()
        );
    }

    #[test]
    fn endpoint_rejects_remote_hosts() {
        for endpoint in [
            "ws://169.254.169.254:80/latest/meta-data/",
            "ws://attacker.example:4455/",
            "ws://10.0.0.1:6379/",
        ] {
            let err = parse_endpoint(Some(endpoint), DEFAULT_HOST, DEFAULT_PORT).unwrap_err();
            assert_eq!(
                err.to_string(),
                "OBS WebSocket endpoint must target the local machine.",
                "{endpoint}"
            );
        }
        for host in ["169.254.169.254", "attacker.example"] {
            assert!(parse_endpoint(None, host, DEFAULT_PORT).is_err(), "{host}");
        }
        // Only the explicit opt-in admits a remote host.
        assert!(remote_obs_flag(Some("1")));
        assert!(remote_obs_flag(Some(" TRUE ")));
        assert!(!remote_obs_flag(None));
        assert!(!remote_obs_flag(Some("0")));
        assert!(validate_host("192.168.1.5", true).is_ok());
        assert!(validate_host("192.168.1.5", false).is_err());
    }

    #[test]
    fn endpoint_rejects_invalid_ports() {
        let err =
            parse_endpoint(Some("ws://127.0.0.1:99999/"), DEFAULT_HOST, DEFAULT_PORT).unwrap_err();
        assert_eq!(
            err.to_string(),
            "OBS WebSocket endpoint has an invalid port."
        );
        assert!(parse_endpoint(Some("ws://127.0.0.1:0/"), DEFAULT_HOST, DEFAULT_PORT).is_err());
        assert!(parse_endpoint(None, DEFAULT_HOST, 0).is_err());
    }

    #[test]
    fn endpoint_rejects_request_line_injection() {
        for endpoint in [
            "ws://127.0.0.1:4455/a HTTP/1.0",
            "ws://127.0.0.1:4455/a\r\nX-Injected: 1",
            "ws://127.0.0.1:4455/\u{1}bad",
            "ws://127.0.0.1:4455/path?rpc=1",
            "ws://127.0.0.1:4455/path#fragment",
        ] {
            assert!(
                parse_endpoint(Some(endpoint), DEFAULT_HOST, DEFAULT_PORT).is_err(),
                "{endpoint}"
            );
        }
        assert!(validate_request_target("/a HTTP/1.0").is_err());
        assert!(validate_request_target("/\u{7f}").is_err());
        assert!(validate_request_target("HTTP/1.0").is_err());
        assert!(validate_request_target("/").is_ok());
        assert!(validate_host("127.0.0.1\r\nX: 1", true).is_err());
    }

    #[test]
    fn config_validate_blocks_hand_built_endpoints() {
        let base = ObsConfig {
            host: DEFAULT_HOST.to_owned(),
            port: DEFAULT_PORT,
            target: "/".to_owned(),
            password: None,
            timeout_secs: 1.0,
        };
        assert!(base.validate().is_ok());
        assert_eq!(base.ws_url(), "ws://127.0.0.1:4455/");

        let injected = ObsConfig {
            target: "/a HTTP/1.0".to_owned(),
            ..base.clone()
        };
        assert_eq!(
            injected.validate().unwrap_err().to_string(),
            "OBS WebSocket endpoint path is invalid."
        );

        let remote = ObsConfig {
            host: "169.254.169.254".to_owned(),
            port: 80,
            ..base.clone()
        };
        assert_eq!(
            remote.validate().unwrap_err().to_string(),
            "OBS WebSocket endpoint must target the local machine."
        );

        assert!(
            ObsConfig {
                port: 0,
                ..base.clone()
            }
            .validate()
            .is_err()
        );
        assert!(
            ObsConfig {
                timeout_secs: f64::NAN,
                ..base.clone()
            }
            .validate()
            .is_err()
        );
    }

    #[test]
    fn from_settings_rejects_remote_endpoint() {
        let mut settings = Map::new();
        settings.insert(
            "obs_websocket_url".to_owned(),
            json!("ws://169.254.169.254:80/latest/meta-data/"),
        );
        assert!(ObsConfig::from_settings(&settings).is_err());
        settings.insert(
            "obs_websocket_url".to_owned(),
            json!("ws://127.0.0.1:4455/"),
        );
        let cfg = ObsConfig::from_settings(&settings).unwrap();
        assert_eq!(
            (cfg.host.as_str(), cfg.port, cfg.target.as_str()),
            ("127.0.0.1", 4455, "/")
        );
    }
}
