//! Smart collections handlers (`handlers/collections.py`).

use axum::http::StatusCode;
use axum::response::Response;
use openbox_core::ApiError;
use openbox_discovery::collections::{collections_with_counts, delete_collection, save_collection};
use serde_json::{Map, Value, json};

use crate::handlers::shared::{RequestCtx, str_field, transact_rejectable};
use crate::middleware::{json_response, state_error_response};

pub fn handle_get(ctx: &RequestCtx<'_>) -> Option<Response> {
    if ctx.path != "/api/v2/collections" {
        return None;
    }
    let state = match ctx.app.load_state_view() {
        Ok(s) => s,
        Err(e) => return Some(state_error_response(&e, ctx.request_id, ctx.instance)),
    };
    Some(json_response(
        StatusCode::OK,
        &json!({"items": collections_with_counts(&state, None)}),
        ctx.instance,
    ))
}

pub fn handle_post(ctx: &RequestCtx<'_>, payload: &Map<String, Value>) -> Option<Response> {
    match ctx.path {
        "/api/v2/collections" => {
            let name = str_field(payload, "name").to_owned();
            let query = str_field(payload, "query").to_owned();
            // `save_collection` may mutate `smart_collections` before rejecting, so the
            // rejection must abort the transaction instead of committing it (RH-175).
            match transact_rejectable(&ctx.app, |cur| {
                save_collection(cur, &name, &query)
                    .map_err(|msg| ApiError::bad_request(msg).with_code("COLLECTION_INVALID"))
            }) {
                Ok((_, saved)) => Some(json_response(
                    StatusCode::OK,
                    &json!({"ok": true, "saved": saved}),
                    ctx.instance,
                )),
                Err(rejection) => Some(rejection.response(ctx)),
            }
        }
        "/api/v2/collections/delete" => {
            let name = str_field(payload, "name").trim().to_owned();
            let name_mut = name.clone();
            match transact_rejectable(&ctx.app, |cur| {
                if delete_collection(cur, &name_mut) {
                    Ok(())
                } else {
                    Err(ApiError::not_found("Collection not found.")
                        .with_code("COLLECTION_NOT_FOUND"))
                }
            }) {
                Ok((_, ())) => Some(json_response(
                    StatusCode::OK,
                    &json!({"ok": true, "deleted": name}),
                    ctx.instance,
                )),
                Err(rejection) => Some(rejection.response(ctx)),
            }
        }
        _ => None,
    }
}
