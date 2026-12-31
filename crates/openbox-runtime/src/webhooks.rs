//! Signed, bounded, asynchronous webhook delivery for OpenBox automation.
//! Mirrors `automation.py`.

use std::net::{IpAddr, ToSocketAddrs};
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

use hmac::{Hmac, Mac};
use openbox_io::{PublicDnsResolver, is_public_ip};
use parking_lot::Mutex;
use serde_json::{Map, Value, json};
use sha2::Sha256;
use tokio::sync::{Notify, mpsc};
use uuid::Uuid;

pub const MAX_URL_LENGTH: usize = 2048;
pub const MAX_ENVELOPE_BYTES: usize = 64 * 1024;
pub const DEFAULT_MAX_PENDING: usize = 128;
pub const DEFAULT_ATTEMPTS: u32 = 3;
pub const MAX_ATTEMPTS: u32 = 5;
pub const DEFAULT_TIMEOUT: u64 = 5;
pub const MAX_TIMEOUT: u64 = 15;
pub const MAX_WEBHOOKS: usize = 32;
pub const SOURCE_NAME: &str = "openbox";
pub const ENVELOPE_VERSION: u32 = 1;
pub const SIGNATURE_HEADER: &str = "X-OpenBox-Signature";

const ATTEMPT_DELAYS_SECS: &[f64] = &[1.0, 2.0, 4.0, 8.0];
const MAX_RETRY_AFTER_SECS: f64 = 30.0;

pub const EVENT_TYPES: &[&str] = &[
    "session.started",
    "session.stopped",
    "queue.advanced",
    "library.imported",
    "library.changed",
    "metadata.synced",
    "backup.created",
    "update.installed",
    "plugin.changed",
];

fn allowlist_for(event: &str) -> Option<&'static [&'static str]> {
    Some(match event {
        "session.started" => &["launch_id", "game_id", "name", "platform", "started_at"],
        "session.stopped" => &[
            "launch_id",
            "game_id",
            "name",
            "seconds",
            "exit_code",
            "timed_out",
            "started_at",
            "stopped_at",
        ],
        "queue.advanced" => &["from_game_id", "from_entry_id", "to_game_id", "to_entry_id"],
        "library.imported" => &["source", "found", "added"],
        "library.changed" => &["action", "game_ids", "count"],
        "metadata.synced" => &["status"],
        "backup.created" => &["archive_name", "items"],
        "update.installed" => &["version"],
        "plugin.changed" => &["action", "plugin"],
        _ => return None,
    })
}

pub fn utc_now() -> String {
    jiff::Timestamp::now().to_string()
}

pub fn new_event_id() -> String {
    format!("evt-{}", Uuid::new_v4().simple())
}

pub fn build_event(
    event: &str,
    data: &Value,
    event_id: Option<&str>,
    timestamp: Option<&str>,
) -> Result<Value, String> {
    let Some(allowed) = allowlist_for(event) else {
        return Err(format!("Unknown webhook event type: {event}"));
    };
    let Some(obj) = data.as_object() else {
        return Err("Webhook event data must be an object.".to_owned());
    };
    let mut clean = Map::new();
    for &key in allowed {
        if let Some(val) = obj.get(key) {
            clean.insert(key.to_owned(), val.clone());
        }
    }
    let envelope = json!({
        "id": event_id.map(str::to_owned).unwrap_or_else(new_event_id),
        "type": event,
        "version": ENVELOPE_VERSION,
        "created_at": timestamp.map(str::to_owned).unwrap_or_else(utc_now),
        "source": SOURCE_NAME,
        "data": clean,
    });
    let bytes = serde_json::to_vec(&envelope).map_err(|e| e.to_string())?;
    if bytes.len() > MAX_ENVELOPE_BYTES {
        return Err("Webhook envelope exceeds the 64 KiB size limit.".to_owned());
    }
    Ok(envelope)
}

pub fn sign_event(secret: &str, timestamp: &str, body: &[u8]) -> String {
    let mut mac =
        Hmac::<Sha256>::new_from_slice(secret.as_bytes()).expect("HMAC accepts any key size");
    mac.update(timestamp.as_bytes());
    mac.update(b".");
    mac.update(body);
    hex::encode(mac.finalize().into_bytes())
}

fn is_loopback_host(host: &str) -> bool {
    // `localhost.` is the same DNS name as `localhost`: the static validator
    // already strips the trailing dot, so every delivery-time check must too.
    let lower = host.trim_end_matches('.').to_ascii_lowercase();
    if lower == "localhost" || lower == "localhost.localdomain" {
        return true;
    }
    lower
        .trim_matches(|c| c == '[' || c == ']')
        .parse::<IpAddr>()
        .map(|ip| ip.is_loopback())
        .unwrap_or(false)
}

/// `OPENBOX_ALLOW_HTTP_WEBHOOKS=1` opt-in, resolved through the allowlisted
/// `.env`-aware helper: the plain environment alone would silently ignore a
/// value configured in the OpenBox `.env` file.
fn http_webhooks_allowed() -> bool {
    openbox_io::ensure_env_loaded(None);
    openbox_io::env_value(&["OPENBOX_ALLOW_HTTP_WEBHOOKS"]) == "1"
}

fn validate_webhook_static(config: &Value) -> Result<(String, u16, bool), String> {
    let Some(obj) = config.as_object() else {
        return Err("Webhook configuration must be an object.".to_owned());
    };
    let Some(events) = obj.get("events").and_then(Value::as_array) else {
        return Err("Select at least one webhook event.".to_owned());
    };
    if events.is_empty() {
        return Err("Select at least one webhook event.".to_owned());
    }
    for ev in events {
        let name = ev.as_str().unwrap_or("");
        if !EVENT_TYPES.contains(&name) {
            return Err(format!("Unknown webhook event: {name}"));
        }
    }
    let raw_url = obj
        .get("url")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("");
    if raw_url.is_empty() {
        return Err("Webhook URL is required.".to_owned());
    }
    if raw_url.len() > MAX_URL_LENGTH {
        return Err("Webhook URL is too long.".to_owned());
    }
    let parsed = reqwest::Url::parse(raw_url).map_err(|_| "Webhook URL is not a valid URL.")?;
    let scheme = parsed.scheme();
    if scheme != "http" && scheme != "https" {
        return Err("Webhook URL must use http or https.".to_owned());
    }
    // `OPENBOX_ALLOW_HTTP_WEBHOOKS` is allowlisted in `openbox_io::env_config`,
    // which keeps `.env` values out of `std::env`; reading `std::env` directly
    // silently ignored a configured `.env` opt-in.
    if scheme == "http" && !http_webhooks_allowed() {
        return Err(
            "HTTP webhooks are disabled; enable them with OPENBOX_ALLOW_HTTP_WEBHOOKS=1."
                .to_owned(),
        );
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err("Webhook URLs may not embed credentials.".to_owned());
    }
    if parsed.fragment().is_some() {
        return Err("Webhook URLs may not contain a fragment.".to_owned());
    }
    let host = parsed
        .host_str()
        .map(|h| h.trim_end_matches('.'))
        .filter(|h| !h.is_empty())
        .ok_or_else(|| "Webhook URL must include a hostname.".to_owned())?
        .to_owned();
    let port = parsed.port_or_known_default().unwrap_or(80);
    let loopback = is_loopback_host(&host);
    Ok((host, port, loopback))
}

fn check_resolved_webhook_addrs(
    addrs: &[IpAddr],
    port: u16,
    loopback_host: bool,
    openbox_port: Option<u16>,
) -> Result<(), String> {
    if addrs.is_empty() {
        return Err("Webhook URL could not be resolved.".to_owned());
    }
    if loopback_host || addrs.iter().all(|ip| ip.is_loopback()) {
        if loopback_host && addrs.iter().any(|ip| !ip.is_loopback()) {
            return Err("Webhook loopback hostname resolved outside loopback.".to_owned());
        }
        if !loopback_host && addrs.iter().any(|ip| !is_public_ip(*ip)) {
            return Err("Webhook URLs may only target public addresses.".to_owned());
        }
        if let Some(ob_port) = openbox_port
            && ob_port == port
        {
            return Err("Webhook URL may not point at the running OpenBox server.".to_owned());
        }
    } else if addrs.iter().any(|ip| !is_public_ip(*ip)) {
        return Err("Webhook URLs may only target public addresses.".to_owned());
    }
    Ok(())
}

pub fn validate_webhook(config: &Value, openbox_port: Option<u16>) -> Result<(), String> {
    let (host, port, loopback) = validate_webhook_static(config)?;
    let addrs: Vec<IpAddr> = (host.as_str(), port)
        .to_socket_addrs()
        .map_err(|_| "Webhook URL could not be resolved.".to_owned())?
        .map(|sa| sa.ip())
        .collect();
    check_resolved_webhook_addrs(&addrs, port, loopback, openbox_port)
}

pub async fn validate_webhook_async(
    config: &Value,
    openbox_port: Option<u16>,
) -> Result<(), String> {
    let (host, port, loopback) = validate_webhook_static(config)?;
    let addrs: Vec<IpAddr> = tokio::net::lookup_host((host.as_str(), port))
        .await
        .map_err(|_| "Webhook URL could not be resolved.".to_owned())?
        .map(|sa| sa.ip())
        .collect();
    check_resolved_webhook_addrs(&addrs, port, loopback, openbox_port)
}

pub fn public_webhook_configs(state: &Value) -> Vec<Value> {
    let Some(arr) = state
        .get("settings")
        .and_then(|s| s.get("webhooks"))
        .and_then(Value::as_array)
    else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for item in arr.iter().take(MAX_WEBHOOKS) {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let mut pub_obj = Map::new();
        for (k, v) in obj {
            if k != "secret" {
                pub_obj.insert(k.clone(), v.clone());
            }
        }
        let secret_set = obj
            .get("secret")
            .and_then(Value::as_str)
            .is_some_and(|s| !s.is_empty());
        pub_obj.insert("secret_set".into(), Value::Bool(secret_set));
        out.push(Value::Object(pub_obj));
    }
    out
}

pub type WebhookResultCallback =
    Arc<dyn Fn(String, String, Option<u16>, String, String, bool) + Send + Sync>;

#[derive(Debug, Clone)]
struct DeliveryItem {
    webhook_id: String,
    url: String,
    secret: String,
    timeout: u64,
    attempts: u32,
    event_id: String,
    event: String,
    body: Vec<u8>,
    timestamp: String,
}

struct InFlightGuard {
    in_flight: Arc<AtomicUsize>,
    drained: Arc<Notify>,
}

impl Drop for InFlightGuard {
    fn drop(&mut self) {
        if self.in_flight.fetch_sub(1, Ordering::AcqRel) == 1 {
            self.drained.notify_waiters();
        }
    }
}

pub struct WebhookDispatcher {
    tx: Mutex<Option<mpsc::Sender<DeliveryItem>>>,
    in_flight: Arc<AtomicUsize>,
    drained: Arc<Notify>,
}

impl WebhookDispatcher {
    /// Start the delivery loop on `handle`.
    ///
    /// The caller must pass a real runtime handle. Spawning the loop only when
    /// one happened to be in scope on the calling thread dropped the receiver
    /// for events published from OS threads (`session.stopped` finalization)
    /// and left a permanently dead dispatcher cached for the whole process
    /// (RC-09).
    pub fn spawn(
        on_result: WebhookResultCallback,
        handle: &tokio::runtime::Handle,
        openbox_port: Option<u16>,
    ) -> Self {
        Self::spawn_with_port_fn(on_result, handle, Arc::new(move || openbox_port))
    }

    /// Spawn a dispatcher that reads the current bound port dynamically on every
    /// delivery so early startup events cannot freeze `openbox_port` to `0` (RC-25).
    pub fn spawn_with_port_fn(
        on_result: WebhookResultCallback,
        handle: &tokio::runtime::Handle,
        openbox_port_fn: Arc<dyn Fn() -> Option<u16> + Send + Sync>,
    ) -> Self {
        let (tx, mut rx) = mpsc::channel::<DeliveryItem>(DEFAULT_MAX_PENDING);
        let in_flight = Arc::new(AtomicUsize::new(0));
        let drained = Arc::new(Notify::new());
        let loop_flight = Arc::clone(&in_flight);
        let loop_drained = Arc::clone(&drained);
        handle.spawn(async move {
            while let Some(item) = rx.recv().await {
                let guard = InFlightGuard {
                    in_flight: Arc::clone(&loop_flight),
                    drained: Arc::clone(&loop_drained),
                };
                let cb = Arc::clone(&on_result);
                let port = openbox_port_fn();
                tokio::spawn(async move {
                    let _guard = guard;
                    deliver_item(item, cb, port).await;
                });
            }
        });
        Self {
            tx: Mutex::new(Some(tx)),
            in_flight,
            drained,
        }
    }

    pub async fn shutdown(&self, timeout: Duration) {
        {
            self.tx.lock().take();
        }
        let deadline = Instant::now() + timeout;
        loop {
            // Register the waiter *before* reading `in_flight`: a guard that
            // drops between the check and the wait calls `notify_waiters()`
            // with nothing registered, and the loop would sleep out the whole
            // timeout even though delivery already drained.
            let notified = self.drained.notified();
            tokio::pin!(notified);
            notified.as_mut().enable();
            if self.in_flight.load(Ordering::Acquire) == 0 {
                break;
            }
            let Some(remaining) = deadline.checked_duration_since(Instant::now()) else {
                break;
            };
            if remaining.is_zero() {
                break;
            }
            let _ = tokio::time::timeout(remaining, notified).await;
        }
    }

    pub fn enqueue(&self, configs: &[Value], envelope: &Value) -> bool {
        if std::env::var("OPENBOX_SAFE_MODE").is_ok_and(|v| !v.is_empty()) {
            return true;
        }
        let event = envelope
            .get("type")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let event_id = envelope
            .get("id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let timestamp = envelope
            .get("created_at")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let Ok(body) = serde_json::to_vec(envelope) else {
            return false;
        };
        let mut ok = true;
        for cfg in configs.iter().take(MAX_WEBHOOKS) {
            let Some(obj) = cfg.as_object() else {
                continue;
            };
            if !obj.get("enabled").and_then(Value::as_bool).unwrap_or(false) {
                continue;
            }
            if let Some(evs) = obj.get("events").and_then(Value::as_array)
                && !evs.iter().any(|v| v.as_str() == Some(event.as_str()))
            {
                continue;
            }
            let webhook_id = obj
                .get("id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let url = obj
                .get("url")
                .and_then(Value::as_str)
                .map(str::trim)
                .unwrap_or("")
                .to_owned();
            if webhook_id.is_empty() || url.is_empty() {
                continue;
            }
            let item = DeliveryItem {
                webhook_id,
                url,
                secret: obj
                    .get("secret")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned(),
                timeout: obj
                    .get("timeout")
                    .and_then(Value::as_u64)
                    .unwrap_or(DEFAULT_TIMEOUT)
                    .clamp(1, MAX_TIMEOUT),
                attempts: obj
                    .get("attempts")
                    .and_then(Value::as_u64)
                    .map(|n| n as u32)
                    .unwrap_or(DEFAULT_ATTEMPTS)
                    .clamp(1, MAX_ATTEMPTS),
                event_id: event_id.clone(),
                event: event.clone(),
                body: body.clone(),
                timestamp: timestamp.clone(),
            };
            let sent = {
                let tx_guard = self.tx.lock();
                if let Some(tx) = tx_guard.as_ref() {
                    self.in_flight.fetch_add(1, Ordering::AcqRel);
                    match tx.try_send(item) {
                        Ok(()) => true,
                        Err(_) => {
                            if self.in_flight.fetch_sub(1, Ordering::AcqRel) == 1 {
                                self.drained.notify_waiters();
                            }
                            false
                        }
                    }
                } else {
                    false
                }
            };
            if !sent {
                ok = false;
            }
        }
        ok
    }
}

fn build_webhook_client(
    allow_loopback: bool,
    timeout_secs: u64,
) -> Result<reqwest::Client, String> {
    let mut b = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .no_proxy()
        .timeout(Duration::from_secs(timeout_secs))
        .user_agent("OpenBox/1");
    if !allow_loopback {
        b = b.dns_resolver(Arc::new(PublicDnsResolver));
    }
    b.build().map_err(|e| e.to_string())
}

async fn deliver_item(
    item: DeliveryItem,
    on_result: WebhookResultCallback,
    openbox_port: Option<u16>,
) {
    let mut final_status = None;
    let mut final_error = String::new();
    let mut sent_at = String::new();

    for attempt in 0..item.attempts {
        // Re-validate per attempt through the async resolver: the sync
        // `getaddrinfo` call blocks the Tokio worker, and `openbox_port` must
        // still be refused here if the stored configuration predates it.
        if let Err(err) = validate_webhook_async(
            &json!({"url": item.url, "events": [item.event]}),
            openbox_port,
        )
        .await
        {
            final_error = err;
            break;
        }
        let allow_loopback = reqwest::Url::parse(&item.url)
            .ok()
            .and_then(|u| u.host_str().map(is_loopback_host))
            .unwrap_or(false);
        let Ok(client) = build_webhook_client(allow_loopback, item.timeout) else {
            final_error = "Could not build HTTP client.".to_owned();
            break;
        };
        let mut req = client
            .post(&item.url)
            .header("Content-Type", "application/json")
            .header("X-OpenBox-Event-Id", &item.event_id)
            .header("X-OpenBox-Event", &item.event)
            .header("X-OpenBox-Timestamp", &item.timestamp)
            .body(item.body.clone());
        if !item.secret.is_empty() {
            req = req.header(
                SIGNATURE_HEADER,
                format!(
                    "sha256={}",
                    sign_event(&item.secret, &item.timestamp, &item.body)
                ),
            );
        }
        match req.send().await {
            Ok(resp) => {
                sent_at = utc_now();
                let status = resp.status().as_u16();
                let retry_after = resp
                    .headers()
                    .get("Retry-After")
                    .and_then(|v| v.to_str().ok())
                    .and_then(|s| s.trim().parse::<f64>().ok())
                    .unwrap_or(0.0);
                if (300..400).contains(&status) {
                    final_status = Some(status);
                    final_error = "Webhook redirects are disabled.".to_owned();
                    break;
                }
                final_status = Some(status);
                if (200..300).contains(&status) {
                    final_error.clear();
                    break;
                }
                final_error = format!("HTTP {status}");
                let retryable = matches!(status, 408 | 425 | 429) || status >= 500;
                if !retryable || attempt + 1 >= item.attempts {
                    break;
                }
                let base_delay = ATTEMPT_DELAYS_SECS
                    .get(attempt as usize)
                    .copied()
                    .unwrap_or(8.0);
                let delay = base_delay.max(retry_after.min(MAX_RETRY_AFTER_SECS));
                tokio::time::sleep(Duration::from_secs_f64(delay)).await;
            }
            Err(err) => {
                final_error = err.to_string();
                if attempt + 1 >= item.attempts {
                    break;
                }
                let delay = ATTEMPT_DELAYS_SECS
                    .get(attempt as usize)
                    .copied()
                    .unwrap_or(8.0);
                tokio::time::sleep(Duration::from_secs_f64(delay)).await;
            }
        }
    }
    on_result(
        item.webhook_id,
        item.event_id,
        final_status,
        final_error,
        sent_at,
        true,
    );
}

pub async fn test_ping(config: &Value, openbox_port: Option<u16>) -> Value {
    if let Err(err) = validate_webhook_async(config, openbox_port).await {
        return json!({"ok": false, "status": null, "error": err});
    }
    let url = config
        .get("url")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("");
    let secret = config.get("secret").and_then(Value::as_str).unwrap_or("");
    let timeout = config
        .get("timeout")
        .and_then(Value::as_u64)
        .unwrap_or(DEFAULT_TIMEOUT)
        .clamp(1, MAX_TIMEOUT);
    let envelope = json!({
        "id": new_event_id(),
        "type": "test.ping",
        "version": ENVELOPE_VERSION,
        "created_at": utc_now(),
        "source": SOURCE_NAME,
        "data": {"ok": true},
    });
    let body = serde_json::to_vec(&envelope).unwrap_or_default();
    let allow_loopback = reqwest::Url::parse(url)
        .ok()
        .and_then(|u| u.host_str().map(is_loopback_host))
        .unwrap_or(false);
    let Ok(client) = build_webhook_client(allow_loopback, timeout) else {
        return json!({"ok": false, "status": null, "error": "Could not build HTTP client."});
    };
    let mut req = client
        .post(url)
        .header("Content-Type", "application/json")
        .header("X-OpenBox-Event-Id", envelope["id"].as_str().unwrap_or(""))
        .header("X-OpenBox-Event", "test.ping")
        .header(
            "X-OpenBox-Timestamp",
            envelope["created_at"].as_str().unwrap_or(""),
        )
        .body(body.clone());
    if !secret.is_empty() {
        req = req.header(
            SIGNATURE_HEADER,
            format!(
                "sha256={}",
                sign_event(secret, envelope["created_at"].as_str().unwrap_or(""), &body)
            ),
        );
    }
    match req.send().await {
        Ok(resp) => {
            let status = resp.status().as_u16();
            if (300..400).contains(&status) {
                return json!({"ok": false, "status": status, "error": "Webhook redirects are disabled."});
            }
            json!({
                "ok": status < 300,
                "status": status,
                "error": if status < 300 { String::new() } else { format!("HTTP {status}") },
            })
        }
        Err(err) => json!({"ok": false, "status": null, "error": err.to_string()}),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // RC-25.3: `validate_webhook_static` accepted `localhost.`, but delivery and
    // test-ping passed the raw `host_str()`, so the dotted name was treated as a
    // public host and the loopback guards were skipped.
    #[test]
    fn a_trailing_dot_loopback_host_is_still_loopback() {
        assert!(is_loopback_host("localhost."));
        assert!(is_loopback_host("LOCALHOST."));
        assert!(is_loopback_host("127.0.0.1"));
        assert!(is_loopback_host("[::1]"));
        assert!(is_loopback_host("::1"));
        assert!(!is_loopback_host("example.com."));
    }

    fn failing_hook() -> Value {
        json!({
            "id": "w1",
            "enabled": true,
            "events": ["session.started"],
            // Refused immediately: the delivery guard drops without any wait.
            "url": "https://127.0.0.1:9/hook",
            "attempts": 1,
            "timeout": 1,
        })
    }

    fn envelope() -> Value {
        json!({
            "id": "evt-1",
            "type": "session.started",
            "version": ENVELOPE_VERSION,
            "created_at": "2026-01-01T00:00:00Z",
            "source": SOURCE_NAME,
            "data": {},
        })
    }

    fn dispatcher() -> WebhookDispatcher {
        WebhookDispatcher::spawn(
            Arc::new(|_webhook_id, _event_id, _status, _error, _sent_at, _terminal| {}),
            &tokio::runtime::Handle::current(),
            None,
        )
    }

    // RC-25.4: `shutdown` read `in_flight` before registering its waiter, so a
    // guard dropping in between lost the wake-up and shutdown slept out the
    // whole timeout.
    #[tokio::test]
    async fn shutdown_returns_as_soon_as_delivery_drains() {
        let dispatcher = dispatcher();
        let started = Instant::now();
        dispatcher.shutdown(Duration::from_secs(5)).await;
        assert!(
            started.elapsed() < Duration::from_secs(1),
            "an idle dispatcher must not sleep out the shutdown timeout"
        );
    }

    #[tokio::test]
    async fn shutdown_waits_for_an_in_flight_delivery_to_drain() {
        let dispatcher = dispatcher();
        assert!(dispatcher.enqueue(&[failing_hook()], &envelope()));
        let started = Instant::now();
        dispatcher.shutdown(Duration::from_secs(5)).await;
        assert_eq!(
            dispatcher.in_flight.load(Ordering::Acquire),
            0,
            "shutdown must return only once the delivery guards are gone"
        );
        assert!(
            started.elapsed() < Duration::from_secs(4),
            "shutdown should wake as soon as the last guard drops, took {:?}",
            started.elapsed()
        );
    }

    // RC-25.1/RC-25.2: the `http://` opt-in comes from the allowlisted `.env`
    // helper, and an `https://` hook on OpenBox's own loopback port is refused.
    #[tokio::test]
    async fn a_webhook_may_not_target_the_openbox_port() {
        let config = json!({
            "url": "https://127.0.0.1:8737/hook",
            "events": ["session.started"],
        });
        let err = validate_webhook_async(&config, Some(8737))
            .await
            .expect_err("the server's own port must be refused");
        assert!(err.contains("OpenBox server"), "unexpected error: {err}");
        validate_webhook_async(&config, Some(9999))
            .await
            .expect("another loopback port is allowed");
    }
}
