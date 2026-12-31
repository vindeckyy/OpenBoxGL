//! Local library Time Machine engine (`pkg/parity/parity_time_machine.py`).

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use jiff::Timestamp;
use serde_json::{Map, Value, json};

use crate::library_sync::{
    CATALOG_FIELDS, SYNC_METADATA_KEY, SyncError, ancestors, append_event, catalog_for_sync_key,
    common_base_many, ensure_device_id, journal_enabled, make_event, metadata_mut, next_sequence,
    replace_catalog, stable_sync_key, state_event_map, state_token, sync_enabled, validate_event,
};

pub const JOURNAL_HORIZON_KEY: &str = "journal_horizon";
pub const JOURNAL_REVERTS_KEY: &str = "journal_reverts";
pub const JOURNAL_COMPACT_CHECK_KEY: &str = "journal_compact_checked_at";
pub const JOURNAL_COMPACT_TOTAL_KEY: &str = "journal_compacted_total";
pub const JOURNAL_COMPACT_ERROR_KEY: &str = "journal_compact_error";
pub const JOURNAL_OVERFLOW_KEY: &str = "journal_overflow";

pub const JOURNAL_RETENTION_DAYS: i64 = 400;
pub const JOURNAL_MAX_EVENTS: usize = 25_000;
pub const JOURNAL_COMPACT_CHECK_HOURS: i64 = 24;
pub const EVENT_PAGE_DEFAULT: usize = 200;
pub const EVENT_PAGE_MAX: usize = 1000;
pub const COMPARE_PAGE_DEFAULT: usize = 200;
pub const COMPARE_PAGE_MAX: usize = 1000;
pub const REVERT_FORMAT: &str = "time-machine-revert-v1";
pub const COMPARE_FORMAT: &str = "time-machine-compare-v1";
const AMBIGUOUS_BASE_MARKER: &str = "__sync_ambiguous_bases__";

fn format_iso(ts: Timestamp) -> String {
    let dt = jiff::tz::TimeZone::UTC.to_datetime(ts);
    let micros = ts.subsec_nanosecond() / 1000;
    if micros > 0 {
        format!(
            "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}.{:06}+00:00",
            dt.year(),
            dt.month(),
            dt.day(),
            dt.hour(),
            dt.minute(),
            dt.second(),
            micros
        )
    } else {
        format!(
            "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}+00:00",
            dt.year(),
            dt.month(),
            dt.day(),
            dt.hour(),
            dt.minute(),
            dt.second()
        )
    }
}

fn parse_dt(raw: &str) -> Option<Timestamp> {
    let text = raw.trim();
    if text.is_empty() {
        return None;
    }
    if let Ok(ts) = text.parse::<Timestamp>() {
        return Some(ts);
    }
    if let Ok(dt) = text.parse::<jiff::civil::DateTime>() {
        return jiff::tz::TimeZone::UTC.to_timestamp(dt).ok();
    }
    None
}

pub fn parse_as_of_date(value: &str) -> Result<Timestamp, SyncError> {
    let mut text = value.trim().to_owned();
    if text.is_empty() {
        return Err(SyncError::Validation(
            "date parameter is required".to_owned(),
        ));
    }
    if text.len() == 10 && text.as_bytes()[4] == b'-' && text.as_bytes()[7] == b'-' {
        text = format!("{text}T23:59:59.999999");
    }
    parse_dt(&text)
        .ok_or_else(|| SyncError::Validation(format!("date must be ISO-8601, got: {value:?}")))
}

fn validated_events(state: &Value) -> (HashMap<String, Value>, Vec<Value>, Map<String, Value>) {
    let metadata = state
        .get(SYNC_METADATA_KEY)
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    let mut events = HashMap::new();
    let mut corrupt = Vec::new();
    let pairs: Vec<(String, Value)> = match metadata.get("events") {
        Some(Value::Object(m)) => m.iter().map(|(k, v)| (k.clone(), v.clone())).collect(),
        Some(Value::Array(arr)) => arr
            .iter()
            .filter_map(|v| {
                let id = v.get("event_id").and_then(Value::as_str)?.to_owned();
                Some((id, v.clone()))
            })
            .collect(),
        _ => Vec::new(),
    };
    for (ident, item) in pairs {
        match validate_event(&item) {
            Ok(checked) if checked["event_id"].as_str() == Some(ident.as_str()) => {
                events.insert(ident, checked);
            }
            _ => {
                let sk = item.get("sync_key").cloned().unwrap_or(Value::Null);
                corrupt.push(json!({
                    "event_id": ident.chars().take(64).collect::<String>(),
                    "sync_key": sk,
                }));
            }
        }
    }
    (events, corrupt, metadata)
}

fn order_key(ev: &Value) -> (i64, i32, i64, String) {
    let ts = ev
        .get("created_at")
        .and_then(Value::as_str)
        .and_then(parse_dt)
        .unwrap_or(Timestamp::MIN);
    (
        ts.as_second(),
        ts.subsec_nanosecond(),
        ev.get("sequence").and_then(Value::as_i64).unwrap_or(0),
        ev.get("event_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned(),
    )
}

fn event_kind(ev: &Value, events: &HashMap<String, Value>) -> &'static str {
    if ev.get("tombstone") == Some(&Value::Bool(true)) {
        return "delete";
    }
    let parents = ev
        .get("parents")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    if parents.is_empty() {
        return "add";
    }
    let known: Vec<&Value> = parents
        .iter()
        .filter_map(Value::as_str)
        .filter_map(|pid| events.get(pid))
        .collect();
    if !known.is_empty()
        && known
            .iter()
            .all(|item| item.get("tombstone") == Some(&Value::Bool(true)))
    {
        return "restore";
    }
    "edit"
}

fn base_catalog(ev: &Value, events: &HashMap<String, Value>) -> (Map<String, Value>, bool) {
    let parents: Vec<String> = ev
        .get("parents")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(Value::as_str)
                .map(str::to_owned)
                .collect()
        })
        .unwrap_or_default();
    if parents.is_empty() {
        return (Map::new(), false);
    }
    let missing = parents.iter().any(|pid| !events.contains_key(pid));
    if parents.len() == 1 {
        let base = events
            .get(&parents[0])
            .filter(|p| p.get("tombstone") != Some(&Value::Bool(true)))
            .and_then(|p| p.get("catalog"))
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        return (base, missing);
    }
    let mut base = common_base_many(&parents, events);
    let ambiguous = base.get(AMBIGUOUS_BASE_MARKER).is_some();
    if ambiguous {
        base = base
            .get(AMBIGUOUS_BASE_MARKER)
            .and_then(Value::as_array)
            .and_then(|a| a.first())
            .cloned()
            .unwrap_or_else(|| json!({}));
    }
    (
        base.as_object().cloned().unwrap_or_default(),
        missing || ambiguous,
    )
}

fn diff_maps(
    before: Option<&Map<String, Value>>,
    after: Option<&Map<String, Value>>,
) -> Map<String, Value> {
    let empty = Map::new();
    let bm = before.unwrap_or(&empty);
    let am = after.unwrap_or(&empty);
    let mut keys: BTreeSet<&String> = bm.keys().collect();
    keys.extend(am.keys());
    let mut out = Map::new();
    for k in keys {
        let bv = bm.get(k).cloned().unwrap_or(Value::Null);
        let av = am.get(k).cloned().unwrap_or(Value::Null);
        if bv != av {
            out.insert(k.clone(), json!({"from": bv, "to": av}));
        }
    }
    out
}

/// Ids of events that are an ancestor of another eligible event for the same key.
///
/// A causal tip always wins over its ancestors whatever the timestamps say;
/// `materialize_as_of` used to compare `created_at` first, so a child written by
/// a peer whose clock stepped backwards lost to its own parent (PP-238).
fn superseded_event_ids(eligible: &[&Value]) -> HashSet<String> {
    let by_id: HashMap<&str, &Value> = eligible
        .iter()
        .filter_map(|ev| {
            ev.get("event_id")
                .and_then(Value::as_str)
                .map(|id| (id, *ev))
        })
        .collect();
    let mut superseded: HashSet<String> = HashSet::new();
    for ev in eligible {
        let key = ev.get("sync_key").and_then(Value::as_str).unwrap_or("");
        let mut stack: Vec<String> = ev
            .get("parents")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter_map(Value::as_str)
                    .map(str::to_owned)
                    .collect()
            })
            .unwrap_or_default();
        let mut visited: HashSet<String> = HashSet::new();
        while let Some(parent_id) = stack.pop() {
            if !visited.insert(parent_id.clone()) {
                continue;
            }
            let Some(parent) = by_id.get(parent_id.as_str()) else {
                continue;
            };
            if parent.get("sync_key").and_then(Value::as_str).unwrap_or("") == key {
                superseded.insert(parent_id.clone());
            }
            if let Some(grand) = parent.get("parents").and_then(Value::as_array) {
                stack.extend(grand.iter().filter_map(Value::as_str).map(str::to_owned));
            }
        }
    }
    superseded
}

fn event_game_id(ev: &Value, events: &HashMap<String, Value>) -> Option<String> {
    if let Some(gid) = ev
        .get("catalog")
        .and_then(|c| c.get("game_id"))
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
    {
        return Some(gid.to_owned());
    }
    let (base, _) = base_catalog(ev, events);
    if let Some(gid) = base
        .get("game_id")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
    {
        return Some(gid.to_owned());
    }
    let skey = ev.get("sync_key").and_then(Value::as_str).unwrap_or("");
    skey.strip_prefix("game:").map(str::to_owned)
}

fn event_row(ev: &Value, events: &HashMap<String, Value>, reverts: &Map<String, Value>) -> Value {
    let empty = Map::new();
    let catalog = ev
        .get("catalog")
        .and_then(Value::as_object)
        .unwrap_or(&empty);
    let (base, base_missing) = base_catalog(ev, events);
    let is_tomb = ev.get("tombstone") == Some(&Value::Bool(true));
    let new_vals = if is_tomb { None } else { Some(catalog) };
    let eid = ev.get("event_id").and_then(Value::as_str).unwrap_or("");
    let name = catalog
        .get("name")
        .or_else(|| base.get("name"))
        .cloned()
        .unwrap_or(Value::Null);
    let mut row = json!({
        "event_id": eid,
        "created_at": ev.get("created_at").cloned().unwrap_or(Value::Null),
        "sequence": ev.get("sequence").and_then(Value::as_i64).unwrap_or(0),
        "sync_key": ev.get("sync_key").cloned().unwrap_or(Value::Null),
        "device_id": ev.get("device_id").cloned().unwrap_or(Value::Null),
        "kind": event_kind(ev, events),
        "game_id": event_game_id(ev, events),
        "name": name,
        "tombstone": is_tomb,
        "parents": ev.get("parents").cloned().unwrap_or_else(|| json!([])),
        "changes": Value::Object(diff_maps(Some(&base), new_vals)),
        "diff_base_missing": base_missing,
    });
    if let Some(link) = reverts.get(eid).filter(|v| v.is_object())
        && let Some(m) = row.as_object_mut()
    {
        m.insert("revert".into(), link.clone());
    }
    row
}

pub fn list_events(
    state: &Value,
    days: Option<f64>,
    kind: Option<&str>,
    game_id: Option<&str>,
    offset: usize,
    limit: Option<usize>,
) -> Result<Value, SyncError> {
    let (events, corrupt, metadata) = validated_events(state);
    let empty = Map::new();
    let reverts = metadata
        .get(JOURNAL_REVERTS_KEY)
        .and_then(Value::as_object)
        .unwrap_or(&empty);
    if let Some(d) = days
        && (!d.is_finite() || d <= 0.0)
    {
        return Err(SyncError::Validation(
            "days must be a positive number".to_owned(),
        ));
    }
    let lim = limit.unwrap_or(EVENT_PAGE_DEFAULT).min(EVENT_PAGE_MAX);
    let cutoff = days.map(|d| {
        let secs = (d * 86400.0) as i64;
        Timestamp::from_second(Timestamp::now().as_second().saturating_sub(secs))
            .unwrap_or(Timestamp::MIN)
    });
    let gap = events.values().any(|ev| {
        ev.get("parents")
            .and_then(Value::as_array)
            .is_some_and(|ps| {
                ps.iter()
                    .filter_map(Value::as_str)
                    .any(|pid| !events.contains_key(pid))
            })
    });

    let mut matched: Vec<&Value> = Vec::new();
    for ev in events.values() {
        let created = ev
            .get("created_at")
            .and_then(Value::as_str)
            .and_then(parse_dt);
        if let Some(c) = cutoff
            && created.is_none_or(|dt| dt < c)
        {
            continue;
        }
        if let Some(k) = kind.filter(|s| !s.is_empty()) {
            if k == "revert" {
                let eid = ev.get("event_id").and_then(Value::as_str).unwrap_or("");
                if !reverts.contains_key(eid) {
                    continue;
                }
            } else if event_kind(ev, &events) != k {
                continue;
            }
        }
        if let Some(gid) = game_id.filter(|s| !s.is_empty())
            && event_game_id(ev, &events).as_deref() != Some(gid)
        {
            continue;
        }
        matched.push(ev);
    }
    matched.sort_by_key(|ev| std::cmp::Reverse(order_key(ev)));
    let total = matched.len();
    let page: Vec<Value> = matched
        .into_iter()
        .skip(offset)
        .take(lim)
        .map(|ev| event_row(ev, &events, reverts))
        .collect();
    let stamps: Vec<Timestamp> = events
        .values()
        .filter_map(|e| {
            e.get("created_at")
                .and_then(Value::as_str)
                .and_then(parse_dt)
        })
        .collect();
    let earliest = stamps.iter().min().copied().map(format_iso);
    let latest = stamps.iter().max().copied().map(format_iso);
    let has_more = offset + page.len() < total;
    Ok(json!({
        "events": page,
        "total": total,
        "offset": offset,
        "limit": lim,
        "has_more": has_more,
        "journal_enabled": journal_enabled(state),
        "earliest_at": earliest,
        "latest_at": latest,
        "horizon": metadata.get(JOURNAL_HORIZON_KEY).cloned().unwrap_or(Value::Null),
        "gap": gap,
        "corrupt": corrupt,
    }))
}

pub fn materialize_as_of(state: &Value, when: Option<Timestamp>) -> Result<Value, SyncError> {
    let (events, corrupt, metadata) = validated_events(state);
    let mut eligible: Vec<&Value> = Vec::new();
    for ev in events.values() {
        let created = ev
            .get("created_at")
            .and_then(Value::as_str)
            .and_then(parse_dt)
            .unwrap_or(Timestamp::MIN);
        if when.is_none_or(|w| created <= w) {
            eligible.push(ev);
        }
    }
    // Order the per-key heads causally: a child whose peer clock is skewed
    // earlier than its parent's still supersedes it, and picking by
    // `created_at` first folded the stale parent (PP-238).
    let superseded = superseded_event_ids(&eligible);
    let mut heads: HashMap<String, &Value> = HashMap::new();
    for ev in &eligible {
        let key = ev.get("sync_key").and_then(Value::as_str).unwrap_or("");
        let eid = ev.get("event_id").and_then(Value::as_str).unwrap_or("");
        if key.is_empty() || superseded.contains(eid) {
            continue;
        }
        match heads.get(key) {
            None => {
                heads.insert(key.to_owned(), *ev);
            }
            Some(prev) if order_key(ev) > order_key(prev) => {
                heads.insert(key.to_owned(), *ev);
            }
            _ => {}
        }
    }
    let corrupt_keys: BTreeSet<String> = corrupt
        .iter()
        .filter_map(|c| c.get("sync_key").and_then(Value::as_str).map(str::to_owned))
        .collect();
    let mut rows: Vec<Value> = Vec::new();
    for (key, ev) in &heads {
        if corrupt_keys.contains(key) || ev.get("tombstone") == Some(&Value::Bool(true)) {
            continue;
        }
        if let Some(cat) = ev.get("catalog").and_then(Value::as_object)
            && !cat.is_empty()
        {
            let mut m = cat.clone();
            m.insert("sync_key".into(), Value::String(key.clone()));
            rows.push(Value::Object(m));
        }
    }
    rows.sort_by(|a, b| {
        let ka = (
            a.get("name")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_lowercase(),
            a.get("sync_key")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
        );
        let kb = (
            b.get("name")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_lowercase(),
            b.get("sync_key")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
        );
        ka.cmp(&kb)
    });
    let stamps: Vec<Timestamp> = events
        .values()
        .filter_map(|e| {
            e.get("created_at")
                .and_then(Value::as_str)
                .and_then(parse_dt)
        })
        .collect();
    let earliest = stamps.iter().min().copied();
    let latest = stamps.iter().max().copied();
    let horizon = metadata
        .get(JOURNAL_HORIZON_KEY)
        .cloned()
        .unwrap_or(Value::Null);
    let horizon_dt = horizon.as_str().and_then(parse_dt);
    let truncated = match (horizon_dt, when) {
        (Some(h), Some(w)) => w < h,
        _ => false,
    };
    let as_of_str = when
        .map(format_iso)
        .or_else(|| latest.map(format_iso))
        .unwrap_or_else(|| format_iso(Timestamp::now()));
    Ok(json!({
        "as_of": as_of_str,
        "requested": when.map(format_iso),
        "games": rows,
        "count": rows.len(),
        "before_first_event": eligible.is_empty(),
        "earliest_at": earliest.map(format_iso),
        "latest_at": latest.map(format_iso),
        "horizon": horizon,
        "truncated": truncated,
        "corrupt": corrupt,
        "unknown_keys": corrupt_keys.into_iter().collect::<Vec<_>>(),
    }))
}

pub fn compare(
    state: &Value,
    before: Option<&str>,
    after: &str,
    fields: Option<&[String]>,
    limit: Option<usize>,
) -> Result<Value, SyncError> {
    if !journal_enabled(state) {
        return Err(SyncError::Validation(
            "time-machine compare requires the library journal".to_owned(),
        ));
    }
    let after_dt = parse_as_of_date(after)?;
    let before_dt = match before.filter(|s| !s.trim().is_empty()) {
        Some(b) => Some(parse_as_of_date(b)?),
        None => None,
    };
    if let Some(b) = before_dt
        && b > after_dt
    {
        return Err(SyncError::Validation(
            "compare dates are reversed: 'before' is later than 'after'".to_owned(),
        ));
    }
    let later = materialize_as_of(state, Some(after_dt))?;
    let earlier = match before_dt {
        Some(b) => Some(materialize_as_of(state, Some(b))?),
        None => None,
    };

    let by_key = |view: &Value| -> BTreeMap<String, Value> {
        let mut m = BTreeMap::new();
        if let Some(arr) = view.get("games").and_then(Value::as_array) {
            for r in arr {
                if let Some(sk) = r.get("sync_key").and_then(Value::as_str) {
                    m.insert(sk.to_owned(), r.clone());
                }
            }
        }
        m
    };

    let mut added: BTreeMap<String, Value> = BTreeMap::new();
    let mut removed: BTreeMap<String, Value> = BTreeMap::new();
    let mut changed: Vec<Value> = Vec::new();
    if let Some(ref early) = earlier {
        let old_cat = by_key(early);
        let new_cat = by_key(&later);
        for (k, r) in &new_cat {
            if !old_cat.contains_key(k) {
                added.insert(k.clone(), r.clone());
            }
        }
        for (k, r) in &old_cat {
            if !new_cat.contains_key(k) {
                removed.insert(k.clone(), r.clone());
            }
        }
        let wanted: Option<HashSet<&str>> =
            fields.map(|fs| fs.iter().map(String::as_str).collect());
        for (k, old_r) in &old_cat {
            let Some(new_r) = new_cat.get(k) else {
                continue;
            };
            let mut delta = diff_maps(old_r.as_object(), new_r.as_object());
            if let Some(ref w) = wanted {
                delta.retain(|fk, _| w.contains(fk.as_str()));
            }
            if !delta.is_empty() {
                // FE-143: `added`/`removed` rows carry the record they describe
                // and `changed` rows did not, so the Compare panel fell back to
                // printing the raw sync key ("game:<id>") where every other row
                // printed a game name. The row names the *later* record, which
                // is the state the diff is "changed" from the older one to.
                changed.push(json!({
                    "sync_key": k,
                    "name": new_r.get("name").cloned().unwrap_or(Value::Null),
                    "record": new_r.clone(),
                    "fields": Value::Object(delta),
                }));
            }
        }
    } else {
        added = by_key(&later);
    }

    let page = limit
        .unwrap_or(COMPARE_PAGE_DEFAULT)
        .clamp(1, COMPARE_PAGE_MAX);
    let added_rows: Vec<Value> = added
        .iter()
        .take(page)
        .map(|(k, r)| json!({"sync_key": k, "record": r}))
        .collect();
    let removed_rows: Vec<Value> = removed
        .iter()
        .take(page)
        .map(|(k, r)| json!({"sync_key": k, "record": r}))
        .collect();
    let mut result = json!({
        "format": COMPARE_FORMAT,
        "before": before_dt.map(format_iso),
        "after": format_iso(after_dt),
        "summary": {
            "added": added.len(),
            "removed": removed.len(),
            "changed": changed.len(),
        },
        "added": added_rows,
        "removed": removed_rows,
        "changed": &changed[..changed.len().min(page)],
        "truncated": added.len().max(removed.len()).max(changed.len()) > page,
        "later_truncated": later.get("truncated").and_then(Value::as_bool).unwrap_or(false),
        "later_before_first_event": later.get("before_first_event").and_then(Value::as_bool).unwrap_or(false),
    });
    if let Some(early) = earlier
        && let Some(m) = result.as_object_mut()
    {
        let et = early
            .get("truncated")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let eb = early
            .get("before_first_event")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        m.insert("earlier_truncated".into(), Value::Bool(et));
        m.insert("earlier_before_first_event".into(), Value::Bool(eb));
        m.insert("baseline_incomplete".into(), Value::Bool(et || eb));
    }
    Ok(result)
}

fn validate_revert_fields(fields: Option<&[String]>) -> Result<Option<Vec<String>>, SyncError> {
    let Some(fs) = fields else {
        return Ok(None);
    };
    let mut invalid: Vec<String> = fs
        .iter()
        .filter(|f| !CATALOG_FIELDS.contains(&f.as_str()) || f.as_str() == "game_id")
        .cloned()
        .collect();
    if !invalid.is_empty() {
        invalid.sort();
        return Err(SyncError::Validation(format!(
            "non-catalog fields cannot be reverted: {invalid:?}"
        )));
    }
    Ok(Some(fs.to_vec()))
}

fn catalog_for_key(state: &Value, sync_key: &str) -> Result<Option<Map<String, Value>>, SyncError> {
    let games = state
        .get("games")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    for g in games {
        if stable_sync_key(g).ok().as_deref() == Some(sync_key) {
            return Ok(catalog_for_sync_key(g, sync_key)?.as_object().cloned());
        }
    }
    Ok(None)
}

pub fn plan_revert(
    state: &Value,
    event_id: &str,
    game_id: Option<&str>,
    fields: Option<&[String]>,
    undo: bool,
) -> Result<Value, SyncError> {
    let (events, _, _) = validated_events(state);
    let Some(event) = events.get(event_id) else {
        return Err(SyncError::Validation("event not in journal".to_owned()));
    };
    let wanted = validate_revert_fields(fields)?;
    let key = event.get("sync_key").and_then(Value::as_str).unwrap_or("");
    let empty = Map::new();
    let catalog = event
        .get("catalog")
        .and_then(Value::as_object)
        .unwrap_or(&empty);
    let (base, base_missing) = base_catalog(event, &events);
    // `event_game_id` also falls back to a `game:` sync key, which is the only
    // identity a tombstone whose parent was compacted still carries (PP-238).
    let resolved_gid = event_game_id(event, &events).unwrap_or_default();
    let resolved_gid = resolved_gid.as_str();
    if let Some(gid) = game_id.filter(|s| !s.is_empty())
        && !resolved_gid.is_empty()
        && gid != resolved_gid
    {
        return Err(SyncError::Validation(
            "event does not belong to that game".to_owned(),
        ));
    }
    let current = catalog_for_key(state, key)?;
    let is_tomb = event.get("tombstone") == Some(&Value::Bool(true));

    let target: Map<String, Value> = if undo {
        if base_missing {
            return Err(SyncError::Validation(
                "cannot undo: the event's base is unavailable".to_owned(),
            ));
        }
        if current.is_none() && !base.is_empty() && !is_tomb {
            // Undoing an edit of a since-deleted game rebuilt only the edited
            // fields, so the plan carried `{"genre": ...}` with no `game_id`,
            // `name`, or `library_sync_id`. Applying that appended a partial row
            // and every later `stable_sync_key` failed. Only a delete has a base
            // record worth restoring.
            return Err(SyncError::Validation(
                "cannot undo an edit of a deleted game; restore the game first".to_owned(),
            ));
        }
        let ev_diff = diff_maps(Some(&base), if is_tomb { None } else { Some(catalog) });
        let mut undo_fields: Vec<String> = ev_diff.keys().cloned().collect();
        if let Some(ref w) = wanted {
            undo_fields.retain(|f| w.contains(f));
        }
        if is_tomb {
            if wanted.is_some() && base.is_empty() {
                return Err(SyncError::Validation(
                    "cannot undo a delete without its base record".to_owned(),
                ));
            }
            // A delete has no per-field meaning: undoing it restores the record
            // the tombstone removed.
            base.clone()
        } else if event
            .get("parents")
            .and_then(Value::as_array)
            .is_none_or(Vec::is_empty)
            && base.is_empty()
            && wanted.is_none()
        {
            // Undoing an add removes the record, but only when the whole event
            // is being undone. With `fields` selected the partial target below
            // is the answer; clobbering it deleted the entire game.
            Map::new()
        } else {
            let mut t = current.clone().unwrap_or_default();
            for f in undo_fields {
                if let Some(bv) = base.get(&f) {
                    t.insert(f, bv.clone());
                } else {
                    t.remove(&f);
                }
            }
            t
        }
    } else if is_tomb {
        Map::new()
    } else if let Some(ref w) = wanted {
        if let Some(ref cur) = current {
            let mut t = cur.clone();
            for f in w {
                if let Some(cv) = catalog.get(f) {
                    t.insert(f.clone(), cv.clone());
                } else {
                    t.remove(f);
                }
            }
            t
        } else {
            catalog.clone()
        }
    } else {
        catalog.clone()
    };

    let diff = diff_maps(current.as_ref(), Some(&target));
    let mut changes = Vec::new();
    for (field, vals) in diff {
        if field == "game_id" {
            continue;
        }
        let action = if vals.get("to").is_none_or(Value::is_null) {
            "remove"
        } else {
            "set"
        };
        changes.push(json!({
            "field": field,
            "action": action,
            "from": vals.get("from").cloned().unwrap_or(Value::Null),
            "to": vals.get("to").cloned().unwrap_or(Value::Null),
        }));
    }
    let gid_out = if !resolved_gid.is_empty() {
        Some(resolved_gid.to_owned())
    } else {
        current
            .as_ref()
            .and_then(|c| c.get("game_id"))
            .and_then(Value::as_str)
            .map(str::to_owned)
    };
    // Creating or deleting a record is a change even when `game_id` is the only
    // field that differs, so a minimal record's add/delete revert is not a noop
    // (PP-238).
    let record_change = current.is_none() != target.is_empty();
    let noop = changes.is_empty() && !record_change;
    let target_val = if target.is_empty() {
        Value::Null
    } else {
        Value::Object(target)
    };
    Ok(json!({
        "format": REVERT_FORMAT,
        "sync_key": key,
        "game_id": gid_out,
        "event_id": event["event_id"],
        "undo": undo,
        "fields": wanted,
        "changes": changes,
        "target_catalog": target_val,
        "record_change": record_change,
        "base_token": state_token(state)?,
        "noop": noop,
    }))
}

/// Make sure a restored record carries the identity its sync key names.
fn with_sync_identity(record: Value, key: &str) -> Value {
    let mut record = record;
    let Some(map) = record.as_object_mut() else {
        return record;
    };
    let present = |field: &str| {
        map.get(field)
            .and_then(Value::as_str)
            .map(str::trim)
            .is_some_and(|value| !value.is_empty())
    };
    if let Some(rest) = key.strip_prefix("verified:") {
        if !present("library_sync_id") {
            map.insert("library_sync_id".to_owned(), json!(rest));
        }
    } else if let Some(rest) = key.strip_prefix("game:")
        && !present("game_id")
    {
        map.insert("game_id".to_owned(), json!(rest));
    }
    record
}

pub fn apply_revert(state: &mut Value, plan: &Value) -> Result<Value, SyncError> {
    if !plan.is_object() || plan.get("format").and_then(Value::as_str) != Some(REVERT_FORMAT) {
        return Err(SyncError::Validation("invalid revert plan".to_owned()));
    }
    if !journal_enabled(state) {
        return Err(SyncError::Validation(
            "time-machine reverts require the library journal".to_owned(),
        ));
    }
    let cur_token = state_token(state)?;
    if plan.get("base_token").and_then(Value::as_str) != Some(cur_token.as_str()) {
        return Err(SyncError::Stale(
            "revert plan is stale: the library changed after the preview".to_owned(),
        ));
    }
    let fields: Option<Vec<String>> = plan.get("fields").and_then(Value::as_array).map(|a| {
        a.iter()
            .filter_map(Value::as_str)
            .map(str::to_owned)
            .collect()
    });
    let replay = plan_revert(
        state,
        plan.get("event_id").and_then(Value::as_str).unwrap_or(""),
        plan.get("game_id").and_then(Value::as_str),
        fields.as_deref(),
        plan.get("undo").and_then(Value::as_bool).unwrap_or(false),
    )?;
    if replay.get("noop").and_then(Value::as_bool).unwrap_or(false) {
        return Ok(json!({"changed": false, "applied": 0}));
    }
    let key = replay
        .get("sync_key")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let target = replay
        .get("target_catalog")
        .filter(|v| !v.is_null())
        .cloned();

    let index = state
        .get("games")
        .and_then(Value::as_array)
        .and_then(|games| {
            games
                .iter()
                .position(|g| stable_sync_key(g).ok().as_deref() == Some(key.as_str()))
        });
    if target.is_none() && index.is_none() {
        return Ok(json!({"changed": false, "applied": 0}));
    }
    let new_game = match (index, &target) {
        (Some(i), Some(t)) => {
            let cur = state
                .get("games")
                .and_then(Value::as_array)
                .and_then(|g| g.get(i));
            replace_catalog(cur, Some(t))
        }
        (Some(_), None) => None,
        (None, Some(t)) => Some(t.clone()),
        (None, None) => None,
    }
    // `make_event` adds the identity to the *event* copy only, so a record built
    // from a partial catalog could land in `games` without a `library_sync_id`
    // and then fail `stable_sync_key` for every later state token.
    .map(|record| with_sync_identity(record, &key));

    let dev = ensure_device_id(state)?;
    let eid = {
        let meta = metadata_mut(state)?;
        let parents: Vec<String> = meta
            .get("heads")
            .and_then(|h| h.get(&key))
            .and_then(Value::as_array)
            .map(|a| {
                a.iter()
                    .filter_map(Value::as_str)
                    .map(str::to_owned)
                    .collect()
            })
            .unwrap_or_default();
        let seq = next_sequence(meta);
        let ev = make_event(
            &dev,
            seq,
            &key,
            &parents,
            new_game.as_ref(),
            target.is_none() && new_game.is_none(),
            None,
        )?;
        let eid = ev["event_id"].as_str().unwrap_or("").to_owned();
        append_event(meta, &ev, true)?;
        if let Some(h) = meta.get_mut("heads").and_then(Value::as_object_mut) {
            h.insert(key.clone(), json!([eid]));
        }
        let changed_fields: Vec<Value> = replay
            .get("changes")
            .and_then(Value::as_array)
            .map(|a| a.iter().filter_map(|r| r.get("field").cloned()).collect())
            .unwrap_or_default();
        let reverts = meta
            .entry(JOURNAL_REVERTS_KEY.to_owned())
            .or_insert_with(|| Value::Object(Map::new()));
        if !reverts.is_object() {
            *reverts = Value::Object(Map::new());
        }
        if let Some(rm) = reverts.as_object_mut() {
            rm.insert(
                eid.clone(),
                json!({
                    "source_event": replay["event_id"],
                    "fields": changed_fields,
                    "undo": plan.get("undo").and_then(Value::as_bool).unwrap_or(false),
                }),
            );
        }
        meta.insert("_suppress_local_recording".into(), Value::Bool(true));
        eid
    };

    if let Some(games) = state.get_mut("games").and_then(Value::as_array_mut) {
        match (index, &new_game) {
            (Some(i), None) => {
                games.remove(i);
            }
            (Some(i), Some(ng)) => {
                games[i] = ng.clone();
            }
            (None, Some(ng)) => {
                games.push(ng.clone());
            }
            (None, None) => {}
        }
    }
    let field_changes = replay
        .get("changes")
        .and_then(Value::as_array)
        .map(Vec::len)
        .unwrap_or(0);
    // A record-level add/delete carries no field row, so count it too (PP-238).
    let record_change = replay
        .get("record_change")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let applied_count = field_changes + usize::from(record_change);
    Ok(json!({
        "changed": true,
        "applied": applied_count,
        "event_id": eid,
        "deleted": new_game.is_none() && index.is_some(),
        "restored": index.is_none() && new_game.is_some(),
    }))
}

pub fn compact_journal(state: &mut Value) -> Result<Value, SyncError> {
    let sync_on = sync_enabled(state);
    let now_dt = Timestamp::now();
    let meta = metadata_mut(state)?;
    let mut events = state_event_map(meta)?;
    let mut protected: HashSet<String> = HashSet::new();
    if let Some(heads) = meta.get("heads").and_then(Value::as_object) {
        for ids in heads.values() {
            if let Some(arr) = ids.as_array() {
                for id in arr.iter().filter_map(Value::as_str) {
                    protected.insert(id.to_owned());
                }
            }
        }
    }
    if sync_on {
        if let Some(outbox) = meta.get("outbox").and_then(Value::as_array) {
            for ev in outbox {
                if let Some(id) = ev.get("event_id").and_then(Value::as_str) {
                    protected.insert(id.to_owned());
                }
            }
        }
        let snap: Vec<String> = protected.iter().cloned().collect();
        for id in snap {
            protected.extend(ancestors(&id, &events));
        }
    }
    let cutoff = Timestamp::from_second(
        now_dt
            .as_second()
            .saturating_sub(JOURNAL_RETENTION_DAYS * 86400),
    )
    .unwrap_or(Timestamp::MIN);
    let expired: HashSet<String> = events
        .values()
        .filter_map(|ev| {
            let id = ev.get("event_id").and_then(Value::as_str)?;
            if protected.contains(id) {
                return None;
            }
            let ts = ev
                .get("created_at")
                .and_then(Value::as_str)
                .and_then(parse_dt)
                .unwrap_or(now_dt);
            (ts < cutoff).then(|| id.to_owned())
        })
        .collect();

    let (drop_set, overflow) = if events.len() > JOURNAL_MAX_EVENTS && !sync_on {
        let mut retained = protected.clone();
        let mut all_evs: Vec<&Value> = events.values().collect();
        all_evs.sort_by_key(|ev| std::cmp::Reverse(order_key(ev)));
        for ev in all_evs {
            if retained.len() >= JOURNAL_MAX_EVENTS {
                break;
            }
            if let Some(id) = ev.get("event_id").and_then(Value::as_str) {
                retained.insert(id.to_owned());
            }
        }
        let drops: HashSet<String> = events
            .keys()
            .filter(|id| !retained.contains(*id))
            .cloned()
            .collect();
        let ov = events.len().saturating_sub(drops.len()) > JOURNAL_MAX_EVENTS;
        (drops, ov)
    } else {
        let ov = events.len().saturating_sub(expired.len()) > JOURNAL_MAX_EVENTS;
        (expired, ov)
    };

    if !drop_set.is_empty() {
        let newest_drop = drop_set
            .iter()
            .filter_map(|id| events.get(id))
            .filter_map(|ev| {
                ev.get("created_at")
                    .and_then(Value::as_str)
                    .and_then(parse_dt)
            })
            .max()
            .unwrap_or(now_dt);
        for id in &drop_set {
            events.remove(id);
        }
        let mut ev_obj = Map::new();
        for (k, v) in &events {
            ev_obj.insert(k.clone(), v.clone());
        }
        meta.insert("events".into(), Value::Object(ev_obj));
        if let Some(outbox) = meta.get_mut("outbox").and_then(Value::as_array_mut) {
            outbox.retain(|ev| {
                ev.get("event_id")
                    .and_then(Value::as_str)
                    .is_none_or(|id| !drop_set.contains(id))
            });
        }
        // Reverts are keyed by the event that carries them, so leaving entries
        // for dropped events grew `journal_reverts` without bound in library.json.
        if let Some(reverts) = meta
            .get_mut(JOURNAL_REVERTS_KEY)
            .and_then(Value::as_object_mut)
        {
            reverts.retain(|id, _| events.contains_key(id));
        }
        let prior = meta
            .get(JOURNAL_HORIZON_KEY)
            .and_then(Value::as_str)
            .and_then(parse_dt);
        let horizon = prior.map(|p| p.max(newest_drop)).unwrap_or(newest_drop);
        meta.insert(
            JOURNAL_HORIZON_KEY.into(),
            Value::String(format_iso(horizon)),
        );
        let prev_total = meta
            .get(JOURNAL_COMPACT_TOTAL_KEY)
            .and_then(Value::as_u64)
            .unwrap_or(0);
        meta.insert(
            JOURNAL_COMPACT_TOTAL_KEY.into(),
            json!(prev_total + drop_set.len() as u64),
        );
    }
    if overflow {
        meta.insert(JOURNAL_OVERFLOW_KEY.into(), Value::Bool(true));
    } else {
        meta.remove(JOURNAL_OVERFLOW_KEY);
    }
    meta.insert(
        JOURNAL_COMPACT_CHECK_KEY.into(),
        Value::String(format_iso(now_dt)),
    );
    Ok(json!({
        "dropped": drop_set.len(),
        "remaining": events.len(),
        "horizon": meta.get(JOURNAL_HORIZON_KEY).cloned().unwrap_or(Value::Null),
        "overflow": overflow,
    }))
}

pub fn maybe_compact_journal(state: &mut Value) -> Option<Value> {
    let meta = state.get(SYNC_METADATA_KEY)?.as_object()?;
    let count = match meta.get("events") {
        Some(Value::Object(m)) => m.len(),
        Some(Value::Array(a)) => a.len(),
        _ => 0,
    };
    let now_dt = Timestamp::now();
    let checked = meta
        .get(JOURNAL_COMPACT_CHECK_KEY)
        .and_then(Value::as_str)
        .and_then(parse_dt);
    let due = count >= JOURNAL_MAX_EVENTS
        || checked.is_none_or(|c| {
            now_dt.as_second().saturating_sub(c.as_second()) >= JOURNAL_COMPACT_CHECK_HOURS * 3600
        });
    if !due {
        return None;
    }
    match compact_journal(state) {
        Ok(report) => {
            if let Ok(m) = metadata_mut(state) {
                m.remove(JOURNAL_COMPACT_ERROR_KEY);
            }
            if report.get("dropped").and_then(Value::as_u64).unwrap_or(0) > 0 {
                Some(report)
            } else {
                None
            }
        }
        Err(err) => {
            if let Ok(m) = metadata_mut(state) {
                m.insert(
                    JOURNAL_COMPACT_ERROR_KEY.into(),
                    Value::String(err.to_string().chars().take(300).collect()),
                );
                m.insert(
                    JOURNAL_COMPACT_CHECK_KEY.into(),
                    Value::String(format_iso(now_dt)),
                );
            }
            None
        }
    }
}

fn project_sync_game(game: &Value) -> Value {
    let Some(obj) = game.as_object() else {
        return Value::Object(Map::new());
    };
    let mut slim = Map::new();
    for &k in crate::library_sync::CATALOG_FIELDS
        .iter()
        .chain(crate::library_sync::SNAPSHOT_IDENTITY_FIELDS.iter())
    {
        if let Some(v) = obj.get(k) {
            slim.insert(k.to_owned(), v.clone());
        }
    }
    Value::Object(slim)
}

fn sync_game_matches(before_slim: &Value, after_full: &Value) -> bool {
    let (Some(b), Some(a)) = (before_slim.as_object(), after_full.as_object()) else {
        return before_slim == after_full;
    };
    for &k in crate::library_sync::CATALOG_FIELDS
        .iter()
        .chain(crate::library_sync::SNAPSHOT_IDENTITY_FIELDS.iter())
    {
        if b.get(k) != a.get(k) {
            return false;
        }
    }
    true
}

/// Lightweight pre-commit snapshot capturing only shared catalog & identity fields of `games`.
/// Mirrors `openbox.py` + `parity_library_sync.py::capture_sync_snapshot`.
pub fn capture_transaction_snapshot(state: &Value) -> Option<Value> {
    if !sync_enabled(state) && !journal_enabled(state) {
        return None;
    }
    let games = state
        .get("games")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    let projected: Vec<Value> = games.iter().map(project_sync_game).collect();
    Some(Value::Array(projected))
}

/// Post-commit hook wired into `AppState::set_sync_hooks` so every local state mutation
/// automatically records causal catalog events when sync or journal is enabled.
pub fn record_transaction_hook(before: &Value, after: &mut Value) {
    if let Some(m) = after
        .get_mut(SYNC_METADATA_KEY)
        .and_then(Value::as_object_mut)
        && m.remove("_suppress_local_recording").is_some()
    {
        return;
    }
    if !sync_enabled(after) && !journal_enabled(after) {
        return;
    }
    if before.is_null() {
        // Recording just transitioned from disabled to enabled (RC-04): baseline the
        // existing catalog so Time Machine and Library Sync start from a valid head.
        let _ = crate::library_sync::bootstrap_local_catalog(after, None, None);
        return;
    }
    let before_games: &[Value] = if let Some(arr) = before.as_array() {
        arr.as_slice()
    } else {
        before
            .get("games")
            .and_then(Value::as_array)
            .map(Vec::as_slice)
            .unwrap_or(&[])
    };

    // Fast path: check in place without cloning `after["games"]` when lengths match.
    let (diff_before, diff_after): (Vec<Value>, Vec<Value>) = {
        let after_slice = after
            .get("games")
            .and_then(Value::as_array)
            .map(Vec::as_slice)
            .unwrap_or(&[]);
        if before_games.len() == after_slice.len() {
            let mut changed_indices = Vec::new();
            let mut same_order_ids = true;
            for (idx, (b, a)) in before_games.iter().zip(after_slice.iter()).enumerate() {
                if b.get("game_id") != a.get("game_id") {
                    same_order_ids = false;
                    break;
                }
                if !sync_game_matches(b, a) {
                    changed_indices.push(idx);
                }
            }
            if same_order_ids {
                if changed_indices.is_empty() {
                    if let Err(err) = crate::library_sync::ensure_device_id(after) {
                        crate::library_sync::set_sync_error(
                            after,
                            &err.to_string(),
                            "SYNC_METADATA_INVALID",
                        );
                    } else {
                        maybe_compact_journal(after);
                    }
                    return;
                }
                let db: Vec<Value> = changed_indices
                    .iter()
                    .map(|&i| before_games[i].clone())
                    .collect();
                let da: Vec<Value> = changed_indices
                    .iter()
                    .map(|&i| project_sync_game(&after_slice[i]))
                    .collect();
                (db, da)
            } else {
                (
                    before_games.to_vec(),
                    after_slice.iter().map(project_sync_game).collect(),
                )
            }
        } else {
            (
                before_games.to_vec(),
                after_slice.iter().map(project_sync_game).collect(),
            )
        }
    };

    if let Err(err) =
        crate::library_sync::record_local_changes(after, &diff_before, &diff_after, None, None)
    {
        crate::library_sync::set_sync_error(after, &err.to_string(), "SYNC_IDENTITY_AMBIGUOUS");
    } else {
        maybe_compact_journal(after);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::library_sync::{record_local_changes, stable_sync_key};

    fn game(name: &str, genre: Option<&str>) -> Value {
        let mut value = json!({
            "game_id": "g1",
            "name": name,
            "platform": "PC",
            "path": "/games/g1/run.sh",
        });
        if let Some(genre) = genre {
            value["genre"] = json!(genre);
        }
        value
    }

    /// A library with an add event and an edit event for `game:g1`.
    fn journal(now: &str) -> Value {
        let mut state = json!({"games": [game("Quake", None)], "settings": {}});
        // Bootstrap first so the edit has a parent: without a head it would be
        // recorded as a root event and undo would mean "delete the record".
        crate::library_sync::bootstrap_local_catalog(
            &mut state,
            Some("2026-01-01T00:00:00+00:00"),
            Some("device-a"),
        );
        let before = state["games"].as_array().cloned().unwrap_or_default();
        let after = vec![game("Quake II", Some("FPS"))];
        record_local_changes(&mut state, &before, &after, Some(now), Some("device-a"))
            .expect("record edit");
        state["games"] = json!(after);
        state
    }

    fn last_event(state: &Value) -> Value {
        let events = state[SYNC_METADATA_KEY]["events"]
            .as_object()
            .expect("events");
        events
            .values()
            .max_by_key(|event| {
                (
                    event["created_at"].as_str().unwrap_or("").to_owned(),
                    event["sequence"].as_i64().unwrap_or(0),
                )
            })
            .cloned()
            .expect("an event")
    }

    // RC-42: dropping expired/overflow events left their `journal_reverts`
    // entries behind, so library.json grew dead metadata without bound.
    #[test]
    fn compaction_prunes_reverts_for_dropped_events() {
        let mut state = json!({"games": [], "settings": {}});
        let added = vec![game("Quake", None)];
        record_local_changes(
            &mut state,
            &[],
            &added,
            Some("1999-01-01T00:00:00+00:00"),
            Some("device-a"),
        )
        .expect("record an old add");
        state["games"] = json!(added);
        let before = state["games"].as_array().cloned().unwrap_or_default();
        let edited = vec![game("Quake II", Some("FPS"))];
        record_local_changes(
            &mut state,
            &before,
            &edited,
            Some("2999-01-01T00:00:00+00:00"),
            Some("device-a"),
        )
        .expect("record a current edit");
        state["games"] = json!(edited);

        let mut ids: Vec<(String, String)> = state[SYNC_METADATA_KEY]["events"]
            .as_object()
            .expect("events")
            .iter()
            .map(|(id, ev)| {
                (
                    ev["created_at"].as_str().unwrap_or("").to_owned(),
                    id.clone(),
                )
            })
            .collect();
        ids.sort();
        let old_id = ids.first().expect("an old event").1.clone();
        let live_id = ids.last().expect("a current event").1.clone();
        assert_ne!(old_id, live_id);
        state[SYNC_METADATA_KEY][JOURNAL_REVERTS_KEY] = json!({
            old_id.clone(): {"fields": ["name"]},
            live_id.clone(): {"fields": ["genre"]},
        });

        let report = compact_journal(&mut state).expect("compact");
        assert!(
            report["dropped"].as_u64().unwrap_or(0) >= 1,
            "nothing was dropped: {report}"
        );
        let reverts = state[SYNC_METADATA_KEY][JOURNAL_REVERTS_KEY]
            .as_object()
            .expect("journal_reverts");
        assert!(
            !reverts.contains_key(&old_id),
            "a dropped event kept its revert metadata: {reverts:?}"
        );
        assert!(
            reverts.contains_key(&live_id),
            "a live event lost its revert metadata: {reverts:?}"
        );
    }

    // PP-36: undoing an edit of a since-deleted game rebuilt only the edited
    // fields, so applying it appended a partial row that broke every later
    // `stable_sync_key`.
    #[test]
    fn undoing_an_edit_of_a_deleted_game_is_refused() {
        let mut state = journal("2026-01-01T00:00:10+00:00");
        let edit = last_event(&state);
        let edit_id = edit["event_id"].as_str().unwrap_or("").to_owned();
        let before = state["games"].as_array().cloned().unwrap_or_default();
        record_local_changes(
            &mut state,
            &before,
            &[],
            Some("2026-01-01T00:00:20+00:00"),
            Some("device-a"),
        )
        .expect("record delete");
        state["games"] = json!([]);

        let error = plan_revert(&state, &edit_id, None, None, true)
            .expect_err("undoing an edit of a deleted game must be refused");
        assert!(
            error.to_string().contains("deleted game"),
            "unexpected error: {error}"
        );
        assert_eq!(state["games"], json!([]));
    }

    #[test]
    fn undoing_a_delete_still_restores_the_game() {
        let mut state = journal("2026-01-01T00:00:10+00:00");
        let before = state["games"].as_array().cloned().unwrap_or_default();
        record_local_changes(
            &mut state,
            &before,
            &[],
            Some("2026-01-01T00:00:20+00:00"),
            Some("device-a"),
        )
        .expect("record delete");
        state["games"] = json!([]);
        let delete_id = last_event(&state)["event_id"]
            .as_str()
            .unwrap_or("")
            .to_owned();

        let plan = plan_revert(&state, &delete_id, None, None, true).expect("plan");
        let result = apply_revert(&mut state, &plan).expect("apply");
        assert_eq!(result["restored"], json!(true));
        let restored = &state["games"][0];
        assert_eq!(restored["name"], json!("Quake II"));
        assert_eq!(restored["game_id"], json!("g1"));
        assert_eq!(stable_sync_key(restored).expect("key"), "game:g1");
    }

    // PP-36: `fields=[...]` on an add undo deleted the whole record.
    #[test]
    fn a_partial_undo_of_an_add_keeps_the_rest_of_the_game() {
        let mut state = json!({"games": [], "settings": {}});
        let after = vec![game("Quake", Some("FPS"))];
        record_local_changes(
            &mut state,
            &[],
            &after,
            Some("2026-01-01T00:00:10+00:00"),
            Some("device-a"),
        )
        .expect("record add");
        state["games"] = json!(after);
        let add_id = last_event(&state)["event_id"]
            .as_str()
            .unwrap_or("")
            .to_owned();

        let fields = vec!["genre".to_owned()];
        let plan = plan_revert(&state, &add_id, None, Some(&fields), true).expect("plan");
        assert!(
            !plan["target_catalog"].is_null(),
            "a field undo must not delete the game"
        );
        let result = apply_revert(&mut state, &plan).expect("apply");
        assert_eq!(result["deleted"], json!(false));
        assert_eq!(state["games"].as_array().map(Vec::len), Some(1));
        assert_eq!(state["games"][0]["name"], json!("Quake"));
        assert!(state["games"][0].get("genre").is_none());
    }

    #[test]
    fn record_transaction_hook_initializes_library_sync_when_games_unchanged() {
        let mut after = json!({
            "games": [],
            "settings": {},
        });
        let snap = capture_transaction_snapshot(&after).expect("journal enabled by default");
        record_transaction_hook(&snap, &mut after);
        let sync = after
            .get(SYNC_METADATA_KEY)
            .and_then(Value::as_object)
            .expect("library_sync metadata must be initialized even with zero changed games");
        assert!(
            sync.get("device_id")
                .and_then(Value::as_str)
                .is_some_and(|s| !s.is_empty())
        );
        assert_eq!(sync.get("events"), Some(&json!({})));
        assert_eq!(sync.get("heads"), Some(&json!({})));
        assert_eq!(sync.get("outbox"), Some(&json!([])));
        assert!(sync.contains_key(JOURNAL_COMPACT_CHECK_KEY));
    }

    /// FE-143: a `changed` row carried only `sync_key` + `fields`, while the
    /// `added`/`removed` rows beside it carried the record they described. The
    /// Compare panel had nothing to print but the raw sync key, so an edited
    /// game showed up as "game:...".
    #[test]
    fn compare_changed_rows_carry_the_record_and_name() {
        let state = journal("2026-01-02T00:00:00+00:00");
        let result = compare(
            &state,
            Some("2026-01-01T12:00:00+00:00"),
            "2026-01-03T00:00:00+00:00",
            None,
            None,
        )
        .expect("compare");
        let changed = result["changed"].as_array().expect("changed rows");
        assert_eq!(1, changed.len(), "the single edit is the only change");
        let row = &changed[0];
        assert!(
            row["sync_key"].is_string(),
            "the key still identifies the row"
        );
        assert_eq!(json!("Quake II"), row["name"], "row names the later record");
        assert_eq!(json!("Quake II"), row["record"]["name"]);
        assert_eq!(json!({"from": null, "to": "FPS"}), row["fields"]["genre"]);
        assert_eq!(json!("FPS"), row["record"]["genre"]);
    }
}
