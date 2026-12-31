//! Shared query parsing, JSON body helpers, and request context for HTTP handlers.
//! Mirrors `handlers/_shared.py`.

use std::collections::HashMap;
use std::sync::Arc;

use axum::http::HeaderMap;
use openbox_core::ApiError;
use openbox_runtime::AppState;
use serde_json::{Map, Value};

pub struct OwnedRequestCtx {
    pub app: Arc<AppState>,
    pub path: String,
    pub query: String,
    pub instance: String,
    pub request_id: String,
    pub headers: HeaderMap,
}

impl OwnedRequestCtx {
    pub fn as_ctx(&self) -> RequestCtx<'_> {
        RequestCtx {
            app: Arc::clone(&self.app),
            path: &self.path,
            query: &self.query,
            instance: &self.instance,
            request_id: &self.request_id,
            headers: &self.headers,
        }
    }
}

pub struct RequestCtx<'a> {
    pub app: Arc<AppState>,
    pub path: &'a str,
    pub query: &'a str,
    pub instance: &'a str,
    pub request_id: &'a str,
    pub headers: &'a HeaderMap,
}

impl<'a> RequestCtx<'a> {
    pub fn query_params(&self) -> HashMap<String, Vec<String>> {
        let mut map: HashMap<String, Vec<String>> = HashMap::new();
        if self.query.is_empty() {
            return map;
        }
        for (k, v) in url::form_urlencoded::parse(self.query.as_bytes()) {
            map.entry(k.into_owned()).or_default().push(v.into_owned());
        }
        map
    }

    pub fn query_first(&self, key: &str) -> Option<String> {
        self.query_params()
            .get(key)
            .and_then(|v| v.first())
            .cloned()
    }
}

pub fn parse_json_object(body: &[u8]) -> Result<Map<String, Value>, ApiError> {
    if body.is_empty() {
        return Ok(Map::new());
    }
    let val: Value = serde_json::from_slice(body)
        .map_err(|_| ApiError::bad_request("Request body must be valid JSON."))?;
    match val {
        Value::Object(obj) => Ok(obj),
        _ => Err(ApiError::bad_request("Request body must be a JSON object.")),
    }
}

pub fn parse_limit(raw: Option<&str>, default: usize, maximum: usize) -> Result<usize, ApiError> {
    let Some(s) = raw.filter(|s| !s.is_empty()) else {
        return Ok(default);
    };
    let n: isize = s
        .parse()
        .map_err(|_| ApiError::bad_request("limit must be an integer."))?;
    Ok(n.clamp(1, maximum as isize) as usize)
}

/// Apply `f` to the game with `game_id` inside a state transaction.
///
/// Returns `false` when that game is no longer in `games`. Handlers used to swallow
/// that case and answer `200 OK` for a write that never happened, because the game
/// was deleted between the request's read and its commit (RH-118).
pub fn with_game_mut(
    state: &mut Value,
    game_id: &str,
    f: impl FnOnce(&mut Map<String, Value>),
) -> bool {
    if game_id.is_empty() {
        return false;
    }
    let Some(game) = state
        .get_mut("games")
        .and_then(Value::as_array_mut)
        .and_then(|games| {
            games
                .iter_mut()
                .find(|x| x.get("game_id").and_then(Value::as_str) == Some(game_id))
        })
    else {
        return false;
    };
    let Some(obj) = game.as_object_mut() else {
        return false;
    };
    f(obj);
    true
}

pub fn str_field<'a>(obj: &'a Map<String, Value>, key: &str) -> &'a str {
    obj.get(key)
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("")
}

pub fn bool_field(obj: &Map<String, Value>, key: &str) -> bool {
    obj.get(key).and_then(Value::as_bool).unwrap_or(false)
}

/// Stringify one JSON value the way Python's `str()` does for game ids.
fn coerce_id(value: &Value) -> String {
    match value {
        Value::String(s) => s.clone(),
        Value::Number(n) => n.to_string(),
        Value::Bool(true) => "True".to_owned(),
        Value::Bool(false) => "False".to_owned(),
        Value::Null => "None".to_owned(),
        other => other.to_string(),
    }
}

/// Read a request's `ids` list, keeping "omitted" distinct from "supplied".
///
/// Python handlers coerce each entry with `str(item)` before deciding whether to
/// target explicit ids or fall back to the whole library. Dropping non-string
/// entries instead (`filter_map(Value::as_str)`) silently turns
/// `{"ids": [123]}` into "no ids", which spends the provider's quota on a bulk
/// scan the caller never asked for (RH-123).
pub fn id_list(obj: &Map<String, Value>, key: &str, limit: usize) -> Option<Vec<String>> {
    match obj.get(key) {
        Some(Value::Array(items)) => Some(
            items
                .iter()
                .map(coerce_id)
                .take(limit)
                .collect::<Vec<String>>(),
        ),
        _ => None,
    }
}

/// Why a [`transact_rejectable`] call did not commit.
#[derive(Debug)]
pub enum TxRejection {
    /// The domain operation rejected the request; nothing was written.
    Domain(ApiError),
    /// The store itself failed.
    State(openbox_store::StateError),
}

impl TxRejection {
    pub fn response(self, ctx: &RequestCtx<'_>) -> axum::response::Response {
        match self {
            Self::Domain(err) => {
                crate::middleware::api_error_response(&err, ctx.request_id, ctx.instance)
            }
            Self::State(err) => {
                crate::middleware::state_error_response(&err, ctx.request_id, ctx.instance)
            }
        }
    }
}

/// Run a fallible domain operation inside `transact_state`, rolling back on rejection.
///
/// Returning `Ok(Err(..))`/`Ok(None)` from a `transact_state` closure still *commits* the
/// transaction, so `AppState` invalidated every cache and scheduled a read-model rebuild
/// for a request that was rejected — or, for `save_collection`/`save_deck`, committed a
/// partially mutated state. Aborting the transaction instead leaves caches, the read
/// model, and the on-disk state untouched (RH-175).
///
/// The domain error is carried out through a side channel so callers keep their typed
/// `ApiError` (status code and error code) instead of a generic store failure.
pub fn transact_rejectable<T, F>(app: &AppState, mutator: F) -> Result<(Arc<Value>, T), TxRejection>
where
    F: FnOnce(&mut Value) -> Result<T, ApiError>,
{
    // Sentinel text for the aborted transaction; never surfaced to clients because the
    // real `ApiError` travels in `rejection`.
    const ABORTED: &str = "transaction rejected by handler";
    let mut rejection: Option<ApiError> = None;
    let outcome = app.transact_state(|current| match mutator(current) {
        Ok(value) => Ok(value),
        Err(err) => {
            rejection = Some(err);
            Err(openbox_store::StateError::Corrupt(ABORTED.to_owned()))
        }
    });
    match outcome {
        Ok(pair) => Ok(pair),
        Err(store_err) => Err(match rejection {
            Some(err) => TxRejection::Domain(err),
            None => TxRejection::State(store_err),
        }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn temp_app() -> (tempfile::TempDir, Arc<AppState>) {
        let dir = tempfile::tempdir().unwrap();
        let app = AppState::new(
            Some(dir.path().to_path_buf()),
            dir.path().to_path_buf(),
            Some("tok".to_owned()),
        );
        (dir, app)
    }

    /// RH-175: a rejected domain operation must abort the transaction instead of
    /// committing it, so cache invalidation (and the read-model rebuild that follows it)
    /// never runs for a request that changed nothing.
    #[test]
    fn transact_rejectable_aborts_without_invalidating_caches() {
        let (_dir, app) = temp_app();
        let invalidations = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let counter = Arc::clone(&invalidations);
        app.register_cache_invalidate_hook(
            "test-rh175",
            Arc::new(move || {
                counter.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            }),
        );

        let rejected = transact_rejectable(&app, |state| {
            state["rh175_probe"] = json!({"plan": []});
            Err::<(), _>(ApiError::bad_request("no plan").with_code("ITINERARY_EMPTY"))
        });
        let Err(TxRejection::Domain(err)) = rejected else {
            panic!("expected a domain rejection");
        };
        assert_eq!(err.status, 400);
        assert_eq!(err.code, "ITINERARY_EMPTY");
        assert_eq!(
            invalidations.load(std::sync::atomic::Ordering::SeqCst),
            0,
            "an aborted transaction must not invalidate caches"
        );
        assert!(
            app.load_state_view().unwrap().get("rh175_probe").is_none(),
            "an aborted transaction must not persist its mutations"
        );

        // A committed transaction still invalidates caches as before.
        let committed = transact_rejectable(&app, |state| {
            state["rh175_probe"] = json!({"plan": ["g1"]});
            Ok(())
        });
        assert!(committed.is_ok());
        assert_eq!(invalidations.load(std::sync::atomic::Ordering::SeqCst), 1);
        assert_eq!(
            app.load_state_view().unwrap()["rh175_probe"],
            json!({"plan": ["g1"]})
        );
    }

    /// A rejection after a successful commit keeps the committed state: the aborted
    /// transaction discards its own mutations, not the stored ones.
    #[test]
    fn transact_rejectable_keeps_the_previous_commit() {
        let (_dir, app) = temp_app();
        transact_rejectable(&app, |state| {
            state["rh175_probe"] = json!(2);
            Ok(())
        })
        .expect("first commit");

        let rejected = transact_rejectable(&app, |state| {
            state["rh175_probe"] = json!(9);
            state["rh175_probe_extra"] = json!(["g1"]);
            Err::<(), _>(ApiError::bad_request("deck cap reached"))
        });
        assert!(matches!(rejected, Err(TxRejection::Domain(_))));
        let view = app.load_state_view().unwrap();
        assert_eq!(view["rh175_probe"], json!(2));
        assert!(view.get("rh175_probe_extra").is_none());
    }

    #[test]
    fn id_list_stringifies_numbers_and_keeps_omitted_distinct() {
        // RH-123: `{"ids": [123]}` must still mean "these ids"; dropping the entry
        // turned it into "no ids", which fell back to a whole-library scan.
        let payload = json!({"ids": [123, "g-2", true, null]});
        assert_eq!(
            id_list(payload.as_object().unwrap(), "ids", 10),
            Some(vec![
                "123".to_owned(),
                "g-2".to_owned(),
                "True".to_owned(),
                "None".to_owned()
            ])
        );
        // Omitted or non-list stays `None`, matching Python's `isinstance(..., list)`.
        let empty = Map::new();
        assert_eq!(id_list(&empty, "ids", 10), None);
        let wrong_type = json!({"ids": "123"});
        assert_eq!(id_list(wrong_type.as_object().unwrap(), "ids", 10), None);
        // The cap applies to the coerced list.
        let many = json!({"ids": [1, 2, 3]});
        assert_eq!(
            id_list(many.as_object().unwrap(), "ids", 2),
            Some(vec!["1".to_owned(), "2".to_owned()])
        );
    }

    #[test]
    fn with_game_mut_reports_a_game_that_is_gone() {
        // RH-118: a write for a game that vanished between the read and the commit
        // must report the miss instead of pretending it succeeded.
        let mut state = json!({
            "games": [
                {"game_id": "g1", "name": "One"},
                {"game_id": "g2", "name": "Two"},
            ],
        });
        let hit = with_game_mut(&mut state, "g2", |game| {
            game.insert("name".into(), json!("Renamed"));
        });
        assert!(hit);
        assert_eq!(state["games"][1]["name"], json!("Renamed"));

        let miss = with_game_mut(&mut state, "gone", |_| panic!("must not run"));
        assert!(!miss);
        assert!(!with_game_mut(&mut state, "", |_| panic!("must not run")));

        // A non-object state never panics.
        let mut broken = json!({"games": [1, 2]});
        assert!(!with_game_mut(&mut broken, "g1", |_| {}));
        let mut no_games = json!({});
        assert!(!with_game_mut(&mut no_games, "g1", |_| {}));
    }
}
