//! Pure, bounded ES-DE `gamelist.xml` import parser, planner, and applier
//! (`pkg/parity/parity_esde_import.py`).

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::fs;
use std::path::Path;
use std::sync::LazyLock;

use openbox_core::ApiError;
use openbox_platform::{expand_user, resolve_non_strict};
use quick_xml::Reader;
use quick_xml::events::Event;
use regex::Regex;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};

pub const MAX_XML_BYTES: usize = 32 * 1024 * 1024;

static YEAR_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(\d{4})").expect("valid year regex"));

fn local_tag_lower(raw: &str) -> String {
    raw.rsplit(['}', ':']).next().unwrap_or(raw).to_lowercase()
}

fn parse_year(value: &str) -> String {
    let compact: String = value.chars().filter(|c| c.is_ascii_digit()).collect();
    if compact.len() >= 8
        && let Ok(y) = compact[..4].parse::<u32>()
        && (1000..=9999).contains(&y)
    {
        return y.to_string();
    }
    for cap in YEAR_RE.captures_iter(value) {
        if let Some(m) = cap.get(1)
            && let Ok(y) = m.as_str().parse::<u32>()
            && (1000..=9999).contains(&y)
        {
            return y.to_string();
        }
    }
    String::new()
}

fn parse_bool(value: &str) -> bool {
    matches!(
        value.trim().to_lowercase().as_str(),
        "1" | "true" | "yes" | "on"
    )
}

/// Resolve one gamelist path against the gamelist's own folder.
///
/// ES-DE writes absolute paths, `./`-relative ones, and bare relative ones
/// (`../downloaded_media/cover.png`, `SubDir/game.sfc`). Only the `./` form used to
/// be resolved, so everything else stayed relative to the server's working
/// directory: the media never matched and a ROM row pointed at nothing. A
/// drive-letter or UNC prefix is absolute on its own and is left alone.
fn source_path(value: &str, parent: Option<&Path>) -> String {
    let raw = value.trim().replace('\\', "/");
    if raw.is_empty() {
        return String::new();
    }
    let absolute = Path::new(&raw).is_absolute() || windows_prefix(&raw);
    if absolute || raw.starts_with('~') {
        return expand_user(Path::new(&raw)).to_string_lossy().into_owned();
    }
    let Some(p) = parent else {
        return expand_user(Path::new(&raw)).to_string_lossy().into_owned();
    };
    let joined = p.join(&raw);
    fs::canonicalize(&joined)
        .unwrap_or_else(|_| resolve_non_strict(&joined))
        .to_string_lossy()
        .into_owned()
}

/// Read at most `MAX_XML_BYTES + 1` bytes, so an unbounded special file cannot
/// exhaust memory before the size check runs.
fn read_bounded(path: &Path) -> std::io::Result<Vec<u8>> {
    use std::io::Read;
    let file = fs::File::open(path)?;
    let mut data = Vec::new();
    file.take(MAX_XML_BYTES as u64 + 1).read_to_end(&mut data)?;
    Ok(data)
}

fn canonical_json_digest(val: &Value) -> String {
    fn sort_val(v: &Value) -> Value {
        match v {
            Value::Object(m) => {
                let btree: BTreeMap<&String, &Value> = m.iter().collect();
                let mut out = Map::new();
                for (k, v) in btree {
                    out.insert(k.clone(), sort_val(v));
                }
                Value::Object(out)
            }
            Value::Array(arr) => Value::Array(arr.iter().map(sort_val).collect()),
            other => other.clone(),
        }
    }
    let bytes = serde_json::to_vec(&sort_val(val)).unwrap_or_default();
    hex::encode(Sha256::digest(&bytes))
}

/// Windows drive/UNC prefix test. Only whole prefixes are compared: slicing
/// `&text[1..3]` panics whenever byte 3 lands inside a multi-byte UTF-8
/// character (e.g. `<path>a日本語.sfc</path>`).
fn windows_prefix(text: &str) -> bool {
    let bytes = text.as_bytes();
    (bytes.len() >= 3
        && bytes[0].is_ascii_alphabetic()
        && bytes.get(1..3) == Some(b":/".as_slice()))
        || text.starts_with("//")
}

/// Normalize a path for comparison without changing its case.
fn path_text(raw: &str) -> String {
    let text = raw.trim().replace('\\', "/");
    if text.is_empty() {
        return String::new();
    }
    resolve_non_strict(Path::new(&text))
        .to_string_lossy()
        .replace('\\', "/")
}

/// Comparison key for a path. Windows paths are case-insensitive, so they fold to ASCII
/// lower case; `to_ascii_lowercase` (not `to_lowercase`) keeps the byte length identical
/// to [`path_text`], which lets callers slice an original-case suffix by an offset taken
/// from the key.
fn path_key(raw: &str) -> String {
    let norm = path_text(raw);
    if windows_prefix(&norm) {
        norm.to_ascii_lowercase()
    } else {
        norm
    }
}

pub fn parse_gamelist_bytes(
    data: &[u8],
    label: &str,
    parent: Option<&Path>,
) -> Result<Value, ApiError> {
    if data.len() > MAX_XML_BYTES {
        return Err(ApiError::bad_request(format!(
            "ES-DE XML is too large ({} bytes; limit is {MAX_XML_BYTES} bytes).",
            data.len()
        ))
        .with_code("ESDE_INVALID_SOURCE"));
    }
    let digest = hex::encode(Sha256::digest(data));
    let mut reader = Reader::from_reader(data);
    reader.config_mut().trim_text(false);
    let mut buf = Vec::new();
    let mut root_seen = false;
    let mut depth = 0usize;
    let mut in_game = false;
    let mut row_num = 0usize;
    let mut cur_field: Option<String> = None;
    let mut cur_text = String::new();
    let mut fields: HashMap<String, String> = HashMap::new();

    let mut games = Vec::new();
    let mut errors = Vec::new();
    let mut skipped = 0usize;

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(e)) => {
                let tag = local_tag_lower(e.name().as_ref());
                if !root_seen {
                    root_seen = true;
                    if !matches!(tag.as_str(), "gamelist" | "game_list") {
                        return Err(ApiError::bad_request(format!(
                            "Could not parse ES-DE XML {label}: root element must be gameList."
                        ))
                        .with_code("ESDE_INVALID_SOURCE"));
                    }
                } else if depth == 1 && tag == "game" {
                    in_game = true;
                    row_num += 1;
                    fields.clear();
                } else if in_game && depth == 2 {
                    cur_field = Some(tag);
                    cur_text.clear();
                }
                depth += 1;
            }
            Ok(Event::Empty(e)) => {
                let tag = local_tag_lower(e.name().as_ref());
                if !root_seen {
                    root_seen = true;
                    if !matches!(tag.as_str(), "gamelist" | "game_list") {
                        return Err(ApiError::bad_request(format!(
                            "Could not parse ES-DE XML {label}: root element must be gameList."
                        ))
                        .with_code("ESDE_INVALID_SOURCE"));
                    }
                }
            }
            Ok(Event::Text(t)) => {
                if cur_field.is_some() {
                    let s = quick_xml::escape::unescape(t.as_ref())
                        .unwrap_or_else(|_| std::borrow::Cow::Borrowed(t.as_ref()));
                    cur_text.push_str(&s);
                }
            }
            Ok(Event::GeneralRef(r)) => {
                if cur_field.is_some() {
                    let content = r.as_ref();
                    if content.starts_with('#') {
                        if let Ok(Some(decoded)) =
                            quick_xml::events::BytesRef::new(content).resolve_char_ref()
                        {
                            cur_text.push(decoded);
                        } else {
                            cur_text.push_str(&format!("&{content};"));
                        }
                    } else if let Some(decoded) = quick_xml::escape::resolve_xml_entity(content) {
                        cur_text.push_str(decoded);
                    } else {
                        cur_text.push_str(&format!("&{content};"));
                    }
                }
            }
            Ok(Event::CData(c)) => {
                if cur_field.is_some() {
                    cur_text.push_str(c.as_ref());
                }
            }
            Ok(Event::End(e)) => {
                depth = depth.saturating_sub(1);
                let tag = local_tag_lower(e.name().as_ref());
                if in_game && depth == 2 {
                    if let Some(f) = cur_field.take() {
                        let val = cur_text.trim().to_owned();
                        if !val.is_empty() {
                            fields.entry(f).or_insert(val);
                        }
                    }
                } else if in_game && depth == 1 && tag == "game" {
                    in_game = false;
                    let name = fields.get("name").cloned().unwrap_or_default();
                    let path =
                        source_path(fields.get("path").map(String::as_str).unwrap_or(""), parent);
                    if name.is_empty() || path.is_empty() {
                        skipped += 1;
                        errors.push(format!("Game row {row_num}: name and path are required"));
                        continue;
                    }
                    let mut entry = Map::new();
                    entry.insert("name".into(), Value::String(name));
                    entry.insert("path".into(), Value::String(path.clone()));
                    entry.insert("source".into(), Value::String("ES-DE".to_owned()));
                    let put = |m: &mut Map<String, Value>, k: &str, v: String| {
                        if !v.is_empty() {
                            m.insert(k.to_owned(), Value::String(v));
                        }
                    };
                    put(
                        &mut entry,
                        "platform",
                        fields.get("system").cloned().unwrap_or_default(),
                    );
                    put(
                        &mut entry,
                        "genre",
                        fields.get("genre").cloned().unwrap_or_default(),
                    );
                    put(
                        &mut entry,
                        "developer",
                        fields.get("developer").cloned().unwrap_or_default(),
                    );
                    put(
                        &mut entry,
                        "publisher",
                        fields.get("publisher").cloned().unwrap_or_default(),
                    );
                    let desc = fields
                        .get("desc")
                        .or_else(|| fields.get("description"))
                        .cloned()
                        .unwrap_or_default();
                    put(&mut entry, "description", desc);
                    put(
                        &mut entry,
                        "year",
                        parse_year(fields.get("releasedate").map(String::as_str).unwrap_or("")),
                    );
                    put(
                        &mut entry,
                        "region",
                        fields.get("region").cloned().unwrap_or_default(),
                    );
                    put(
                        &mut entry,
                        "max_players",
                        fields.get("players").cloned().unwrap_or_default(),
                    );
                    // A stated `false` is information: `overwrite_fields` lists both
                    // flags as overridable, and dropping the false here meant a flag
                    // could be set from ES-DE but never cleared.
                    for flag in ["favorite", "hidden"] {
                        if let Some(raw) = fields.get(flag) {
                            entry.insert(flag.to_owned(), Value::Bool(parse_bool(raw)));
                        }
                    }
                    let source_id = fields.get("id").cloned().unwrap_or_default();
                    put(&mut entry, "esde_source_id", source_id.clone());
                    for (xml_k, ob_k) in [
                        ("image", "cover"),
                        ("thumbnail", "cover"),
                        ("marquee", "clear_logo"),
                        ("video", "video_snap"),
                        ("manual", "manual"),
                        ("manualpath", "manual"),
                        ("music", "music"),
                    ] {
                        if let Some(raw) = fields.get(xml_k) {
                            let resolved = source_path(raw, parent);
                            if !resolved.is_empty()
                                && !(ob_k == "cover" && entry.contains_key("cover"))
                            {
                                entry.insert(ob_k.to_owned(), Value::String(resolved));
                            }
                        }
                    }
                    if let Some(r_str) = fields.get("rating")
                        && let Ok(r) = r_str.parse::<f64>()
                        && r != 0.0
                        && r.is_finite()
                    {
                        // ES-DE's scale is 0..1 (rescaled to OpenBox's 0..5) or already
                        // 0..5; anything else -- a negative score, NaN, inf -- is dropped
                        // rather than written into the library as a non-JSON number.
                        let scaled = if r <= 1.0 { r * 5.0 } else { r };
                        if scaled > 0.0 && scaled <= 5.0 {
                            entry.insert("rating".into(), json!((scaled * 100.0).round() / 100.0));
                        }
                    }
                    let ident = if !source_id.is_empty() {
                        format!("esde:{source_id}")
                    } else {
                        format!("esde:path:{path}")
                    };
                    entry.insert("source_identity".into(), Value::String(ident.clone()));
                    entry.insert("source_identities".into(), json!([ident]));
                    games.push(Value::Object(entry));
                }
            }
            Ok(Event::Eof) => break,
            Err(err) => {
                return Err(ApiError::bad_request(format!(
                    "Could not parse ES-DE XML {label}: {err}"
                ))
                .with_code("ESDE_INVALID_SOURCE"));
            }
            _ => {}
        }
        buf.clear();
    }
    if !root_seen {
        return Err(ApiError::bad_request(format!(
            "Could not parse ES-DE XML {label}: empty document."
        ))
        .with_code("ESDE_INVALID_SOURCE"));
    }
    Ok(json!({
        "games": games,
        "skipped": skipped,
        "errors": errors,
        "source_digest": digest,
        "source_bytes": data.len(),
        "source_label": label,
    }))
}

pub fn parse_gamelist(path: &Path) -> Result<Value, ApiError> {
    let expanded = expand_user(path);
    let meta = fs::metadata(&expanded).map_err(|e| {
        ApiError::bad_request(format!(
            "Could not read ES-DE XML {}: {e}",
            expanded.display()
        ))
        .with_code("ESDE_INVALID_SOURCE")
    })?;
    if meta.len() as usize > MAX_XML_BYTES {
        return Err(ApiError::bad_request(format!(
            "ES-DE XML is too large ({} bytes; limit is {MAX_XML_BYTES} bytes).",
            meta.len()
        ))
        .with_code("ESDE_INVALID_SOURCE"));
    }
    // `st_size` is a hint, not a bound: a FIFO or a file that grows between the
    // stat and the read reports a small size and then reads forever.
    let data = read_bounded(&expanded).map_err(|e| {
        ApiError::bad_request(format!(
            "Could not read ES-DE XML {}: {e}",
            expanded.display()
        ))
        .with_code("ESDE_INVALID_SOURCE")
    })?;
    if data.len() > MAX_XML_BYTES {
        return Err(ApiError::bad_request(format!(
            "ES-DE XML is too large (limit is {MAX_XML_BYTES} bytes)."
        ))
        .with_code("ESDE_INVALID_SOURCE"));
    }
    parse_gamelist_bytes(&data, &expanded.to_string_lossy(), expanded.parent())
}

fn map_path(value: &str, options: &Value) -> String {
    let candidate = value.trim();
    let cand_text = path_text(candidate);
    let cand_key = path_key(candidate);
    let mut mappings: Vec<(String, String)> = Vec::new();
    match options.get("path_mappings") {
        Some(Value::Object(m)) => {
            for (k, v) in m {
                if let Some(d) = v.as_str() {
                    mappings.push((k.clone(), d.to_owned()));
                }
            }
        }
        Some(Value::Array(arr)) => {
            for item in arr {
                if let (Some(s), Some(d)) = (
                    item.get("source").and_then(Value::as_str),
                    item.get("destination").and_then(Value::as_str),
                ) {
                    mappings.push((s.to_owned(), d.to_owned()));
                }
            }
        }
        _ => {}
    }
    mappings.sort_by_key(|(s, _)| std::cmp::Reverse(s.len()));
    for (src, dst) in mappings {
        let src_norm = src.trim().replace('\\', "/");
        let src_trimmed = src_norm.trim_end_matches('/');
        let dst_norm = expand_user(Path::new(dst.trim()))
            .to_string_lossy()
            .replace('\\', "/")
            .trim_end_matches('/')
            .to_owned();
        if src_trimmed.is_empty() || dst_norm.is_empty() {
            continue;
        }
        let src_key = path_key(src_trimmed);
        if cand_key == src_key {
            return dst_norm;
        }
        if cand_key.starts_with(&format!("{src_key}/")) {
            // Slice the suffix from the original-case text, not the fold-case key:
            // `C:/Roms/SNES/Chrono Trigger.sfc` used to become
            // `/games/snes/chrono trigger.sfc`, which no case-sensitive filesystem has.
            // `path_key` folds ASCII only, so the offset is valid in `cand_text` too.
            let suffix = cand_text
                .get(src_key.len()..)
                .unwrap_or("")
                .trim_start_matches('/');
            return format!("{dst_norm}/{suffix}");
        }
    }
    candidate.to_owned()
}

fn overwrite_set(options: &Value) -> HashSet<String> {
    match options.get("overwrite_fields") {
        Some(Value::Bool(true)) => [
            "name",
            "path",
            "platform",
            "genre",
            "year",
            "developer",
            "publisher",
            "description",
            "cover",
            "clear_logo",
            "video_snap",
            "manual",
            "music",
            "rating",
            "favorite",
            "hidden",
        ]
        .iter()
        .map(|s| (*s).to_owned())
        .collect(),
        Some(Value::String(s)) => [s.clone()].into_iter().collect(),
        Some(Value::Array(arr)) => arr
            .iter()
            .filter_map(Value::as_str)
            .map(ToOwned::to_owned)
            .collect(),
        _ => HashSet::new(),
    }
}

fn is_empty_val(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) | Some(Value::Bool(false)) => true,
        Some(Value::String(s)) => s.is_empty(),
        Some(Value::Array(a)) => a.is_empty(),
        _ => false,
    }
}

fn imported_id(game: &Map<String, Value>) -> Option<&str> {
    game.get("esde_source_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|text| !text.is_empty())
}

/// Union of the stored identities on both sides, sorted and deduplicated.
///
/// The merge loop skips the identity fields entirely, so a game that matched by
/// path never learned it came from ES-DE. The next import after a path move then
/// had nothing to match and added a duplicate row.
fn merged_identities(
    target: Option<&Map<String, Value>>,
    imported: &Map<String, Value>,
) -> Vec<String> {
    let mut values: BTreeSet<String> = BTreeSet::new();
    for side in [target, Some(imported)].into_iter().flatten() {
        if let Some(list) = side.get("source_identities").and_then(Value::as_array) {
            for item in list {
                if let Some(text) = item.as_str() {
                    let trimmed = text.trim();
                    if !trimmed.is_empty() {
                        values.insert(trimmed.to_owned());
                    }
                }
            }
        }
        if let Some(primary) = side.get("source_identity").and_then(Value::as_str) {
            let trimmed = primary.trim();
            if !trimmed.is_empty() {
                values.insert(trimmed.to_owned());
            }
        }
    }
    values.into_iter().collect()
}

pub fn build_import_plan(parsed: &Value, state: &Value, options: &Value) -> Value {
    let existing_games = state
        .get("games")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let settings = state.get("settings").cloned().unwrap_or_else(|| json!({}));
    let source_games = parsed
        .get("games")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let source_digest = parsed
        .get("source_digest")
        .and_then(Value::as_str)
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| canonical_json_digest(&Value::Array(source_games.clone())));

    let mut by_ident: HashMap<String, usize> = HashMap::new();
    let mut by_path: HashMap<String, usize> = HashMap::new();
    for (idx, g) in existing_games.iter().enumerate() {
        if let Some(id) = g.get("source_identity").and_then(Value::as_str)
            && id.starts_with("esde:")
        {
            by_ident.insert(id.to_owned(), idx);
        }
        if let Some(p) = g.get("path").and_then(Value::as_str) {
            let pk = path_key(p);
            if !pk.is_empty() {
                by_path.insert(pk, idx);
            }
        }
    }

    let exclusions = options
        .get("import_exclusions")
        .and_then(Value::as_array)
        .or_else(|| options.get("exclusions").and_then(Value::as_array))
        .or_else(|| settings.get("import_exclusions").and_then(Value::as_array))
        .cloned()
        .unwrap_or_default();
    let overwrite = overwrite_set(options);
    let mut normalized = Vec::new();
    let mut operations = Vec::new();
    let mut seen_identities: HashSet<String> = HashSet::new();
    let mut added = 0usize;
    let mut merged = 0usize;
    let mut excluded_c = 0usize;
    let mut dup_c = 0usize;
    let mut skipped_c = 0usize;

    for row in &source_games {
        let mut game = row.as_object().cloned().unwrap_or_default();
        for f in [
            "path",
            "cover",
            "clear_logo",
            "video_snap",
            "manual",
            "music",
        ] {
            if let Some(s) = game.get(f).and_then(Value::as_str).map(ToOwned::to_owned) {
                game.insert(f.to_owned(), Value::String(map_path(&s, options)));
            }
        }
        game.insert("source".into(), Value::String("ES-DE".to_owned()));
        let esde_id = game
            .get("esde_source_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_owned();
        let path_val = game
            .get("path")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let ident = if !esde_id.is_empty() {
            format!("esde:{esde_id}")
        } else {
            format!("esde:path:{path_val}")
        };
        game.insert("source_identity".into(), Value::String(ident.clone()));
        game.insert("source_identities".into(), json!([ident]));
        let imported = Value::Object(game.clone());
        normalized.push(imported.clone());

        let is_excluded = exclusions.iter().any(|item| match item {
            Value::String(s) => {
                let t = s.trim();
                !t.is_empty() && (t == ident || (!esde_id.is_empty() && t == esde_id))
            }
            Value::Array(a) if a.len() >= 2 => {
                let s = a[0].as_str().unwrap_or("").trim().to_lowercase();
                let eid = a[1].as_str().unwrap_or("").trim();
                matches!(
                    s.as_str(),
                    "esde" | "es-de" | "esde_xml" | "esde_gamelist" | "esde_source"
                ) && !eid.is_empty()
                    && (eid == ident
                        || (!esde_id.is_empty() && eid == esde_id)
                        || path_key(eid) == path_key(&path_val))
            }
            Value::Object(m) => {
                let s = m
                    .get("source")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_lowercase();
                let eid = m
                    .get("external_id")
                    .or_else(|| m.get("esde_source_id"))
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                matches!(
                    s.as_str(),
                    "esde" | "es-de" | "esde_xml" | "esde_gamelist" | "esde_source"
                ) && !eid.is_empty()
                    && (eid == ident
                        || (!esde_id.is_empty() && eid == esde_id)
                        || path_key(eid) == path_key(&path_val))
            }
            _ => false,
        });
        if is_excluded {
            excluded_c += 1;
            operations.push(json!({
                "action": "exclude",
                "reason": "import_exclusion",
                "source_id": ident,
                "game": imported,
            }));
            continue;
        }
        if !seen_identities.insert(ident.clone()) {
            dup_c += 1;
            skipped_c += 1;
            operations.push(json!({
                "action": "skip",
                "reason": "duplicate_source",
                "source_id": ident,
                "game": imported,
            }));
            continue;
        }

        let tidx = by_ident
            .get(&ident)
            .or_else(|| by_path.get(&path_key(&path_val)))
            .copied();
        let Some(tidx) = tidx else {
            added += 1;
            operations.push(json!({
                "action": "add",
                "source_id": ident,
                "game": imported,
                "changes": imported,
            }));
            continue;
        };
        let target = &existing_games[tidx];
        let mut changes = Map::new();
        let mut review: BTreeSet<String> = BTreeSet::new();
        for (field, value) in &game {
            let explicit_flag =
                matches!(field.as_str(), "favorite" | "hidden") && value.is_boolean();
            if matches!(
                field.as_str(),
                "source" | "source_identity" | "source_identities" | "esde_source_id"
            ) || (!explicit_flag && is_empty_val(Some(value)))
            {
                continue;
            }
            // A flag the XML states as `false` has nothing to clear when the game
            // does not carry it.
            if explicit_flag && value == &Value::Bool(false) && is_empty_val(target.get(field)) {
                continue;
            }
            if target.get(field) == Some(value) {
                continue;
            }
            if !is_empty_val(target.get(field)) && !overwrite.contains(field) {
                review.insert(field.clone());
                continue;
            }
            changes.insert(field.clone(), value.clone());
        }
        let union = merged_identities(target.as_object(), &game);
        let mut stored: Vec<String> = target
            .get("source_identities")
            .and_then(Value::as_array)
            .map(|items| {
                items
                    .iter()
                    .filter_map(|item| item.as_str().map(|text| text.trim().to_owned()))
                    .collect()
            })
            .unwrap_or_default();
        stored.sort();
        if !union.is_empty() && union != stored {
            changes.insert("source_identities".into(), json!(union));
        }
        if let Some(esde_id) = imported_id(&game)
            && target.get("esde_source_id").and_then(Value::as_str) != Some(esde_id)
        {
            changes.insert("esde_source_id".into(), Value::String(esde_id.to_owned()));
        }
        // Keep a game's primary identity (steam:, heroic:, ...): only fill it in
        // when the merge target has none.
        if is_empty_val(target.get("source_identity"))
            && let Some(primary) = game.get("source_identity").cloned()
            && !is_empty_val(Some(&primary))
        {
            changes.insert("source_identity".into(), primary);
        }
        merged += 1;
        let target_id = target
            .get("game_id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(ToOwned::to_owned)
            .or_else(|| {
                target
                    .get("id")
                    .map(|v| v.to_string().trim_matches('"').to_owned())
            })
            .unwrap_or_default();
        operations.push(json!({
            "action": "merge",
            "source_id": ident,
            "target_game_id": target_id,
            "target_index": tidx,
            "game": imported,
            "changes": Value::Object(changes),
            "review_fields": review.into_iter().collect::<Vec<_>>(),
        }));
    }

    let base_digest = canonical_json_digest(&Value::Array(existing_games));
    let options_digest = canonical_json_digest(options);
    let exclusions_digest = canonical_json_digest(&Value::Array(exclusions));
    let state_revision = canonical_json_digest(&json!({
        "base_digest": base_digest,
        "exclusions_digest": exclusions_digest,
    }));
    let source_games_digest = canonical_json_digest(&Value::Array(source_games.clone()));
    let token = canonical_json_digest(&json!({
        "source_digest": source_digest,
        "source_games_digest": source_games_digest,
        "base_digest": base_digest,
        "options_digest": options_digest,
        "exclusions_digest": exclusions_digest,
    }));
    let total = source_games.len();
    let found = total.saturating_sub(excluded_c);
    json!({
        "schema_version": 1,
        "source": {
            "digest": source_digest,
            "bytes": parsed.get("source_bytes").and_then(Value::as_u64).unwrap_or(0),
            "label": parsed.get("source_label").and_then(Value::as_str).unwrap_or("<parsed>"),
        },
        "source_digest": source_digest,
        "source_games_digest": source_games_digest,
        "base_digest": base_digest,
        "options": options,
        "options_digest": options_digest,
        "exclusions_digest": exclusions_digest,
        "state_revision": state_revision,
        "preview_token": token,
        "counts": {
            "total_in_xml": total,
            "skipped_malformed": parsed.get("skipped").and_then(Value::as_u64).unwrap_or(0),
            "excluded": excluded_c,
            "duplicates": dup_c,
            "skipped": skipped_c,
            "added": added,
            "merged": merged,
            "found": found,
        },
        "operations": operations,
        "errors": parsed.get("errors").cloned().unwrap_or_else(|| json!([])),
        "normalized_games": normalized,
        "settings": settings,
    })
}

pub fn apply_compact_import_plan(
    parsed: &Value,
    state: &mut Value,
    preview_token: &str,
    source_digest: &str,
    state_revision: Option<&str>,
    options: &Value,
) -> Result<Value, ApiError> {
    if preview_token.trim().is_empty() || source_digest.trim().is_empty() {
        return Err(ApiError::bad_request(
            "preview_token and source_digest are required for compact ES-DE apply.",
        )
        .with_code("ESDE_INVALID_PLAN"));
    }
    if Some(source_digest) != parsed.get("source_digest").and_then(Value::as_str) {
        return Err(ApiError::conflict(
            "ES-DE gamelist changed since the preview; review it again.",
        )
        .with_code("ESDE_STALE_PLAN"));
    }
    let canonical = build_import_plan(parsed, state, options);
    if let Some(rev) = state_revision
        && Some(rev) != canonical.get("state_revision").and_then(Value::as_str)
    {
        return Err(ApiError::conflict(
            "OpenBox library or exclusions changed since the ES-DE preview; review it again.",
        )
        .with_code("ESDE_STALE_PLAN"));
    }
    if canonical.get("preview_token").and_then(Value::as_str) != Some(preview_token) {
        return Err(
            ApiError::conflict("ES-DE preview decisions changed; review them again.")
                .with_code("ESDE_STALE_PLAN"),
        );
    }
    apply_import_plan(
        &canonical,
        state,
        Some(preview_token),
        Some(source_digest),
        None,
        options,
    )
}

pub fn apply_import_plan(
    plan: &Value,
    state: &mut Value,
    preview_token: Option<&str>,
    source_digest: Option<&str>,
    source: Option<&Value>,
    options: &Value,
) -> Result<Value, ApiError> {
    let expected = plan
        .get("preview_token")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| {
            ApiError::bad_request("A valid ES-DE import plan is required.")
                .with_code("ESDE_INVALID_PLAN")
        })?
        .to_owned();
    let canonical = if let Some(src) = source {
        build_import_plan(src, state, options)
    } else {
        plan.clone()
    };
    if canonical.get("preview_token").and_then(Value::as_str) != Some(expected.as_str()) {
        return Err(
            ApiError::conflict("ES-DE preview decisions changed; review them again.")
                .with_code("ESDE_STALE_PLAN"),
        );
    }
    if let Some(pt) = preview_token
        && pt != expected
    {
        return Err(
            ApiError::conflict("ES-DE preview token is stale.").with_code("ESDE_STALE_PLAN")
        );
    }
    if let Some(sd) = source_digest
        && Some(sd) != canonical.get("source_digest").and_then(Value::as_str)
    {
        return Err(
            ApiError::conflict("ES-DE gamelist changed since the preview.")
                .with_code("ESDE_STALE_PLAN"),
        );
    }
    if source.is_none()
        && let Some(expected_excl) = canonical.get("exclusions_digest").and_then(Value::as_str)
    {
        // Without a source the plan cannot be rebuilt, so the one input that can
        // still have moved -- the library's import exclusions -- is checked here.
        // Otherwise a game the user excluded after the preview was imported anyway.
        let settings = state.get("settings").cloned().unwrap_or_else(|| json!({}));
        let plan_options = canonical
            .get("options")
            .cloned()
            .unwrap_or_else(|| json!({}));
        let current_exclusions = plan_options
            .get("import_exclusions")
            .and_then(Value::as_array)
            .or_else(|| plan_options.get("exclusions").and_then(Value::as_array))
            .or_else(|| options.get("import_exclusions").and_then(Value::as_array))
            .or_else(|| options.get("exclusions").and_then(Value::as_array))
            .or_else(|| settings.get("import_exclusions").and_then(Value::as_array))
            .cloned()
            .unwrap_or_default();
        if canonical_json_digest(&Value::Array(current_exclusions)) != expected_excl {
            return Err(ApiError::conflict(
                "OpenBox import exclusions changed since the ES-DE preview; review it again.",
            )
            .with_code("ESDE_STALE_PLAN"));
        }
    }
    let current_games = state
        .get("games")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let cur_digest = canonical_json_digest(&Value::Array(current_games.clone()));
    if Some(cur_digest.as_str()) != canonical.get("base_digest").and_then(Value::as_str) {
        return Err(
            ApiError::conflict("OpenBox library changed since the ES-DE preview.")
                .with_code("ESDE_STALE_PLAN"),
        );
    }
    let mut result_games = current_games;
    let mut added = 0usize;
    let mut merged = 0usize;
    let mut skipped = 0usize;
    let mut excluded = 0usize;
    for op in canonical
        .get("operations")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
    {
        match op.get("action").and_then(Value::as_str) {
            Some("add") => {
                if let Some(g) = op.get("game") {
                    result_games.push(g.clone());
                    added += 1;
                }
            }
            Some("merge") => {
                let target_id = op
                    .get("target_game_id")
                    .and_then(Value::as_str)
                    .unwrap_or("");
                let source_id = op.get("source_id").and_then(Value::as_str).unwrap_or("");
                // One pass per identity: checking both in the same loop let an
                // earlier game that merely matched ``source_id`` win over the
                // explicitly targeted ``target_game_id``. A targeted game that is
                // gone is a stale plan, never a licence to merge elsewhere.
                let pos = if !target_id.is_empty() {
                    result_games.iter().position(|g| {
                        g.get("game_id").and_then(Value::as_str) == Some(target_id)
                            || g.get("id")
                                .map(|v| v.to_string().trim_matches('"').to_owned())
                                .as_deref()
                                == Some(target_id)
                    })
                } else if !source_id.is_empty() {
                    result_games.iter().position(|g| {
                        g.get("source_identity").and_then(Value::as_str) == Some(source_id)
                    })
                } else {
                    op.get("target_index")
                        .and_then(Value::as_u64)
                        .map(|i| i as usize)
                        .filter(|&i| i < result_games.len())
                };
                let Some(idx) = pos else {
                    return Err(ApiError::conflict(
                        "An ES-DE merge target changed since the preview.",
                    )
                    .with_code("ESDE_STALE_PLAN"));
                };
                if let (Some(target), Some(ch)) = (
                    result_games[idx].as_object_mut(),
                    op.get("changes").and_then(Value::as_object),
                ) {
                    for (k, v) in ch {
                        target.insert(k.clone(), v.clone());
                    }
                }
                merged += 1;
            }
            Some("exclude") => excluded += 1,
            Some("skip") => skipped += 1,
            _ => {}
        }
    }
    let found = canonical
        .get("counts")
        .and_then(|c| c.get("found"))
        .and_then(Value::as_u64)
        .unwrap_or(0);
    let counts = json!({
        "added": added,
        "merged": merged,
        "skipped": skipped,
        "excluded": excluded,
        "found": found,
    });
    if let Some(obj) = state.as_object_mut() {
        obj.insert("games".into(), Value::Array(result_games));
        obj.insert("import_counts".into(), counts.clone());
    }
    Ok(counts)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// A minimal gamelist row, for the planner tests below.
    fn parsed_row(id: &str, path: &str) -> Value {
        json!({
            "games": [{
                "name": "Quake",
                "path": path,
                "esde_source_id": id,
                "source": "ES-DE",
                "source_identity": format!("esde:{id}"),
                "source_identities": [format!("esde:{id}")],
            }],
            "skipped": 0,
            "errors": [],
        })
    }

    #[test]
    fn merge_carries_the_esde_identity_without_dropping_existing_ones() {
        // PP-154: the merge loop skipped the identity fields, so a game matched by
        // path never learned its `esde:` identity and the next import duplicated it.
        let state = json!({"games": [{
            "game_id": "g1",
            "name": "Quake",
            "path": "/roms/quake.zip",
            "source_identity": "steam:2200",
            "source_identities": ["steam:2200"],
        }], "settings": {}});
        let plan = build_import_plan(&parsed_row("q1", "/roms/quake.zip"), &state, &json!({}));
        let op = plan["operations"]
            .as_array()
            .unwrap()
            .iter()
            .find(|o| o["action"] == "merge")
            .expect("a merge operation");
        assert_eq!(op["changes"]["esde_source_id"], json!("q1"));
        assert_eq!(
            op["changes"]["source_identities"],
            json!(["esde:q1", "steam:2200"])
        );
        // The primary identity belongs to the store the game came from.
        assert!(op["changes"].get("source_identity").is_none());
    }

    #[test]
    fn explicit_false_flag_clears_when_overwritable() {
        // PP-156: `<favorite>false</favorite>` was dropped by the empty-value
        // filter, so `overwrite_fields=["favorite"]` could never clear a flag.
        let mut parsed = parsed_row("q1", "/roms/quake.zip");
        parsed["games"][0]["favorite"] = json!(false);
        let state = json!({"games": [{
            "game_id": "g1",
            "name": "Quake",
            "path": "/roms/quake.zip",
            "favorite": true,
        }], "settings": {}});
        let plan = build_import_plan(&parsed, &state, &json!({"overwrite_fields": ["favorite"]}));
        let op = plan["operations"]
            .as_array()
            .unwrap()
            .iter()
            .find(|o| o["action"] == "merge")
            .expect("a merge operation");
        assert_eq!(op["changes"]["favorite"], json!(false));
    }

    #[test]
    fn windows_prefix_never_slices_inside_a_multibyte_character() {
        // Each of these used to panic with `byte index 3 is not a char boundary`.
        for raw in ["a日本語.sfc", "e—dash.iso", "m🎮.rom", "aé.sfc"] {
            assert!(!windows_prefix(raw), "{raw} has no Windows prefix");
        }
        assert!(windows_prefix("C:/Roms/日本語"));
        assert!(windows_prefix("c:/Roms"));
        assert!(windows_prefix("//server/share"));
        assert!(!windows_prefix("/roms/日本語"));
        assert!(!windows_prefix("C:"));
        assert!(!windows_prefix(""));
    }

    #[test]
    fn path_key_keeps_non_ascii_paths_intact() {
        // On Windows the rooted path gains a drive prefix and folds to lower case.
        #[cfg(not(windows))]
        assert!(path_key("/roms/日本語/Pokémon.sfc").ends_with("/roms/日本語/Pokémon.sfc"));
        #[cfg(windows)]
        assert!(path_key("/roms/日本語/Pokémon.sfc").ends_with("/roms/日本語/pokémon.sfc"));
        assert!(path_key("a日本語.sfc").ends_with("a日本語.sfc"));
        assert!(
            path_key("C:/Roms/Pokémon/日本.sfc")
                .to_lowercase()
                .ends_with("c:/roms/pokémon/日本.sfc")
        );
    }

    #[test]
    fn map_path_keeps_the_original_case_of_a_windows_path_suffix() {
        // RH-145: the suffix was sliced from the lower-cased comparison key, so
        // `D:/Roms/SNES/Chrono Trigger.sfc` became `/games/snes/chrono trigger.sfc` and
        // no case-sensitive filesystem had it.
        let opts = json!({"path_mappings": {"D:/Roms": "/games"}});
        assert_eq!(
            map_path("D:/Roms/SNES/Chrono Trigger.sfc", &opts),
            "/games/SNES/Chrono Trigger.sfc"
        );
        // Case-insensitive *matching* only applies while the path still looks like a
        // Windows path after normalization; on a POSIX host `resolve_non_strict` anchors
        // `d:/roms` under the working directory, so the drive prefix is gone before the
        // mapping is applied. That behaviour is Windows-only by construction.
        #[cfg(windows)]
        {
            assert_eq!(
                map_path("d:/roms/SNES/Chrono Trigger.sfc", &opts),
                "/games/SNES/Chrono Trigger.sfc"
            );
            assert_eq!(
                map_path("D:/ROMS/SNES/Chrono Trigger.sfc", &opts),
                "/games/SNES/Chrono Trigger.sfc"
            );
        }
    }

    #[test]
    fn map_path_strips_non_ascii_roots_without_panicking() {
        let opts = json!({"path_mappings": {"C:/Roms/日本語": "/games"}});
        assert_eq!(
            map_path("C:/Roms/日本語/ゲーム.sfc", &opts),
            "/games/ゲーム.sfc"
        );
        assert_eq!(map_path("C:/Roms/日本語", &opts), "/games");
    }

    #[test]
    fn gamelist_with_non_ascii_paths_plans_without_panicking() {
        let xml = r#"<gameList>
          <game>
            <id>rh09</id>
            <path>a日本語.sfc</path>
            <name>日本語ゲーム</name>
            <system>SNES</system>
          </game>
        </gameList>"#;
        let parsed = parse_gamelist_bytes(xml.as_bytes(), "<mem>", None).unwrap();
        let plan = build_import_plan(
            &parsed,
            &json!({"games": [], "settings": {}}),
            &json!({"path_mappings": {"D:/Roms": "/games"}}),
        );
        assert_eq!(plan["counts"]["added"], json!(1));
        assert_eq!(plan["normalized_games"][0]["path"], json!("a日本語.sfc"));
    }
}
