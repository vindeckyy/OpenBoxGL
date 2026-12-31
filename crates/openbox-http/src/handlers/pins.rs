//! Continue shelf pins persistence & HTTP handler (`POST /api/v2/library/pins`, schema 7 `ui_state.continue_shelf`).

use std::collections::{HashMap, HashSet};

use axum::http::StatusCode;
use axum::response::Response;
use openbox_core::ApiError;
use serde_json::{Map, Value, json};

use crate::handlers::shared::RequestCtx;
use crate::middleware::{api_error_response, json_response, state_error_response};

pub const MAX_CONTINUE_PINS: usize = 3;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PinAction {
    Pin,
    Unpin,
}

#[derive(Debug, Clone)]
struct PinRequest {
    action: PinAction,
    game_id: String,
    expected_revision: u64,
    moment_id: Option<String>,
    replace_game_id: Option<String>,
}

enum PinEval {
    NoOp(Value),
    Mutate {
        next_revision: u64,
        next_pins: Vec<Value>,
        public_shelf: Value,
    },
}

fn game_has_moment(game: &Value, moment_id: &str) -> bool {
    game.get("moments")
        .and_then(Value::as_array)
        .is_some_and(|moments| {
            moments
                .iter()
                .any(|m| m.get("moment_id").and_then(Value::as_str) == Some(moment_id))
        })
}

fn current_shelf_revision(state: &Value) -> u64 {
    state
        .get("ui_state")
        .and_then(Value::as_object)
        .and_then(|u| u.get("continue_shelf"))
        .and_then(Value::as_object)
        .and_then(|cs| cs.get("revision"))
        .and_then(Value::as_u64)
        .unwrap_or(0)
}

/// Sanitize `ui_state.continue_shelf` for read responses without mutating state
/// or probing the filesystem.
///
/// Missing `ui_state.continue_shelf` maps to `{revision: 0, pins: []}`.
/// Stale game references are omitted; stale Moment references degrade to
/// `{game_id, moment_missing: true}` so the UI keeps the game pinned while
/// indicating the bookmark is unavailable.
pub fn sanitize_continue_shelf(state: &Value) -> Value {
    let revision = current_shelf_revision(state);
    let raw_pins = state
        .get("ui_state")
        .and_then(Value::as_object)
        .and_then(|u| u.get("continue_shelf"))
        .and_then(Value::as_object)
        .and_then(|cs| cs.get("pins"))
        .and_then(Value::as_array);

    let Some(raw_pins) = raw_pins else {
        return json!({
            "revision": revision,
            "pins": [],
        });
    };

    let games_by_id: HashMap<&str, &Value> = state
        .get("games")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(|g| {
                    let gid = g.get("game_id").and_then(Value::as_str)?.trim();
                    if gid.is_empty() { None } else { Some((gid, g)) }
                })
                .collect()
        })
        .unwrap_or_default();

    let mut seen: HashSet<&str> = HashSet::with_capacity(MAX_CONTINUE_PINS);
    let mut pins: Vec<Value> = Vec::with_capacity(MAX_CONTINUE_PINS);

    for raw in raw_pins {
        if pins.len() >= MAX_CONTINUE_PINS {
            break;
        }
        let Some(obj) = raw.as_object() else {
            continue;
        };
        let Some(gid) = obj
            .get("game_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        else {
            continue;
        };
        if !seen.insert(gid) {
            continue;
        }
        let Some(game) = games_by_id.get(gid) else {
            continue;
        };
        if game.get("hidden").and_then(Value::as_bool).unwrap_or(false) {
            continue;
        }
        let moment_opt = obj
            .get("moment_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let mut entry = Map::new();
        entry.insert("game_id".into(), Value::String(gid.to_owned()));
        if let Some(mid) = moment_opt {
            if game_has_moment(game, mid) {
                entry.insert("moment_id".into(), Value::String(mid.to_owned()));
            } else {
                entry.insert("moment_missing".into(), Value::Bool(true));
            }
        }
        pins.push(Value::Object(entry));
    }

    json!({
        "revision": revision,
        "pins": pins,
    })
}

/// Return all currently pinned `moment_id`s for `game_id` so Moments eviction
/// protects pinned bookmarks from oldest-first pruning.
pub fn pinned_moment_ids_for_game(state: &Value, game_id: &str) -> HashSet<String> {
    let mut out = HashSet::new();
    let target = game_id.trim();
    if target.is_empty() {
        return out;
    }
    let Some(raw_pins) = state
        .get("ui_state")
        .and_then(Value::as_object)
        .and_then(|u| u.get("continue_shelf"))
        .and_then(Value::as_object)
        .and_then(|cs| cs.get("pins"))
        .and_then(Value::as_array)
    else {
        return out;
    };
    for raw in raw_pins {
        let Some(obj) = raw.as_object() else {
            continue;
        };
        if obj.get("game_id").and_then(Value::as_str).map(str::trim) != Some(target) {
            continue;
        }
        if let Some(mid) = obj
            .get("moment_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            out.insert(mid.to_owned());
        }
    }
    out
}

/// Downgrade any pin referencing `(game_id, moment_id)` to a game-only pin when
/// the Moment is explicitly deleted. Keeps the game pinned, increments
/// `continue_shelf.revision` by 1, and returns `true` if any pin was updated.
pub fn downgrade_pins_for_deleted_moment(
    state: &mut Value,
    game_id: &str,
    moment_id: &str,
) -> bool {
    let target_game = game_id.trim();
    let target_moment = moment_id.trim();
    if target_moment.is_empty() {
        return false;
    }
    let Some(cs) = state
        .get_mut("ui_state")
        .and_then(Value::as_object_mut)
        .and_then(|u| u.get_mut("continue_shelf"))
        .and_then(Value::as_object_mut)
    else {
        return false;
    };
    let mut changed = false;
    if let Some(pins) = cs.get_mut("pins").and_then(Value::as_array_mut) {
        for pin in pins.iter_mut() {
            let Some(pobj) = pin.as_object_mut() else {
                continue;
            };
            let gid_match = target_game.is_empty()
                || pobj.get("game_id").and_then(Value::as_str).map(str::trim) == Some(target_game);
            let mid_match =
                pobj.get("moment_id").and_then(Value::as_str).map(str::trim) == Some(target_moment);
            if gid_match && mid_match {
                pobj.remove("moment_id");
                changed = true;
            }
        }
    }
    if changed {
        let rev = cs.get("revision").and_then(Value::as_u64).unwrap_or(0);
        cs.insert("revision".into(), json!(rev.saturating_add(1)));
    }
    changed
}

/// Drop every pin that references a game that left the library.
///
/// Reads already degrade gracefully (unknown ids are filtered), but the stale pin
/// survived on disk until the next pin mutation and `continue_shelf.revision` never
/// moved, so clients could not tell the shelf had changed (RH-21).
pub fn drop_pins_for_deleted_game(state: &mut Value, game_id: &str) -> bool {
    let target = game_id.trim();
    if target.is_empty() {
        return false;
    }
    let Some(cs) = state
        .get_mut("ui_state")
        .and_then(Value::as_object_mut)
        .and_then(|u| u.get_mut("continue_shelf"))
        .and_then(Value::as_object_mut)
    else {
        return false;
    };
    let mut changed = false;
    if let Some(pins) = cs.get_mut("pins").and_then(Value::as_array_mut) {
        let before = pins.len();
        pins.retain(|pin| {
            pin.get("game_id").and_then(Value::as_str).map(str::trim) != Some(target)
        });
        changed = pins.len() != before;
    }
    if changed {
        let rev = cs.get("revision").and_then(Value::as_u64).unwrap_or(0);
        cs.insert("revision".into(), json!(rev.saturating_add(1)));
    }
    changed
}

fn parse_pin_request(payload: &Map<String, Value>) -> Result<PinRequest, ApiError> {
    let action_str = payload
        .get("action")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("");
    let action = match action_str {
        "pin" => PinAction::Pin,
        "unpin" => PinAction::Unpin,
        _ => {
            return Err(ApiError::new(
                400,
                "PIN_ACTION_INVALID",
                "action must be 'pin' or 'unpin'.",
            ));
        }
    };

    let game_id = match payload.get("game_id") {
        Some(Value::String(s)) if !s.trim().is_empty() => s.trim().to_owned(),
        _ => {
            return Err(ApiError::new(
                400,
                "GAME_ID_REQUIRED",
                "game_id must be a non-empty string.",
            ));
        }
    };

    let expected_revision = match payload.get("expected_revision") {
        Some(Value::Number(n)) => match n.as_u64() {
            Some(v) => v,
            None => {
                return Err(ApiError::new(
                    400,
                    "EXPECTED_REVISION_REQUIRED",
                    "expected_revision must be a non-negative integer.",
                ));
            }
        },
        _ => {
            return Err(ApiError::new(
                400,
                "EXPECTED_REVISION_REQUIRED",
                "expected_revision must be a non-negative integer.",
            ));
        }
    };

    let moment_id = match payload.get("moment_id") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => {
            let trimmed = s.trim();
            if trimmed.is_empty() {
                None
            } else {
                Some(trimmed.to_owned())
            }
        }
        Some(_) => {
            return Err(ApiError::new(
                400,
                "MOMENT_ID_INVALID",
                "moment_id must be a string or null.",
            ));
        }
    };

    let replace_game_id = match payload.get("replace_game_id") {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => {
            let trimmed = s.trim();
            if trimmed.is_empty() || trimmed == game_id {
                return Err(ApiError::new(
                    400,
                    "REPLACE_GAME_ID_INVALID",
                    "replace_game_id must name a different pinned game.",
                ));
            }
            Some(trimmed.to_owned())
        }
        Some(_) => {
            return Err(ApiError::new(
                400,
                "REPLACE_GAME_ID_INVALID",
                "replace_game_id must be a non-empty string.",
            ));
        }
    };

    if action == PinAction::Unpin && replace_game_id.is_some() {
        return Err(ApiError::new(
            400,
            "REPLACE_GAME_ID_INVALID",
            "replace_game_id is only valid for pin actions.",
        ));
    }

    Ok(PinRequest {
        action,
        game_id,
        expected_revision,
        moment_id,
        replace_game_id,
    })
}

fn evaluate_pin_mutation(state: &Value, req: &PinRequest) -> Result<PinEval, ApiError> {
    let current_rev = current_shelf_revision(state);
    let sanitized = sanitize_continue_shelf(state);

    if req.expected_revision != current_rev {
        return Err(ApiError::new(
            409,
            "PIN_REVISION_CONFLICT",
            "Continue shelf changed; refresh and retry.",
        )
        .with_detail(json!({ "continue_shelf": sanitized })));
    }

    let target_game = state
        .get("games")
        .and_then(Value::as_array)
        .and_then(|games| {
            games.iter().find(|g| {
                g.get("game_id").and_then(Value::as_str).map(str::trim) == Some(&req.game_id)
            })
        })
        .ok_or_else(|| ApiError::new(404, "GAME_NOT_FOUND", "Game not found."))?;

    let sanitized_pins = sanitized
        .get("pins")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();

    // Clean persisted representation of surviving pins (prunes dead game refs and
    // strips stale moment_missing refs on explicit mutation).
    let mut live_pins: Vec<Value> = sanitized_pins
        .iter()
        .filter_map(|p| {
            let obj = p.as_object()?;
            let gid = obj.get("game_id").and_then(Value::as_str)?;
            let mut clean = Map::new();
            clean.insert("game_id".into(), Value::String(gid.to_owned()));
            if let Some(mid) = obj.get("moment_id").and_then(Value::as_str)
                && !mid.is_empty()
            {
                clean.insert("moment_id".into(), Value::String(mid.to_owned()));
            }
            Some(Value::Object(clean))
        })
        .collect();

    match req.action {
        PinAction::Unpin => {
            let existing_pos = live_pins
                .iter()
                .position(|p| p.get("game_id").and_then(Value::as_str) == Some(&req.game_id));
            let Some(pos) = existing_pos else {
                return Ok(PinEval::NoOp(sanitized));
            };
            live_pins.remove(pos);
            let next_revision = current_rev.saturating_add(1);
            let public_shelf = json!({
                "revision": next_revision,
                "pins": live_pins,
            });
            Ok(PinEval::Mutate {
                next_revision,
                next_pins: live_pins,
                public_shelf,
            })
        }
        PinAction::Pin => {
            if target_game
                .get("hidden")
                .and_then(Value::as_bool)
                .unwrap_or(false)
            {
                return Err(ApiError::new(
                    400,
                    "GAME_HIDDEN",
                    "Hidden games cannot be pinned to Continue.",
                ));
            }
            if let Some(ref mid) = req.moment_id
                && !game_has_moment(target_game, mid)
            {
                return Err(ApiError::new(
                    404,
                    "MOMENT_NOT_FOUND",
                    "Moment not found for this game.",
                ));
            }

            let existing_sanitized = sanitized_pins
                .iter()
                .find(|p| p.get("game_id").and_then(Value::as_str) == Some(&req.game_id));
            if let Some(existing) = existing_sanitized {
                let existing_mid = existing.get("moment_id").and_then(Value::as_str);
                let existing_missing = existing
                    .get("moment_missing")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                if req.replace_game_id.is_none()
                    && !existing_missing
                    && existing_mid == req.moment_id.as_deref()
                {
                    return Ok(PinEval::NoOp(sanitized));
                }
            }

            let mut new_entry = Map::new();
            new_entry.insert("game_id".into(), Value::String(req.game_id.clone()));
            if let Some(ref mid) = req.moment_id {
                new_entry.insert("moment_id".into(), Value::String(mid.clone()));
            }
            let new_pin = Value::Object(new_entry);

            if let Some(pos) = live_pins
                .iter()
                .position(|p| p.get("game_id").and_then(Value::as_str) == Some(&req.game_id))
            {
                if let Some(ref rep) = req.replace_game_id {
                    let Some(rep_pos) = live_pins.iter().position(|p| {
                        p.get("game_id").and_then(Value::as_str) == Some(rep.as_str())
                    }) else {
                        return Err(ApiError::new(
                            409,
                            "PIN_REPLACE_NOT_FOUND",
                            "The pin chosen for replacement is no longer pinned.",
                        )
                        .with_detail(json!({ "continue_shelf": sanitized })));
                    };
                    live_pins[pos] = new_pin;
                    live_pins.remove(rep_pos);
                } else {
                    live_pins[pos] = new_pin;
                }
            } else if let Some(ref rep) = req.replace_game_id {
                let Some(rep_pos) = live_pins
                    .iter()
                    .position(|p| p.get("game_id").and_then(Value::as_str) == Some(rep.as_str()))
                else {
                    return Err(ApiError::new(
                        409,
                        "PIN_REPLACE_NOT_FOUND",
                        "The pin chosen for replacement is no longer pinned.",
                    )
                    .with_detail(json!({ "continue_shelf": sanitized })));
                };
                live_pins[rep_pos] = new_pin;
            } else if live_pins.len() >= MAX_CONTINUE_PINS {
                return Err(ApiError::new(
                    409,
                    "PINS_FULL",
                    "Continue already has 3 pinned games. Choose one to replace.",
                )
                .with_detail(json!({
                    "continue_shelf": sanitized,
                    "max_pins": MAX_CONTINUE_PINS,
                })));
            } else {
                live_pins.push(new_pin);
            }

            let next_revision = current_rev.saturating_add(1);
            let public_shelf = json!({
                "revision": next_revision,
                "pins": live_pins,
            });
            Ok(PinEval::Mutate {
                next_revision,
                next_pins: live_pins,
                public_shelf,
            })
        }
    }
}

pub fn handle_post(ctx: &RequestCtx<'_>, payload: &Map<String, Value>) -> Option<Response> {
    if ctx.path != "/api/v2/library/pins" {
        return None;
    }

    let req = match parse_pin_request(payload) {
        Ok(r) => r,
        Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
    };

    // Fast read-only precheck so identical no-ops and obvious conflicts/404s
    // never acquire a write lock, touch disk, invalidate caches, or emit SSE.
    let view = match ctx.app.load_state_view() {
        Ok(s) => s,
        Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
    };
    match evaluate_pin_mutation(&view, &req) {
        Ok(PinEval::NoOp(shelf)) => {
            return Some(json_response(
                StatusCode::OK,
                &json!({ "ok": true, "continue_shelf": shelf }),
                ctx.instance,
            ));
        }
        Err(err) => return Some(api_error_response(&err, ctx.request_id, ctx.instance)),
        Ok(PinEval::Mutate { .. }) => {}
    }

    let mut outcome: Option<Result<(Value, bool), ApiError>> = None;
    let tx = ctx.app.transact_local_state(|cur| {
        match evaluate_pin_mutation(cur, &req) {
            Ok(PinEval::NoOp(shelf)) => {
                outcome = Some(Ok((shelf, false)));
                // Abort commit so disk/cache stay untouched on a concurrent no-op.
                Err(openbox_store::StateError::Corrupt("pin-noop".into()))
            }
            Ok(PinEval::Mutate {
                next_revision,
                next_pins,
                public_shelf,
            }) => {
                if let Some(root) = cur.as_object_mut() {
                    let ui = root
                        .entry("ui_state".to_owned())
                        .or_insert_with(|| Value::Object(Map::new()));
                    if !ui.is_object() {
                        *ui = Value::Object(Map::new());
                    }
                    if let Some(um) = ui.as_object_mut() {
                        let cs = um
                            .entry("continue_shelf".to_owned())
                            .or_insert_with(|| Value::Object(Map::new()));
                        if !cs.is_object() {
                            *cs = Value::Object(Map::new());
                        }
                        if let Some(csm) = cs.as_object_mut() {
                            csm.insert("revision".into(), json!(next_revision));
                            csm.insert("pins".into(), Value::Array(next_pins));
                        }
                    }
                }
                outcome = Some(Ok((public_shelf, true)));
                Ok(())
            }
            Err(err) => {
                outcome = Some(Err(err));
                Err(openbox_store::StateError::Corrupt("pin-abort".into()))
            }
        }
    });

    match outcome {
        Some(Ok((shelf, mutated))) => {
            if mutated {
                if let Err(e) = tx {
                    return Some(state_error_response(&e, ctx.request_id, ctx.instance));
                }
                let rev = shelf.get("revision").and_then(Value::as_u64).unwrap_or(0);
                ctx.app.sse.broadcast_event(
                    "state.changed",
                    &json!({ "reason": "continue_shelf", "revision": rev }),
                );
            }
            Some(json_response(
                StatusCode::OK,
                &json!({ "ok": true, "continue_shelf": shelf }),
                ctx.instance,
            ))
        }
        Some(Err(err)) => Some(api_error_response(&err, ctx.request_id, ctx.instance)),
        None => match tx {
            Err(e) => Some(state_error_response(&e, ctx.request_id, ctx.instance)),
            Ok(_) => Some(api_error_response(
                &ApiError::new(500, "INTERNAL_ERROR", "Pin update failed."),
                ctx.request_id,
                ctx.instance,
            )),
        },
    }
}

#[cfg(test)]
mod tests {
    use axum::body::Body;
    use axum::http::{Method, Request, StatusCode};
    use http_body_util::BodyExt;
    use openbox_runtime::AppState;
    use serde_json::{Value, json};
    use tower::ServiceExt;

    use crate::{HttpState, build_router};

    fn setup_router(dir: &std::path::Path) -> (axum::Router, std::sync::Arc<AppState>) {
        let app = AppState::new(
            Some(dir.join("data")),
            dir.to_path_buf(),
            Some("pins-token".to_owned()),
        );
        let mut games = Vec::new();
        for i in 1..=4 {
            let rom = dir.join(format!("game{i}.sfc"));
            std::fs::write(&rom, b"rom").unwrap();
            games.push(json!({
                "game_id": format!("g-{i}"),
                "name": format!("Game {i}"),
                "platform": "SNES",
                "path": rom.to_string_lossy(),
                "screenshots": [],
            }));
        }
        let mut st = openbox_core::default_state();
        st["games"] = Value::Array(games);
        st["settings"]["quick_resume_enabled"] = json!(true);
        st["ui_state"] = json!({
            "milestones_seen": ["first_play"],
            "custom_31_key": {"keep": true}
        });
        app.store.save(&st).unwrap();
        let router = build_router(HttpState::new(std::sync::Arc::clone(&app), None));
        (router, app)
    }

    async fn call_json(
        router: &axum::Router,
        method: Method,
        uri: &str,
        body: Option<Value>,
    ) -> (StatusCode, Value) {
        let mut req = Request::builder()
            .method(method)
            .uri(uri)
            .header("Host", "127.0.0.1:8080")
            .header("X-OpenBox-Token", "pins-token");
        let body = if let Some(b) = body {
            req = req.header("Content-Type", "application/json");
            Body::from(serde_json::to_vec(&b).unwrap())
        } else {
            Body::empty()
        };
        let resp = router
            .clone()
            .oneshot(req.body(body).unwrap())
            .await
            .unwrap();
        let status = resp.status();
        let bytes = resp.into_body().collect().await.unwrap().to_bytes();
        let val = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
        (status, val)
    }

    #[tokio::test]
    async fn pins_crud_validation_conflicts_noop_sse_and_31_compat() {
        let dir = tempfile::tempdir().unwrap();
        let (router, app) = setup_router(dir.path());

        // Full and paginated library responses both return default continue_shelf {revision: 0, pins: []}.
        let (s, full) = call_json(&router, Method::GET, "/api/v2/library", None).await;
        assert_eq!(s, StatusCode::OK);
        assert_eq!(full["continue_shelf"], json!({"revision": 0, "pins": []}));
        let (s, paged) = call_json(
            &router,
            Method::GET,
            "/api/v2/library?offset=0&limit=2",
            None,
        )
        .await;
        assert_eq!(s, StatusCode::OK);
        assert_eq!(paged["continue_shelf"], json!({"revision": 0, "pins": []}));

        // 400 malformed inputs
        for bad in [
            json!({"action": "bad", "game_id": "g-1", "expected_revision": 0}),
            json!({"action": "pin", "game_id": "", "expected_revision": 0}),
            json!({"action": "pin", "game_id": 0, "expected_revision": 0}),
            json!({"action": "pin", "game_id": "g-1"}),
            json!({"action": "pin", "game_id": "g-1", "expected_revision": -1}),
            json!({"action": "pin", "game_id": "g-1", "expected_revision": 0, "replace_game_id": "g-1"}),
            json!({"action": "unpin", "game_id": "g-1", "expected_revision": 0, "replace_game_id": "g-2"}),
        ] {
            let (st, _) = call_json(&router, Method::POST, "/api/v2/library/pins", Some(bad)).await;
            assert_eq!(st, StatusCode::BAD_REQUEST);
        }

        // 404 missing game
        let (st, err) = call_json(
            &router,
            Method::POST,
            "/api/v2/library/pins",
            Some(json!({"action": "pin", "game_id": "g-missing", "expected_revision": 0})),
        )
        .await;
        assert_eq!(st, StatusCode::NOT_FOUND);
        assert_eq!(err["code"], json!("GAME_NOT_FOUND"));

        // Create a note-only moment on g-2 (capture: false, resume_state: false)
        let (st, m2_resp) = call_json(
            &router,
            Method::POST,
            "/api/v2/moments",
            Some(json!({"game_id": "g-2", "trigger": "recap", "note": "Door key", "capture": false, "resume_state": false})),
        )
        .await;
        assert_eq!(st, StatusCode::CREATED);
        assert!(m2_resp["item"]["resume_state"].is_null());
        let m2_id = m2_resp["item"]["moment_id"].as_str().unwrap().to_owned();

        // 404 mismatched moment ownership (g-2's moment pinned to g-1)
        let (st, err) = call_json(
            &router,
            Method::POST,
            "/api/v2/library/pins",
            Some(json!({"action": "pin", "game_id": "g-1", "moment_id": m2_id, "expected_revision": 0})),
        )
        .await;
        assert_eq!(st, StatusCode::NOT_FOUND);
        assert_eq!(err["code"], json!("MOMENT_NOT_FOUND"));

        // Subscribe SSE and pin g-1 -> 200, rev 1, SSE emitted
        let mut sub = app.sse.subscribe().unwrap();
        let (st, r1) = call_json(
            &router,
            Method::POST,
            "/api/v2/library/pins",
            Some(json!({"action": "pin", "game_id": "g-1", "expected_revision": 0})),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(
            r1["continue_shelf"],
            json!({"revision": 1, "pins": [{"game_id": "g-1"}]})
        );
        let ev = sub
            .rx
            .try_recv()
            .expect("SSE state.changed should fire on pin");
        assert_eq!(ev.kind, "state.changed");

        // Prime full library cache, then send identical no-op -> 200, rev stays 1, NO SSE, cache still warm
        let _ = call_json(&router, Method::GET, "/api/v2/library", None).await;
        let sig_before = app.store.signature();
        let (st, noop) = call_json(
            &router,
            Method::POST,
            "/api/v2/library/pins",
            Some(json!({"action": "pin", "game_id": "g-1", "expected_revision": 1})),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(noop["continue_shelf"]["revision"], json!(1));
        assert!(sub.rx.try_recv().is_err(), "no-op must not emit SSE");
        assert!(
            app.cache.get_cached_state(sig_before).is_some(),
            "no-op must not invalidate cache"
        );

        // Stale revision -> 409 PIN_REVISION_CONFLICT
        let (st, conflict) = call_json(
            &router,
            Method::POST,
            "/api/v2/library/pins",
            Some(json!({"action": "pin", "game_id": "g-2", "expected_revision": 0})),
        )
        .await;
        assert_eq!(st, StatusCode::CONFLICT);
        assert_eq!(conflict["code"], json!("PIN_REVISION_CONFLICT"));

        // Pin g-2 (with moment) & g-3 -> full (3 pins)
        let (st, _) = call_json(
            &router,
            Method::POST,
            "/api/v2/library/pins",
            Some(json!({"action": "pin", "game_id": "g-2", "moment_id": m2_id, "expected_revision": 1})),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        let (st, _) = call_json(
            &router,
            Method::POST,
            "/api/v2/library/pins",
            Some(json!({"action": "pin", "game_id": "g-3", "expected_revision": 2})),
        )
        .await;
        assert_eq!(st, StatusCode::OK);

        // 4th pin without replace_game_id -> 409 PINS_FULL
        let (st, full_err) = call_json(
            &router,
            Method::POST,
            "/api/v2/library/pins",
            Some(json!({"action": "pin", "game_id": "g-4", "expected_revision": 3})),
        )
        .await;
        assert_eq!(st, StatusCode::CONFLICT);
        assert_eq!(full_err["code"], json!("PINS_FULL"));

        // 4th pin with replace_game_id -> 200 replaces g-1
        let (st, rep) = call_json(
            &router,
            Method::POST,
            "/api/v2/library/pins",
            Some(json!({"action": "pin", "game_id": "g-4", "replace_game_id": "g-1", "expected_revision": 3})),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(rep["continue_shelf"]["revision"], json!(4));
        assert_eq!(rep["continue_shelf"]["pins"][0]["game_id"], json!("g-4"));

        // Verify unrelated ui_state preserved & no paths/notes/indexes persisted
        let on_disk = app.load_state().unwrap();
        assert_eq!(
            on_disk["ui_state"]["milestones_seen"],
            json!(["first_play"])
        );
        assert_eq!(on_disk["ui_state"]["custom_31_key"], json!({"keep": true}));
        for pin in on_disk["ui_state"]["continue_shelf"]["pins"]
            .as_array()
            .unwrap()
        {
            for k in pin.as_object().unwrap().keys() {
                assert!(
                    k == "game_id" || k == "moment_id",
                    "unexpected key persisted in pin: {k}"
                );
            }
        }
    }

    #[tokio::test]
    async fn pinned_moment_spared_from_eviction_and_delete_downgrades_pin() {
        let dir = tempfile::tempdir().unwrap();
        let (router, app) = setup_router(dir.path());

        let (st, m_resp) = call_json(
            &router,
            Method::POST,
            "/api/v2/moments",
            Some(json!({"game_id": "g-1", "note": "Keep me pinned", "capture": false, "resume_state": false})),
        )
        .await;
        assert_eq!(st, StatusCode::CREATED);
        let pinned_mid = m_resp["item"]["moment_id"].as_str().unwrap().to_owned();

        let (st, _) = call_json(
            &router,
            Method::POST,
            "/api/v2/library/pins",
            Some(json!({"action": "pin", "game_id": "g-1", "moment_id": pinned_mid, "expected_revision": 0})),
        )
        .await;
        assert_eq!(st, StatusCode::OK);

        // Seed 499 extra moments directly, then create 1 more via API -> cap stays 500, pinned survives
        let mut st_val = app.load_state().unwrap();
        let marr = st_val["games"][0]["moments"].as_array_mut().unwrap();
        for i in 0..499 {
            marr.push(json!({
                "moment_id": format!("moment-bulk-{i:04}"),
                "game_id": "g-1",
                "created_at": "2026-10-01T00:00:00+00:00",
                "updated_at": "2026-10-01T00:00:00+00:00",
                "launch_id": "",
                "title": "Moment",
                "note": format!("n{i}"),
                "trigger": "manual",
                "screenshot": "",
                "resume_state": null
            }));
        }
        app.store.save(&st_val).unwrap();
        app.invalidate_caches();

        let (st, _) = call_json(
            &router,
            Method::POST,
            "/api/v2/moments",
            Some(
                json!({"game_id": "g-1", "note": "501st", "capture": false, "resume_state": false}),
            ),
        )
        .await;
        assert_eq!(st, StatusCode::CREATED);

        let after = app.load_state().unwrap();
        let after_moments = after["games"][0]["moments"].as_array().unwrap();
        assert_eq!(after_moments.len(), 500);
        assert!(
            after_moments
                .iter()
                .any(|m| m["moment_id"].as_str() == Some(pinned_mid.as_str())),
            "pinned moment must be spared from oldest-first eviction"
        );
        assert!(
            !after_moments
                .iter()
                .any(|m| m["moment_id"].as_str() == Some("moment-bulk-0000")),
            "oldest unpinned moment should be evicted"
        );

        // Explicit delete downgrades pin to game-only
        let (st, del_resp) = call_json(
            &router,
            Method::POST,
            "/api/v2/moments/delete",
            Some(json!({"game_id": "g-1", "moment_id": pinned_mid})),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(del_resp["downgraded_pin"], json!(true));
        let (st, full) = call_json(&router, Method::GET, "/api/v2/library", None).await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(
            full["continue_shelf"],
            json!({"revision": 2, "pins": [{"game_id": "g-1"}]})
        );
    }

    #[tokio::test]
    async fn stale_refs_sanitized_on_read_and_pruned_on_mutation() {
        let dir = tempfile::tempdir().unwrap();
        let (router, app) = setup_router(dir.path());

        let mut st_val = app.load_state().unwrap();
        st_val["ui_state"]["continue_shelf"] = json!({
            "revision": 5,
            "unknown_key": "preserve",
            "pins": [
                {"game_id": "g-deleted"},
                {"game_id": "g-1", "moment_id": "moment-missing"},
                {"game_id": "g-2"}
            ]
        });
        app.store.save(&st_val).unwrap();
        app.invalidate_caches();

        // Read omits dead game and flags missing moment without rewriting disk
        let sig_before = app.store.signature();
        let (st, full) = call_json(&router, Method::GET, "/api/v2/library", None).await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(
            full["continue_shelf"],
            json!({
                "revision": 5,
                "pins": [
                    {"game_id": "g-1", "moment_missing": true},
                    {"game_id": "g-2"}
                ]
            })
        );
        assert_eq!(app.store.signature(), sig_before);

        // Next explicit pin mutation prunes dead refs and preserves unknown_key
        let (st, res) = call_json(
            &router,
            Method::POST,
            "/api/v2/library/pins",
            Some(json!({"action": "pin", "game_id": "g-3", "expected_revision": 5})),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(res["continue_shelf"]["revision"], json!(6));
        let on_disk = app.load_state().unwrap();
        assert_eq!(
            on_disk["ui_state"]["continue_shelf"]["unknown_key"],
            json!("preserve")
        );
        assert_eq!(
            on_disk["ui_state"]["continue_shelf"]["pins"],
            json!([{"game_id": "g-1"}, {"game_id": "g-2"}, {"game_id": "g-3"}])
        );
    }

    #[tokio::test]
    async fn second_machine_restore_degrades_gracefully_and_strict_checkpoint_refuses_mismatch() {
        let dir = tempfile::tempdir().unwrap();
        let (router, app) = setup_router(dir.path());

        let mut st_val = app.load_state().unwrap();
        st_val["games"][0]["moments"] = json!([{
            "moment_id": "moment-second-host",
            "game_id": "g-1",
            "created_at": "2026-10-01T12:00:00+00:00",
            "updated_at": "2026-10-01T12:00:00+00:00",
            "launch_id": "launch-old",
            "title": "Session recap",
            "note": "Use the brass key in the flooded station.",
            "trigger": "recap",
            "screenshot": "",
            "resume_state": {
                "file": "moments/moment-second-host.state",
                "capture_id": "cap-old",
                "immutable": true,
                "sha256": "deadbeef",
                "adapter_id": "retroarch-snes",
                "emulator_version": "ra-other-machine"
            }
        }]);
        app.store.save(&st_val).unwrap();
        app.invalidate_caches();

        let (st, get_m) = call_json(
            &router,
            Method::GET,
            "/api/v2/moments?moment_id=moment-second-host",
            None,
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(
            get_m["item"]["note"],
            json!("Use the brass key in the flooded station.")
        );
        assert_eq!(get_m["resume_state_available"], json!(false));

        // Strict Keep this checkpoint with unavailable capture -> 409 CHECKPOINT_UNAVAILABLE
        let (st, err) = call_json(
            &router,
            Method::POST,
            "/api/v2/moments",
            Some(json!({
                "game_id": "g-1",
                "trigger": "recap",
                "launch_id": "launch-99",
                "note": "Keep me",
                "capture": false,
                "resume_state": {"capture_id": "cap-99", "launch_id": "launch-99", "strict": true}
            })),
        )
        .await;
        assert_eq!(st, StatusCode::CONFLICT);
        assert_eq!(err["code"], json!("CHECKPOINT_UNAVAILABLE"));
    }

    #[tokio::test]
    async fn hidden_games_cannot_be_pinned_and_are_omitted_from_continue_shelf() {
        let dir = tempfile::tempdir().unwrap();
        let (router, app) = setup_router(dir.path());

        // Pin g-1 while visible, then mark g-1 and g-2 hidden on disk
        let (st, _) = call_json(
            &router,
            Method::POST,
            "/api/v2/library/pins",
            Some(json!({"action": "pin", "game_id": "g-1", "expected_revision": 0})),
        )
        .await;
        assert_eq!(st, StatusCode::OK);

        let mut st_val = app.load_state().unwrap();
        st_val["games"][0]["hidden"] = json!(true);
        st_val["games"][1]["hidden"] = json!(true);
        app.store.save(&st_val).unwrap();
        app.invalidate_caches();

        // Read omits hidden pinned game without rewriting disk
        let sig_before = app.store.signature();
        let (st, full) = call_json(&router, Method::GET, "/api/v2/library", None).await;
        assert_eq!(st, StatusCode::OK);
        assert_eq!(full["continue_shelf"], json!({"revision": 1, "pins": []}));
        assert_eq!(app.store.signature(), sig_before);

        // Pinning a hidden game returns 400 GAME_HIDDEN
        let (st, err) = call_json(
            &router,
            Method::POST,
            "/api/v2/library/pins",
            Some(json!({"action": "pin", "game_id": "g-2", "expected_revision": 1})),
        )
        .await;
        assert_eq!(st, StatusCode::BAD_REQUEST);
        assert_eq!(err["code"], json!("GAME_HIDDEN"));
    }
}
