"""Persistent notification feed helpers for OpenBox."""
from __future__ import annotations

from datetime import datetime, timezone
import uuid

CAP = 200
_DEDUPE_SECONDS = 600
MAX_PARAMS = 10
MAX_PARAM_TEXT = 200

# Every translated server notice: key -> required placeholder names. The
# English title/body stays on the item as a fallback for old clients and
# webhook consumers.
SERVER_NOTICE_KEYS = {
    "notify.server.cloud_sync_ok_title": (),
    "notify.server.cloud_sync_ok_body": ("count",),
    "notify.server.cloud_sync_ok_body_one": ("count",),
    "notify.server.cloud_sync_failed_title": (),
    "notify.server.cloud_sync_failed_body": ("detail",),
    "notify.server.launch_audit_title": ("blocked", "warning"),
    "notify.server.launch_audit_body": ("blocked", "warning", "before_blocked", "before_warning"),
    "notify.server.defs_rejected_title": (),
    "notify.server.defs_rejected_body": ("detail",),
    "notify.server.webhook_failed_title": (),
    "notify.server.webhook_failed_body": ("event_id", "detail"),
    "notify.server.capsule_unlocked_title": (),
    "notify.server.capsule_unlocked_body": ("title",),
    "notify.server.deal_drop_title": (),
    "notify.server.deal_drop_body": ("name", "price", "discount"),
}


def _clean_params(params):
    if not isinstance(params, dict):
        return {}
    clean = {}
    for key, value in list(params.items())[:MAX_PARAMS]:
        if not isinstance(key, str) or not key:
            continue
        if isinstance(value, bool) or isinstance(value, (int, float)):
            clean[key] = value
        elif isinstance(value, str):
            clean[key] = value[:MAX_PARAM_TEXT]
        else:
            clean[key] = str(value)[:MAX_PARAM_TEXT]
    return clean


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse(value: str) -> float:
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return 0.0


def dedupe_window_key(prefix, *, seconds=_DEDUPE_SECONDS, now=None):
    """Return ``prefix`` plus a time bucket, so a static event stops deduping.

    ``add_notification`` suppresses an item whose ``dedupe_key`` matches any
    entry still in the capped feed, which is forever for a constant key. A
    repeating event (a plugin hook that notifies on every session start, say)
    would then only ever reach the feed once. Bucketing by the dedupe window
    keeps repeats inside the window collapsed while a later occurrence still
    gets through.
    """
    span = seconds if isinstance(seconds, (int, float)) and seconds > 0 else _DEDUPE_SECONDS
    return f"{prefix}:{int(_parse(now or _now()) // span)}"


def _items(state):
    """The notification list, tolerating absent and non-list values."""
    items = state.get("notifications")
    return items if isinstance(items, list) else []


def _mutable_items(state):
    """The notification list, resetting an absent or non-list value."""
    items = state.get("notifications")
    if not isinstance(items, list):
        items = []
        state["notifications"] = items
    return items


def add_notification(
    state, *, kind, level, title, body, source="", correlation_id="", dedupe_key="",
    title_key="", body_key="", params=None, now=None,
):
    items = _mutable_items(state)
    created_at = now or _now()
    for item in items:
        if not isinstance(item, dict):
            continue
        same_key = dedupe_key and item.get("dedupe_key") == dedupe_key
        same_recent = (item.get("kind"), item.get("title")) == (kind, title) and _parse(created_at) - _parse(item.get("created_at")) < _DEDUPE_SECONDS
        if same_key or same_recent:
            return item
    item = {
        "id": f"nt-{uuid.uuid4().hex[:12]}", "kind": str(kind),
        "level": str(level), "title": str(title)[:200],
        "body": str(body)[:2000], "created_at": created_at, "read": False,
    }
    for key, value in (("source", source), ("correlation_id", correlation_id), ("dedupe_key", dedupe_key)):
        if value:
            item[key] = str(value)[:200]
    if title_key:
        item["title_key"] = str(title_key)[:120]
    if body_key:
        item["body_key"] = str(body_key)[:120]
    clean_params = _clean_params(params)
    if clean_params:
        item["params"] = clean_params
    state["notifications"] = [item, *items][:CAP]
    return item


def unread_count(state):
    return sum(1 for item in _items(state) if isinstance(item, dict) and not item.get("read"))


def mark_read(state, ids=None):
    wanted = set(ids or [])
    for item in _mutable_items(state):
        if isinstance(item, dict) and (not wanted or item.get("id") in wanted):
            item["read"] = True


def clear(state, ids=None):
    wanted = set(ids or [])
    if not wanted:
        state["notifications"] = []
    else:
        state["notifications"] = [
            item for item in _items(state)
            if isinstance(item, dict) and item.get("id") not in wanted
        ]


CLOUD_SYNC_KIND = "cloud_sync"


def record_cloud_sync_outcome(state, *, success, body, now=None, params=None):
    """Keep only the latest cloud-sync success or failure notification."""
    items = state.setdefault("notifications", [])
    if not isinstance(items, list):
        items = []
        state["notifications"] = items
    state["notifications"] = [
        item for item in items
        if not (isinstance(item, dict) and item.get("kind") == CLOUD_SYNC_KIND)
    ]
    effective = dict(params or {})
    effective.setdefault("detail", body)
    count = effective.get("count")
    if isinstance(count, bool) or not isinstance(count, (int, float)):
        count = None
    elif isinstance(count, float):
        count = int(count)
    # Both ``cloud_sync_ok_body`` keys declare ``count`` as required, so a caller
    # that passes no params used to render a literal ``{count}`` placeholder.
    if success and "count" not in effective:
        effective["count"] = count if count is not None else 1
    # A single synced game selects the singular sentence instead of the plural
    # (including the ``count: 1`` fallback filled in above).
    final_count = effective.get("count")
    if isinstance(final_count, float) and not isinstance(final_count, bool):
        final_count = int(final_count)
    singular = bool(success and final_count == 1)
    if not success:
        body_key = "notify.server.cloud_sync_failed_body"
    elif singular:
        body_key = "notify.server.cloud_sync_ok_body_one"
    else:
        body_key = "notify.server.cloud_sync_ok_body"
    return add_notification(
        state,
        kind=CLOUD_SYNC_KIND,
        level="info" if success else "error",
        title="Cloud sync succeeded" if success else "Cloud sync failed",
        body=body,
        source="cloud_sync",
        dedupe_key="cloud_sync:last",
        title_key=(
            "notify.server.cloud_sync_ok_title" if success
            else "notify.server.cloud_sync_failed_title"
        ),
        body_key=body_key,
        params=effective,
        now=now,
    )
