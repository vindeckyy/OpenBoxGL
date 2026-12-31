//! Core runtime services: `AppState`, coordinated caches, SSE hub, job manager,
//! process registry, webhooks, notifications, play queue, commands, and media probing.

pub mod app_state;
pub mod cache;
pub mod commands;
pub mod job_manager;
pub mod media_probe;
pub mod notifications;
pub mod play_queue;
pub mod registry;
pub mod sse;
pub mod webhooks;

pub use app_state::{
    AppState, CacheInvalidateHook, CaptureBeforeHook, PostCommitHook, PostSessionEvent,
    PostSessionHook, SessionExitKind, SessionExitOutcome, save_paths_fingerprint,
};
pub use cache::{CacheCoordinator, CachedPayload, FACET_DEGRADED, FacetCache, GZIP_THRESHOLD};
pub use commands::{clean_commands, run_configured_commands};
pub use job_manager::{
    JobContext, JobManager, MAX_JOB_RESULT_BYTES, bounded_result, operation_title_for_name,
    operation_type_for_name,
};
pub use media_probe::{
    FIELDS, MEDIA_PATH_FIELDS, MEDIA_ROOTS_ENV, MEDIA_TYPES_ALL, MUSIC_MEDIA_TYPES,
    MediaProbeService, VIDEO_MEDIA_TYPES,
};
pub use notifications::{
    NotificationSpec, SERVER_NOTICE_KEYS, add_notification, clear as clear_notifications,
    mark_read as mark_notifications_read, record_cloud_sync_outcome, unread_count,
};
pub use play_queue::{
    advance, enqueue, normalize_queue, remove as remove_from_queue, reorder, resolve_queue,
};
pub use registry::{
    ProcessRegistry, SaveOperationConflict, SaveOperationReservation, SaveReservationGuard,
    SessionInfo,
};
pub use sse::{
    SSE_BUSY_RETRY_AFTER, SSE_MAX_EVENT_BYTES, SSE_MAX_SUBSCRIBERS, SSE_QUEUE_SIZE,
    SessionEventParams, SseHub, SseMessage, SseSubscription,
};
pub use webhooks::{
    EVENT_TYPES, SIGNATURE_HEADER, WebhookDispatcher, build_event, public_webhook_configs,
    sign_event, test_ping, validate_webhook,
};

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{Value, json};
    use std::sync::Arc;

    #[test]
    fn play_queue_skip_persistence_matches_python() {
        let dir = tempfile::tempdir().unwrap();
        let existing = dir.path().join("game.rom");
        std::fs::write(&existing, b"rom").unwrap();
        let mut state = json!({
            "games": [
                {"game_id": "g1", "path": ""},
                {"game_id": "g2", "path": existing.to_string_lossy()},
            ],
            "queue": [
                {"game_id": "g1", "skip": false},
                {"game_id": "g2", "skip": false},
            ]
        });
        let next = play_queue::advance(&mut state, None).unwrap();
        assert_eq!(next["game_id"], json!("g2"));
        assert_eq!(state["queue"][0]["skip"], json!(true));
        assert!(play_queue::advance(&mut state, Some("g2")).is_none());
    }

    #[test]
    fn notifications_dedupe_and_cap() {
        let mut state = json!({"notifications": []});
        let first = add_notification(
            &mut state,
            NotificationSpec {
                kind: "system",
                level: "info",
                title: "Hello",
                body: "World",
                dedupe_key: "k1",
                ..Default::default()
            },
        );
        let second = add_notification(
            &mut state,
            NotificationSpec {
                kind: "system",
                level: "info",
                title: "Hello 2",
                body: "Dup",
                dedupe_key: "k1",
                ..Default::default()
            },
        );
        assert_eq!(first["id"], second["id"]);
        assert_eq!(unread_count(&state), 1);
        mark_notifications_read(&mut state, None);
        assert_eq!(unread_count(&state), 0);
    }

    // RC-44: both `cloud_sync_ok_body` keys declare `count` as required, so a
    // success recorded without params rendered a literal `{count}` placeholder
    // and never selected the singular sentence.
    #[test]
    fn cloud_sync_outcome_supplies_count_and_selects_the_singular_body() {
        let mut state = json!({"notifications": []});
        let bare = record_cloud_sync_outcome(&mut state, true, "Synced.", None, None);
        assert_eq!(
            bare["body_key"],
            json!("notify.server.cloud_sync_ok_body_one")
        );
        assert_eq!(bare["params"]["count"], json!(1));

        let mut state = json!({"notifications": []});
        let two = record_cloud_sync_outcome(
            &mut state,
            true,
            "Synced 2 game(s).",
            None,
            Some(&serde_json::Map::from_iter([(
                "count".to_owned(),
                json!(2),
            )])),
        );
        assert_eq!(two["body_key"], json!("notify.server.cloud_sync_ok_body"));
        assert_eq!(two["params"]["count"], json!(2));

        let mut state = json!({"notifications": []});
        let failed = record_cloud_sync_outcome(&mut state, false, "Disk full", None, None);
        assert_eq!(
            failed["body_key"],
            json!("notify.server.cloud_sync_failed_body")
        );
        assert_eq!(failed["params"]["detail"], json!("Disk full"));

        // Every required param of the selected key must be present.
        for success in [true, false] {
            let mut state = json!({"notifications": []});
            let item = record_cloud_sync_outcome(&mut state, success, "Body", None, None);
            let key = item["body_key"].as_str().expect("body key");
            let required = notifications::SERVER_NOTICE_KEYS
                .iter()
                .find(|(name, _)| *name == key)
                .map(|(_, params)| *params)
                .unwrap_or(&[]);
            let params = item["params"].as_object().cloned().unwrap_or_default();
            for name in required {
                assert!(
                    params.contains_key(*name),
                    "{key} requires {name}, got {params:?}"
                );
            }
        }
    }

    #[test]
    fn sse_hub_enforces_subscriber_cap() {
        let hub = std::sync::Arc::new(SseHub::new());
        let mut subs = Vec::new();
        for _ in 0..SSE_MAX_SUBSCRIBERS {
            subs.push(hub.subscribe().expect("within cap"));
        }
        assert!(
            hub.subscribe().is_none(),
            "17th subscriber must be rejected"
        );
        subs.pop();
        assert!(hub.subscribe().is_some(), "dropping frees slot");
    }

    #[test]
    fn facet_cache_computes_and_caches() {
        let fc = FacetCache::default();
        let games = vec![
            json!({"game_id": "1", "genre": "RPG, Action", "platform": "SNES"}),
            json!({"game_id": "2", "genre": "RPG", "platform": "SNES"}),
            json!({"game_id": "3", "genre": "Action", "platform": "PC", "hidden": true}),
        ];
        let res = fc.compute_facets(&games, "genre", 10, Some(500.0));
        assert_eq!(res["code"], json!("OK"));
        assert_eq!(res["facets"][0]["value"], json!("RPG"));
        assert_eq!(res["facets"][0]["count"], json!(2));
        assert_eq!(res["facets"][1]["value"], json!("Action"));
        assert_eq!(res["facets"][1]["count"], json!(1));
    }

    #[test]
    fn webhook_hmac_signature_and_allowlist() {
        let env = build_event(
            "session.started",
            &json!({"launch_id": "l1", "game_id": "g1", "secret_leak": "nope"}),
            Some("evt-1"),
            Some("2026-01-01T00:00:00Z"),
        )
        .unwrap();
        assert!(env["data"].get("secret_leak").is_none());
        let sig = sign_event("mysecret", "2026-01-01T00:00:00Z", b"{\"ok\":true}");
        assert_eq!(sig.len(), 64);
    }

    #[tokio::test]
    async fn app_state_job_submit_and_transact() {
        let dir = tempfile::tempdir().unwrap();
        let rom = dir.path().join("quake.rom");
        std::fs::write(&rom, b"rom").unwrap();
        let app = AppState::new(
            Some(dir.path().to_path_buf()),
            dir.path().to_path_buf(),
            Some("tok123".to_owned()),
        );
        app.transact_state(|st| {
            st["games"].as_array_mut().unwrap().push(json!({
                "name": "Quake",
                "platform": "PC",
                "path": rom.to_string_lossy()
            }));
            Ok(())
        })
        .unwrap();
        let job = app
            .jobs
            .submit("library-backup", false, None, None, |_ctx| {
                Ok(json!({"added": 1}))
            })
            .unwrap();
        let jid = job["job_id"].as_str().unwrap().to_owned();
        // The worker is spawn_blocking'd after the operation is marked running.
        // A fixed sleep races that thread on a busy runner: macos-15-intel CI
        // observed state "running" at 80ms and failed the assertion. Wait until
        // the operation leaves the active states, and fail if it never does.
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        let op = loop {
            let op = app.operations.get(&jid).expect("operation was created");
            let state = op["state"].as_str().unwrap_or("");
            if state != "queued" && state != "running" && state != "cancelling" {
                break op;
            }
            assert!(
                std::time::Instant::now() < deadline,
                "job {jid} still {state} after 10s"
            );
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        };
        assert_eq!(op["state"], json!("done"));
    }

    #[tokio::test]
    async fn transact_state_normalizes_game_ids_before_sync_hook() {
        let dir = tempfile::tempdir().unwrap();
        let app = AppState::new(
            Some(dir.path().to_path_buf()),
            dir.path().to_path_buf(),
            Some("tok".to_owned()),
        );
        let saw_id = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let flag = Arc::clone(&saw_id);
        app.set_sync_hooks(
            Arc::new(|state: &Value| Some(state.clone())),
            Arc::new(move |_before: &Value, after: &mut Value| {
                let has_id = after
                    .get("games")
                    .and_then(Value::as_array)
                    .and_then(|games| games.last())
                    .and_then(|game| game.get("game_id"))
                    .and_then(Value::as_str)
                    .is_some_and(|id| !id.is_empty());
                flag.store(has_id, std::sync::atomic::Ordering::SeqCst);
            }),
        );
        app.transact_state(|state| {
            state["games"]
                .as_array_mut()
                .expect("games array")
                .push(json!({"name": "Brand New", "platform": "PC"}));
            Ok(())
        })
        .unwrap();
        assert!(
            saw_id.load(std::sync::atomic::Ordering::SeqCst),
            "post-commit hook must see a canonical game_id"
        );
    }

    #[tokio::test]
    async fn sse_hub_shutdown_closes_subscribers_and_webhooks_shutdown_cleanly() {
        let dir = tempfile::tempdir().unwrap();
        let app = AppState::new(
            Some(dir.path().to_path_buf()),
            dir.path().to_path_buf(),
            Some("tok".to_owned()),
        );
        let mut sub = app.sse.subscribe().unwrap();
        assert_eq!(app.sse.subscriber_count(), 1);
        app.request_shutdown();
        // Dropping senders inside request_shutdown/sse.shutdown immediately closes the stream
        assert!(sub.rx.recv().await.is_none());
        app.shutdown_webhooks(std::time::Duration::from_millis(50))
            .await;
    }

    #[tokio::test]
    async fn webhooks_deliver_when_published_from_an_os_thread() {
        let dir = tempfile::tempdir().unwrap();
        let app = AppState::new(
            Some(dir.path().to_path_buf()),
            dir.path().to_path_buf(),
            Some("tok".to_owned()),
        );
        let mut state = openbox_core::default_state();
        state["settings"]["webhooks"] = json!([{
            "id": "w1",
            "url": "http://127.0.0.1:1/hook",
            "enabled": true,
            "events": ["session.stopped"],
        }]);
        app.store.save(&state).unwrap();

        let publisher = std::sync::Arc::clone(&app);
        let event_id = std::thread::spawn(move || {
            // No Tokio runtime context on this thread, exactly like session
            // finalization does it.
            publisher.publish_webhook_event("session.stopped", &json!({"game_id": "g1"}))
        })
        .join()
        .unwrap();
        assert!(!event_id.is_empty());

        // The delivery loop has to actually run: a dispatcher cached without a
        // receiver never reports a result (RC-09).
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        loop {
            let recorded = app
                .load_state_view()
                .ok()
                .and_then(|st| {
                    st.get("settings")?
                        .get("webhooks")?
                        .as_array()?
                        .first()?
                        .get("last_error")
                        .and_then(Value::as_str)
                        .map(str::to_owned)
                })
                .unwrap_or_default();
            if !recorded.is_empty() {
                break;
            }
            assert!(
                std::time::Instant::now() < deadline,
                "no webhook delivery result was recorded from an OS thread"
            );
            tokio::time::sleep(std::time::Duration::from_millis(50)).await;
        }
        app.shutdown_webhooks(std::time::Duration::from_secs(5))
            .await;
    }

    #[tokio::test]
    async fn job_manager_replace_does_not_leak_and_auto_import_does_not_starve() {
        let dir = tempfile::tempdir().unwrap();
        let ops = std::sync::Arc::new(openbox_store::OperationService::new(dir.path()));
        let jm = JobManager::new(ops);
        // Continuous daemon job holds no semaphore permit
        jm.submit("auto-import", false, None, None, |ctx| {
            while !ctx.is_cancelled() {
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
            Ok(json!({}))
        })
        .unwrap();
        // Replace 150 times (> DEFAULT_MAX_JOBS = 128) must never hit queue-full leak
        for i in 0..150 {
            jm.submit("rapid-replace", true, None, None, move |_| {
                Ok(json!({"iter": i}))
            })
            .expect("replace must not leak inflight slots");
        }
        jm.shutdown();
    }

    #[test]
    fn sse_hub_keeps_full_subscriber_and_sanitizes_ra_path() {
        let dir = tempfile::tempdir().unwrap();
        let hub = std::sync::Arc::new(SseHub::new());
        let sub = hub.subscribe().unwrap();
        for i in 0..(SSE_QUEUE_SIZE + 10) {
            hub.broadcast_event("test\nkind", &json!({"n": i, "line": "a\nb"}));
        }
        assert_eq!(
            hub.subscriber_count(),
            1,
            "slow subscriber with full queue must remain connected"
        );
        drop(sub);
        assert_eq!(hub.subscriber_count(), 0);
        // Traversal game_id must be rejected cleanly
        assert_eq!(sse::ra_cache_snapshot(dir.path(), "../escape"), json!({}));
    }
}
