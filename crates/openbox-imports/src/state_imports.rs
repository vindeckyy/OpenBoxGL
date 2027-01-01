//! Import consolidation, folder scan transactions, storefront scan status,
//! explorer facets, filter rule normalization, launcher menu, and integration tokens
//! (`pkg/state/imports.py`, `parity_filter_presets.py` subset, `parity_integration_tokens.py`).

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};

use openbox_core::ApiError;
use openbox_emulators::load_adapters;
use openbox_emulators::tokens::build_launch_args;
use openbox_io::atomic_write_text;
use openbox_platform::{expand_user, join_command, which};
use openbox_runtime::AppState;
use serde_json::{Map, Value, json};

use crate::exclusions::filter_imported;
use crate::folder_import::{
    FolderImportProgress, import_multi_platform_with_options, import_with_emulator_choice,
    recommend_emulators,
};
use crate::identity::{cross_source_identity, source_family, source_identities};
use crate::importers::{heroic_bases, steam_roots};
use crate::storefront::{catalog_entries_to_games, storefront_catalog};

pub const STOREFRONT_SOURCES: &[&str] = &["steam", "heroic", "lutris", "gameyfin"];
pub const INTEGRATION_PROVIDERS: &[&str] = &[
    "igdb",
    "screenscraper",
    "steamgriddb",
    "gameyfin",
    "retroachievements",
];
pub const MAX_TOKEN_LENGTH: usize = 4096;

pub fn validate_provider(provider: &str) -> Result<String, ApiError> {
    let val = provider.trim().to_lowercase();
    if !INTEGRATION_PROVIDERS.contains(&val.as_str()) {
        return Err(ApiError::bad_request("Unknown integration provider."));
    }
    Ok(val)
}

pub fn validate_token(token: &str) -> Result<String, ApiError> {
    let val = token.trim();
    if val.is_empty() || val.len() > MAX_TOKEN_LENGTH || val.bytes().any(|b| b < 0x20 || b == 0x7f)
    {
        return Err(ApiError::bad_request("Integration token is invalid."));
    }
    Ok(val.to_owned())
}

pub fn clean_tokens(value: Option<&Value>) -> Result<Map<String, Value>, ApiError> {
    let Some(v) = value else {
        return Ok(Map::new());
    };
    if v.is_null() {
        return Ok(Map::new());
    }
    let Some(obj) = v.as_object() else {
        return Err(ApiError::bad_request(
            "Integration tokens must be an object.",
        ));
    };
    let mut clean = Map::new();
    for (prov, tok) in obj {
        if let (Ok(k), Ok(t)) = (
            validate_provider(prov),
            validate_token(tok.as_str().unwrap_or("")),
        ) {
            clean.insert(k, Value::String(t));
        }
    }
    Ok(clean)
}

pub fn masked_tokens(tokens: &Map<String, Value>) -> Map<String, Value> {
    let mut masked = Map::new();
    for (provider, val) in tokens {
        let tok = val.as_str().unwrap_or("");
        let display = if tok.chars().count() > 8 {
            let head: String = tok.chars().take(4).collect();
            let tail: String = tok
                .chars()
                .rev()
                .take(2)
                .collect::<String>()
                .chars()
                .rev()
                .collect();
            format!("{head}…{tail}")
        } else {
            "••••".to_owned()
        };
        masked.insert(provider.clone(), Value::String(display));
    }
    masked
}

pub fn public_tokens(tokens: &Map<String, Value>) -> Map<String, Value> {
    let mut out = Map::new();
    for &p in INTEGRATION_PROVIDERS {
        let present = tokens
            .get(p)
            .and_then(Value::as_str)
            .is_some_and(|s| !s.is_empty());
        out.insert(p.to_owned(), Value::Bool(present));
    }
    out
}

fn launcher_label(game: &Value) -> String {
    let sp = |k: &str| {
        game.get(k)
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_owned()
    };
    if !sp("steam_app_id").is_empty() {
        return "Steam".to_owned();
    }
    if !sp("heroic_app_id").is_empty() {
        let src = {
            let hs = sp("heroic_source");
            if !hs.is_empty() { hs } else { sp("source") }
        };
        return if src.is_empty() {
            "Heroic".to_owned()
        } else {
            format!("Heroic ({src})")
        };
    }
    for (k, lbl) in [
        ("lutris_id", "Lutris"),
        ("gameyfin_id", "Gameyfin"),
        ("faugus_id", "Faugus"),
        ("gog_id", "GOG"),
        ("ea_id", "EA app"),
        ("ubisoft_id", "Ubisoft Connect"),
    ] {
        if !sp(k).is_empty() {
            return lbl.to_owned();
        }
    }
    let src = sp("source");
    if src.is_empty() {
        "Imported".to_owned()
    } else {
        src
    }
}

fn application_for_game(game: &Value, data_dir: &Path) -> Option<Value> {
    let path = game
        .get("path")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if path.is_empty() {
        return None;
    }
    let launch = game
        .get("launch")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let command = if launch.is_empty() {
        String::new()
    } else {
        let argv = build_launch_args(launch, game, None, &data_dir.to_string_lossy(), "");
        join_command(&argv)
    };
    Some(json!({
        "name": format!("Launch with {}", launcher_label(game)),
        "path": path,
        "command": command,
    }))
}

pub fn merge_imported_game(
    target: &mut Value,
    source: &Value,
    add_launcher: bool,
    data_dir: &Path,
) {
    let mut source_ids: BTreeSet<String> = source_identities(target).into_iter().collect();
    source_ids.extend(source_identities(source));
    let Some(t) = target.as_object_mut() else {
        return;
    };
    if add_launcher && let Some(app) = application_for_game(source, data_dir) {
        let key = (
            app.get("path")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
            app.get("command")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
        );
        let apps = t
            .entry("applications".to_owned())
            .or_insert_with(|| Value::Array(Vec::new()));
        if let Some(arr) = apps.as_array_mut() {
            let exists = arr.iter().any(|e| {
                e.get("path").and_then(Value::as_str).unwrap_or("") == key.0
                    && e.get("command").and_then(Value::as_str).unwrap_or("") == key.1
            });
            if !exists {
                arr.push(app);
            }
        }
    }
    if !source_ids.is_empty() {
        t.insert(
            "source_identities".into(),
            Value::Array(source_ids.into_iter().map(Value::String).collect()),
        );
    }
    if source
        .get("heroic_app_id")
        .and_then(Value::as_str)
        .is_some_and(|s| !s.is_empty())
        && let Some(src) = source
            .get("source")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        && t.get("heroic_source")
            .and_then(Value::as_str)
            .is_none_or(str::is_empty)
    {
        t.insert("heroic_source".into(), Value::String(src.to_owned()));
    }
    for field in [
        "steam_app_id",
        "heroic_app_id",
        "lutris_id",
        "gameyfin_id",
        "gameyfin_provider",
        "faugus_id",
        "gog_id",
        "ea_id",
        "ubisoft_id",
        "install_dir",
        "cover",
        "background",
        "clear_logo",
        "fanart",
        "banner",
        "icon",
    ] {
        if let Some(sv) = source.get(field)
            && !sv.is_null()
            && sv.as_str() != Some("")
            && t.get(field)
                .is_none_or(|v| v.is_null() || v.as_str() == Some(""))
        {
            t.insert(field.to_owned(), sv.clone());
        }
    }
    for flag in ["owned", "store_catalog"] {
        if let Some(sv) = source.get(flag)
            && !sv.is_null()
        {
            t.insert(flag.to_owned(), sv.clone());
        }
    }
    if source.get("store_installed") == Some(&Value::Bool(false))
        && t.get("store_installed").is_none()
    {
        t.insert("store_installed".into(), Value::Bool(false));
    }
    if let Some(sname) = source.get("name").and_then(Value::as_str).map(str::trim)
        && !sname.is_empty()
        && t.get("name").and_then(Value::as_str) != Some(sname)
    {
        let mut alt: Vec<String> = t
            .get("alternate_names")
            .and_then(Value::as_array)
            .map(|a| {
                a.iter()
                    .filter_map(Value::as_str)
                    .map(ToOwned::to_owned)
                    .collect()
            })
            .unwrap_or_default();
        if !alt.iter().any(|x| x == sname) && alt.len() < 20 {
            alt.push(sname.to_owned());
            t.insert(
                "alternate_names".into(),
                Value::Array(alt.into_iter().map(Value::String).collect()),
            );
        }
    }
    if source.get("store_installed") == Some(&Value::Bool(true))
        && t.get("store_installed") != Some(&Value::Bool(true))
    {
        for field in ["path", "launch", "platform", "install_dir"] {
            if let Some(sv) = source.get(field)
                && sv.as_str().is_some_and(|s| !s.is_empty())
            {
                t.insert(field.to_owned(), sv.clone());
            }
        }
        t.insert("store_installed".into(), Value::Bool(true));
    }
}

pub fn consolidate_existing_games(games: &mut Vec<Value>, data_dir: &Path) -> Vec<String> {
    let mut exact: HashMap<String, usize> = HashMap::new();
    let mut cross: HashMap<String, usize> = HashMap::new();
    let mut kept: Vec<Value> = Vec::new();
    let mut removed: Vec<String> = Vec::new();
    for game in games.drain(..) {
        let source_keys = source_identities(&game);
        let exact_target = source_keys.iter().find_map(|k| exact.get(k).copied());
        let title_ident = cross_source_identity(&game);
        let cross_target = if exact_target.is_none() {
            title_ident.as_ref().and_then(|ti| {
                let &idx = cross.get(ti)?;
                if source_family(&kept[idx]) != source_family(&game) {
                    Some(idx)
                } else {
                    None
                }
            })
        } else {
            None
        };
        if let Some(tidx) = exact_target.or(cross_target) {
            merge_imported_game(&mut kept[tidx], &game, exact_target.is_none(), data_dir);
            removed.push(
                game.get("name")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned(),
            );
            for k in source_identities(&kept[tidx]) {
                exact.entry(k).or_insert(tidx);
            }
            if let Some(ti) = cross_source_identity(&kept[tidx]) {
                cross.entry(ti).or_insert(tidx);
            }
        } else {
            let idx = kept.len();
            for k in source_keys {
                exact.entry(k).or_insert(idx);
            }
            if let Some(ti) = title_ident {
                cross.entry(ti).or_insert(idx);
            }
            kept.push(game);
        }
    }
    *games = kept;
    removed
}

#[derive(Debug, Clone, Default)]
pub struct FolderImportResult {
    pub added: usize,
    pub found: usize,
    pub skipped: usize,
    pub relinked: usize,
    pub recommendations: crate::folder_import::RecommendationsMap,
    pub relinked_items: Vec<Value>,
    pub pending_relinks: Vec<Value>,
    pub ambiguous_relinks: Vec<Value>,
}

impl FolderImportResult {
    pub fn to_json(&self) -> Value {
        json!({
            "added": self.added,
            "found": self.found,
            "skipped": self.skipped,
            "relinked": self.relinked,
            "recommendations": self.recommendations,
            "relinked_items": self.relinked_items,
            "pending_relinks": self.pending_relinks,
            "ambiguous_relinks": self.ambiguous_relinks,
        })
    }
}

/// Callback receiving live progress patches during folder imports.
pub type ImportProgressCallback<'a> = &'a (dyn Fn(&Value) + Send + Sync);

fn progress_now_iso() -> String {
    jiff::Timestamp::now().to_string()
}

/// Normalize a `relink_moved_on_import` value to `"auto"`, `"ask"`, or `"off"`.
pub fn normalize_relink_mode(raw: Option<&str>) -> &'static str {
    match raw.map(|s| s.trim().to_ascii_lowercase()).as_deref() {
        Some("ask") => "ask",
        Some("off") => "off",
        _ => "auto",
    }
}

fn relink_mode_from_state(state: &Value, override_mode: Option<&str>) -> &'static str {
    if override_mode.is_some() {
        return normalize_relink_mode(override_mode);
    }
    let stored = state
        .get("settings")
        .and_then(|s| s.get("relink_moved_on_import"))
        .and_then(Value::as_str);
    normalize_relink_mode(stored)
}

fn has_uri_scheme(raw: &str) -> bool {
    let lower = raw.trim().to_ascii_lowercase();
    lower.contains("://")
}

fn normalize_local_path(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    if has_uri_scheme(trimmed) {
        return trimmed.to_owned();
    }
    let expanded = expand_user(Path::new(trimmed));
    let resolved = fs::canonicalize(&expanded).unwrap_or(expanded);
    let mut s = resolved.to_string_lossy().into_owned();
    while s.len() > 1 && (s.ends_with('/') || s.ends_with('\\')) {
        s.pop();
    }
    s
}

fn basename_casefolded(raw: &str) -> String {
    let trimmed = raw.trim().trim_end_matches(['/', '\\']);
    let base = trimmed.rsplit(['/', '\\']).next().unwrap_or(trimmed);
    base.to_lowercase()
}

fn is_generic_platform(lower_plat: &str) -> bool {
    lower_plat.is_empty() || lower_plat == "disc image" || lower_plat == "arcade"
}

fn is_generic_filename(lower_name: &str) -> bool {
    matches!(
        lower_name,
        "eboot.bin"
            | "default.xex"
            | "boot.bin"
            | "game.iso"
            | "game.bin"
            | "game.cue"
            | "game.chd"
            | "rom.bin"
            | "disc1.iso"
            | "disc 1.iso"
            | "disk1.iso"
            | "disk 1.iso"
            | "index.html"
            | "main.exe"
            | "setup.exe"
            | "data.bin"
    )
}

fn game_title(game: &Value) -> String {
    game.get("name")
        .or_else(|| game.get("title"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned()
}

fn game_id_str(game: &Value) -> String {
    match game.get("game_id") {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Number(n)) => n.to_string(),
        _ => match game.get("id") {
            Some(Value::String(s)) => s.clone(),
            Some(Value::Number(n)) => n.to_string(),
            _ => String::new(),
        },
    }
}

fn game_public_id(game: &Value) -> Value {
    game.get("id")
        .filter(|v| !v.is_null())
        .cloned()
        .or_else(|| game.get("game_id").filter(|v| !v.is_null()).cloned())
        .unwrap_or_else(|| Value::String(String::new()))
}

#[derive(Clone)]
struct MissingGameEntry {
    index: usize,
    id: Value,
    game_id: String,
    title: String,
    old_path: String,
    platform: String,
}

struct PendingRelinkUpdate {
    index: usize,
    new_path: String,
    new_platform: Option<String>,
    archive_member: Option<Value>,
    extract_archive: Option<Value>,
}

static IMPORT_PROGRESS_STORE: OnceLock<Mutex<HashMap<PathBuf, Value>>> = OnceLock::new();

fn progress_store() -> &'static Mutex<HashMap<PathBuf, Value>> {
    IMPORT_PROGRESS_STORE.get_or_init(|| Mutex::new(HashMap::new()))
}

fn progress_key(data_dir: &Path) -> PathBuf {
    fs::canonicalize(data_dir).unwrap_or_else(|_| data_dir.to_path_buf())
}

pub fn empty_import_progress() -> Value {
    json!({
        "type": "import.scan",
        "active": false,
        "job_id": "",
        "mode": "",
        "state": "idle",
        "phase": "done",
        "source_path": "",
        "current_path": "",
        "current_title": "",
        "current": 0,
        "total": 0,
        "added": 0,
        "relinked": 0,
        "skipped": 0,
        "ambiguous": 0,
        "errors": 0,
        "sources": [],
        "relinked_items": [],
        "pending_relinks": [],
        "ambiguous_relinks": [],
        "updated_at": progress_now_iso(),
    })
}

pub fn get_import_progress(data_dir: &Path) -> Value {
    let key = progress_key(data_dir);
    let guard = progress_store().lock().unwrap_or_else(|e| e.into_inner());
    guard
        .get(&key)
        .cloned()
        .unwrap_or_else(empty_import_progress)
}

pub fn set_import_progress(data_dir: &Path, mut snapshot: Value) -> Value {
    if let Some(obj) = snapshot.as_object_mut() {
        obj.entry("type".to_owned())
            .or_insert_with(|| json!("import.scan"));
        obj.insert("updated_at".into(), Value::String(progress_now_iso()));
    }
    let key = progress_key(data_dir);
    let mut guard = progress_store().lock().unwrap_or_else(|e| e.into_inner());
    guard.insert(key, snapshot.clone());
    snapshot
}

/// Insert an initial `queued` snapshot only if no newer snapshot for `job_id` exists yet.
pub fn init_import_progress_if_new(data_dir: &Path, mut snapshot: Value) -> Option<Value> {
    let job_id = snapshot
        .get("job_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    if let Some(obj) = snapshot.as_object_mut() {
        obj.entry("type".to_owned())
            .or_insert_with(|| json!("import.scan"));
        obj.insert("updated_at".into(), Value::String(progress_now_iso()));
    }
    let key = progress_key(data_dir);
    let mut guard = progress_store().lock().unwrap_or_else(|e| e.into_inner());
    if !job_id.is_empty()
        && guard
            .get(&key)
            .and_then(|v| v.get("job_id"))
            .and_then(Value::as_str)
            == Some(job_id.as_str())
    {
        return None;
    }
    guard.insert(key, snapshot.clone());
    Some(snapshot)
}

pub fn update_import_progress(data_dir: &Path, patch: &Map<String, Value>) -> Value {
    let key = progress_key(data_dir);
    let mut guard = progress_store().lock().unwrap_or_else(|e| e.into_inner());
    let entry = guard.entry(key).or_insert_with(empty_import_progress);
    if let Some(obj) = entry.as_object_mut() {
        for (k, v) in patch {
            obj.insert(k.clone(), v.clone());
        }
        obj.insert("updated_at".into(), Value::String(progress_now_iso()));
    }
    entry.clone()
}

pub fn remove_resolved_relinks_from_progress(
    data_dir: &Path,
    resolved_game_ids: &HashSet<String>,
    resolved_new_paths: &HashSet<String>,
) {
    if resolved_game_ids.is_empty() && resolved_new_paths.is_empty() {
        return;
    }
    let key = progress_key(data_dir);
    let mut guard = progress_store().lock().unwrap_or_else(|e| e.into_inner());
    let Some(obj) = guard.get_mut(&key).and_then(Value::as_object_mut) else {
        return;
    };
    if let Some(pending) = obj.get_mut("pending_relinks").and_then(Value::as_array_mut) {
        pending.retain(|item| {
            let gid = item.get("game_id").and_then(Value::as_str).unwrap_or("");
            let np = item.get("new_path").and_then(Value::as_str).unwrap_or("");
            !(resolved_game_ids.contains(gid) || resolved_new_paths.contains(np))
        });
    }
    if let Some(amb) = obj
        .get_mut("ambiguous_relinks")
        .and_then(Value::as_array_mut)
    {
        amb.retain(|item| {
            let np = item.get("new_path").and_then(Value::as_str).unwrap_or("");
            if resolved_new_paths.contains(np) {
                return false;
            }
            if let Some(matches) = item.get("matches").and_then(Value::as_array)
                && matches.iter().any(|m| {
                    let gid = m.get("game_id").and_then(Value::as_str).unwrap_or("");
                    resolved_game_ids.contains(gid)
                })
            {
                return false;
            }
            true
        });
    }
    obj.insert("updated_at".into(), Value::String(progress_now_iso()));
}

/// Collect unique existing directories from `settings.watch_folders` and
/// `settings.emulator_scan_configs[*].folder`.
pub fn collect_import_sources(state: &Value) -> Vec<String> {
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    let settings = state.get("settings");
    let mut push_dir = |raw: &str| {
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            return;
        }
        let expanded = expand_user(Path::new(trimmed));
        if !expanded.is_dir() {
            return;
        }
        let norm = normalize_local_path(trimmed);
        if seen.insert(norm) {
            out.push(trimmed.to_owned());
        }
    };
    if let Some(folders) = settings
        .and_then(|s| s.get("watch_folders"))
        .and_then(Value::as_array)
    {
        for v in folders {
            if let Some(s) = v.as_str() {
                push_dir(s);
            }
        }
    }
    if let Some(configs) = settings
        .and_then(|s| s.get("emulator_scan_configs"))
        .and_then(Value::as_array)
    {
        for cfg in configs {
            if let Some(s) = cfg.get("folder").and_then(Value::as_str) {
                push_dir(s);
            }
        }
    }
    out
}

/// Apply user-selected manual relinks from `POST /api/v2/import/relink`.
pub fn apply_relink_selections(app: &AppState, selections: &[Value]) -> Result<Value, ApiError> {
    let mut relinked = 0usize;
    let mut skipped = 0usize;
    let mut results = Vec::new();
    let mut resolved_ids = HashSet::new();
    let mut resolved_paths = HashSet::new();

    app.transact_state(|state| {
        let Some(Value::Array(games)) = state.get_mut("games") else {
            return Ok(());
        };
        let mut path_owners: HashMap<String, usize> = HashMap::new();
        for (idx, g) in games.iter().enumerate() {
            if let Some(p) = g.get("path").and_then(Value::as_str) {
                let norm = normalize_local_path(p);
                if !norm.is_empty() {
                    path_owners.insert(norm, idx);
                }
            }
        }
        for sel in selections {
            let gid = sel
                .get("game_id")
                .map(|v| match v {
                    Value::String(s) => s.trim().to_owned(),
                    Value::Number(n) => n.to_string(),
                    _ => String::new(),
                })
                .unwrap_or_default();
            let new_path = sel
                .get("new_path")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_owned();
            let new_platform = sel
                .get("platform")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(ToOwned::to_owned);
            if gid.is_empty() || new_path.is_empty() {
                skipped += 1;
                results.push(json!({
                    "game_id": gid,
                    "new_path": new_path,
                    "ok": false,
                    "reason": "invalid_selection",
                }));
                continue;
            }
            let expanded = expand_user(Path::new(&new_path));
            if !expanded.exists() {
                skipped += 1;
                results.push(json!({
                    "game_id": gid,
                    "new_path": new_path,
                    "ok": false,
                    "reason": "missing_target",
                }));
                continue;
            }
            let Some(idx) = games.iter().position(|g| game_id_str(g) == gid) else {
                skipped += 1;
                results.push(json!({
                    "game_id": gid,
                    "new_path": new_path,
                    "ok": false,
                    "reason": "game_not_found",
                }));
                continue;
            };
            let norm_new = normalize_local_path(&new_path);
            if let Some(&owner) = path_owners.get(&norm_new)
                && owner != idx
            {
                skipped += 1;
                results.push(json!({
                    "game_id": gid,
                    "new_path": new_path,
                    "ok": false,
                    "reason": "path_already_owned",
                }));
                continue;
            }
            let old_path = games[idx]
                .get("path")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            let old_norm = normalize_local_path(&old_path);
            if !old_norm.is_empty() {
                path_owners.remove(&old_norm);
            }
            if let Some(obj) = games[idx].as_object_mut() {
                obj.insert("path".into(), Value::String(new_path.clone()));
                if let Some(plat) = new_platform {
                    let old_plat = obj
                        .get("platform")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim()
                        .to_ascii_lowercase();
                    if old_plat.is_empty() || old_plat == "disc image" {
                        obj.insert("platform".into(), Value::String(plat));
                    }
                }
            }
            path_owners.insert(norm_new, idx);
            relinked += 1;
            resolved_ids.insert(gid.clone());
            resolved_paths.insert(new_path.clone());
            results.push(json!({
                "game_id": gid,
                "old_path": old_path,
                "new_path": new_path,
                "ok": true,
            }));
        }
        Ok(())
    })
    .map_err(|e| ApiError::bad_request(e.to_string()))?;

    remove_resolved_relinks_from_progress(&app.data_dir, &resolved_ids, &resolved_paths);
    Ok(json!({
        "ok": true,
        "relinked": relinked,
        "skipped": skipped,
        "results": results,
    }))
}

pub fn import_folder_path_detailed(
    app: &AppState,
    folder: &str,
    recommend: bool,
    chosen_emulators: Option<&Map<String, Value>>,
    relink_mode: Option<&str>,
    inspect_archives: Option<bool>,
    progress_cb: Option<ImportProgressCallback<'_>>,
) -> Result<FolderImportResult, ApiError> {
    let expanded = expand_user(Path::new(folder));
    if !expanded.is_dir() {
        return Err(ApiError::bad_request(format!(
            "Folder does not exist: {}",
            expanded.display()
        )));
    }
    if let Some(cb) = progress_cb {
        cb(&json!({
            "phase": "scanning",
            "source_path": folder,
            "current_path": folder,
            "current_title": basename_casefolded(folder),
            "current": 0,
            "total": 0,
        }));
    }
    let adapters = load_adapters(&app.root_dir, Some(&app.data_dir));
    let (candidates, mut recommendations) = if let Some(chosen) = chosen_emulators
        && !chosen.is_empty()
    {
        import_with_emulator_choice(folder, &adapters, chosen, &app.data_dir)?
    } else {
        let eff_inspect_archives = match inspect_archives {
            Some(v) => v,
            None => app
                .load_state_view()
                .ok()
                .and_then(|st| {
                    st.get("settings")
                        .and_then(|s| s.get("inspect_archives_on_import"))
                        .and_then(Value::as_bool)
                })
                .unwrap_or(true),
        };
        let scan_cb = |ev: FolderImportProgress| {
            if let Some(cb) = progress_cb {
                cb(&json!({
                    "phase": ev.phase,
                    "source_path": ev.source_path,
                    "current_path": ev.current_path,
                    "current_title": ev.current_title,
                    "current": ev.current,
                    "total": ev.total,
                }));
            }
        };
        let scan_cb_opt: Option<&(dyn Fn(FolderImportProgress) + Sync)> =
            progress_cb.map(|_| &scan_cb as &(dyn Fn(FolderImportProgress) + Sync));
        let cands = import_multi_platform_with_options(
            folder,
            &adapters,
            true,
            None,
            &app.data_dir,
            true,
            eff_inspect_archives,
            scan_cb_opt,
        )?;
        let mut recs = BTreeMap::new();
        for item in &cands {
            let plat = item
                .get("platform")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned();
            recs.entry(plat.clone())
                .or_insert_with(|| recommend_emulators(&plat, &adapters));
        }
        (cands, recs)
    };
    let found = candidates.len();
    if candidates.is_empty() {
        if !recommend {
            recommendations.clear();
        }
        return Ok(FolderImportResult {
            recommendations,
            ..Default::default()
        });
    }
    let mut result = FolderImportResult {
        found,
        ..Default::default()
    };
    let progress_step = if found <= 200 { 1 } else { 20 };
    let _ = app
        .transact_state(|state| {
            let mode = relink_mode_from_state(state, relink_mode);
            let mut existing: HashSet<String> = HashSet::new();
            let mut missing_by_filename: HashMap<String, Vec<MissingGameEntry>> = HashMap::new();
            if let Some(arr) = state.get("games").and_then(Value::as_array) {
                for (idx, g) in arr.iter().enumerate() {
                    let Some(raw_path) = g.get("path").and_then(Value::as_str) else {
                        continue;
                    };
                    let trimmed = raw_path.trim();
                    if trimmed.is_empty() {
                        continue;
                    }
                    existing.insert(trimmed.to_owned());
                    let norm = normalize_local_path(trimmed);
                    if !norm.is_empty() {
                        existing.insert(norm);
                    }
                    if has_uri_scheme(trimmed) {
                        continue;
                    }
                    let exp = expand_user(Path::new(trimmed));
                    if !exp.exists() {
                        let fname = basename_casefolded(trimmed);
                        if !fname.is_empty() {
                            missing_by_filename
                                .entry(fname)
                                .or_default()
                                .push(MissingGameEntry {
                                    index: idx,
                                    id: game_public_id(g),
                                    game_id: game_id_str(g),
                                    title: game_title(g),
                                    old_path: trimmed.to_owned(),
                                    platform: g
                                        .get("platform")
                                        .and_then(Value::as_str)
                                        .unwrap_or("")
                                        .to_owned(),
                                });
                        }
                    }
                }
            }
            let mut additions = Vec::new();
            let mut pending_updates: Vec<PendingRelinkUpdate> = Vec::new();
            for (i, item) in candidates.iter().enumerate() {
                let p = item
                    .get("path")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                let norm_p = normalize_local_path(p);
                let cand_title = {
                    let t = game_title(item);
                    if t.is_empty() {
                        p.rsplit(['/', '\\']).next().unwrap_or(p).to_owned()
                    } else {
                        t
                    }
                };
                if existing.contains(p) || (!norm_p.is_empty() && existing.contains(&norm_p)) {
                    result.skipped += 1;
                } else {
                    let fname = basename_casefolded(p);
                    let cand_plat = item
                        .get("platform")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim();
                    let cand_plat_lower = cand_plat.to_ascii_lowercase();
                    let matched_len = if mode == "off" || fname.is_empty() {
                        0
                    } else {
                        missing_by_filename.get(&fname).map_or(0, Vec::len)
                    };
                    if matched_len == 1 {
                        let entry = missing_by_filename
                            .get(&fname)
                            .and_then(|v| v.first())
                            .cloned();
                        if let Some(m) = entry {
                            let old_plat_lower = m.platform.trim().to_ascii_lowercase();
                            let compat = is_generic_platform(&old_plat_lower)
                                || old_plat_lower == cand_plat_lower
                                || cand_plat_lower.is_empty()
                                || !is_generic_filename(&fname);
                            if compat {
                                if mode == "auto" {
                                    let new_plat_upgrade = ((old_plat_lower.is_empty()
                                        || old_plat_lower == "disc image")
                                        && !cand_plat_lower.is_empty()
                                        && cand_plat_lower != "disc image")
                                        .then(|| cand_plat.to_owned());
                                    let final_plat = new_plat_upgrade
                                        .clone()
                                        .unwrap_or_else(|| m.platform.clone());
                                    let arch_member = item.get("archive_member").cloned();
                                    let extract_arch = item.get("extract_archive").cloned();
                                    pending_updates.push(PendingRelinkUpdate {
                                        index: m.index,
                                        new_path: p.to_owned(),
                                        new_platform: new_plat_upgrade,
                                        archive_member: arch_member,
                                        extract_archive: extract_arch,
                                    });
                                    missing_by_filename.remove(&fname);
                                    existing.insert(p.to_owned());
                                    if !norm_p.is_empty() {
                                        existing.insert(norm_p);
                                    }
                                    result.relinked += 1;
                                    result.relinked_items.push(json!({
                                        "id": m.id,
                                        "game_id": m.game_id,
                                        "title": m.title,
                                        "old_path": m.old_path,
                                        "new_path": p,
                                        "platform": final_plat,
                                    }));
                                } else {
                                    result.pending_relinks.push(json!({
                                        "game_id": m.game_id,
                                        "title": m.title,
                                        "old_path": m.old_path,
                                        "new_path": p,
                                        "platform": cand_plat,
                                        "filename": fname,
                                        "candidates": [{
                                            "id": m.id,
                                            "game_id": m.game_id,
                                            "title": m.title,
                                            "old_path": m.old_path,
                                            "platform": m.platform,
                                        }],
                                    }));
                                }
                            } else {
                                existing.insert(p.to_owned());
                                if !norm_p.is_empty() {
                                    existing.insert(norm_p);
                                }
                                additions.push(item.clone());
                            }
                        }
                    } else if matched_len > 1 {
                        let matches: Vec<Value> = missing_by_filename
                            .get(&fname)
                            .into_iter()
                            .flatten()
                            .map(|m| {
                                json!({
                                    "id": m.id,
                                    "game_id": m.game_id,
                                    "title": m.title,
                                    "old_path": m.old_path,
                                    "platform": m.platform,
                                })
                            })
                            .collect();
                        result.ambiguous_relinks.push(json!({
                            "new_path": p,
                            "filename": fname,
                            "platform": cand_plat,
                            "matches": matches,
                        }));
                    } else {
                        existing.insert(p.to_owned());
                        if !norm_p.is_empty() {
                            existing.insert(norm_p);
                        }
                        additions.push(item.clone());
                    }
                }
                if let Some(cb) = progress_cb
                    && (i % progress_step == 0 || i + 1 == found)
                {
                    cb(&json!({
                        "phase": "importing",
                        "source_path": folder,
                        "current_path": p,
                        "current_title": cand_title,
                        "current": i + 1,
                        "total": found,
                        "added": additions.len(),
                        "relinked": result.relinked,
                        "skipped": result.skipped,
                        "ambiguous": result.ambiguous_relinks.len(),
                        "errors": 0,
                    }));
                }
            }
            result.added = additions.len();
            if let Some(Value::Array(games)) = state.get_mut("games") {
                for upd in pending_updates {
                    if let Some(obj) = games.get_mut(upd.index).and_then(Value::as_object_mut) {
                        obj.insert("path".into(), Value::String(upd.new_path));
                        if let Some(plat) = upd.new_platform {
                            obj.insert("platform".into(), Value::String(plat));
                        }
                        if let Some(am) = upd.archive_member {
                            obj.insert("archive_member".into(), am);
                        }
                        if let Some(ea) = upd.extract_archive {
                            obj.insert("extract_archive".into(), ea);
                        }
                    }
                }
                if !additions.is_empty() {
                    games.extend(additions);
                }
            }
            Ok(())
        })
        .map_err(|e| ApiError::bad_request(e.to_string()))?;
    if !recommend {
        recommendations.clear();
    }
    result.recommendations = recommendations;
    Ok(result)
}

pub fn import_folder_path(
    app: &AppState,
    folder: &str,
    recommend: bool,
    chosen_emulators: Option<&Map<String, Value>>,
) -> Result<(usize, usize, crate::folder_import::RecommendationsMap), ApiError> {
    let res =
        import_folder_path_detailed(app, folder, recommend, chosen_emulators, None, None, None)?;
    Ok((res.added, res.found, res.recommendations))
}

pub fn merge_imported_games<F>(
    app: &AppState,
    imported: Vec<Value>,
    identity_fn: F,
) -> Result<(usize, usize), ApiError>
where
    F: Fn(&Value) -> Vec<String>,
{
    let mut added = 0usize;
    let mut found = 0usize;
    let data_dir = app.data_dir.clone();
    let _ = app
        .transact_state(|state| {
            let filtered = filter_imported(imported.clone(), state);
            found = filtered.len();
            let Some(Value::Array(games)) = state.get_mut("games") else {
                return Ok(());
            };
            let mut exact: HashMap<String, usize> = HashMap::new();
            let mut cross: HashMap<String, usize> = HashMap::new();
            let mut legacy_existing: HashSet<Vec<String>> = HashSet::new();
            for (idx, g) in games.iter().enumerate() {
                for k in source_identities(g) {
                    exact.entry(k).or_insert(idx);
                }
                if let Some(ti) = cross_source_identity(g) {
                    cross.entry(ti).or_insert(idx);
                }
                legacy_existing.insert(identity_fn(g));
            }
            let timestamp = jiff::Timestamp::now()
                .strftime("%Y-%m-%dT%H:%M:%S")
                .to_string();
            for mut game in filtered {
                let source_keys = source_identities(&game);
                let exact_idx = source_keys.iter().find_map(|k| exact.get(k).copied());
                let lid = identity_fn(&game);
                if exact_idx.is_some() || legacy_existing.contains(&lid) {
                    if let Some(idx) = exact_idx {
                        merge_imported_game(&mut games[idx], &game, false, &data_dir);
                        for k in source_identities(&games[idx]) {
                            exact.entry(k).or_insert(idx);
                        }
                    }
                    continue;
                }
                let title_ident = cross_source_identity(&game);
                if let Some(ref ti) = title_ident
                    && let Some(&idx) = cross.get(ti)
                    && source_family(&games[idx]) != source_family(&game)
                {
                    merge_imported_game(&mut games[idx], &game, true, &data_dir);
                    for k in source_identities(&games[idx]) {
                        exact.entry(k).or_insert(idx);
                    }
                    continue;
                }
                if let Some(m) = game.as_object_mut() {
                    m.insert("added_at".into(), Value::String(timestamp.clone()));
                }
                let new_idx = games.len();
                legacy_existing.insert(lid);
                for k in source_identities(&game) {
                    exact.entry(k).or_insert(new_idx);
                }
                if let Some(ti) = title_ident {
                    cross.entry(ti).or_insert(new_idx);
                }
                games.push(game);
                added += 1;
            }
            Ok(())
        })
        .map_err(|e| ApiError::bad_request(e.to_string()))?;
    Ok((added, found))
}

pub fn read_storefront_status(data_dir: &Path) -> Value {
    let path = data_dir.join("storefront-status.json");
    let Ok(text) = fs::read_to_string(&path) else {
        return json!({"sources": []});
    };
    let Ok(val) = serde_json::from_str::<Value>(&text) else {
        return json!({"sources": []});
    };
    if val.get("sources").is_some_and(Value::is_array) {
        val
    } else {
        json!({"sources": []})
    }
}

fn write_storefront_status(data_dir: &Path, sources: &[Value]) {
    let payload = json!({"sources": sources});
    let text = format!(
        "{}\n",
        serde_json::to_string_pretty(&payload).unwrap_or_else(|_| "{\"sources\":[]}".to_owned())
    );
    let _ = atomic_write_text(&data_dir.join("storefront-status.json"), &text, 0o600);
}

fn storefront_present(source: &str, settings: &Value) -> bool {
    match source {
        "steam" => !steam_roots(None).is_empty(),
        "heroic" => !heroic_bases(None).is_empty(),
        "lutris" => which("lutris").is_some() || which("flatpak").is_some(),
        "gameyfin" => settings
            .get("gameyfin_url")
            .and_then(Value::as_str)
            .is_some_and(|s| !s.trim().is_empty()),
        _ => false,
    }
}

/// Match key for one catalog game / library game of `source`.
///
/// `None` means "this row has no usable id" and must not be matched at all: the Heroic
/// key used to be `format!("{}:{}", source, heroic_app_id)`, which is `":"` -- never
/// empty -- for a record without an app id, so such a row matched every library game with
/// the same `source` and overwrote its `path`/`launch`/`install_dir`. Heroic also stores
/// its platform store in `heroic_source`; a consolidated game whose primary `source` is
/// `"Steam"` was therefore never matched.
fn storefront_match_key(source: &str, game: &Value) -> Option<String> {
    let text = |field: &str| game.get(field).and_then(Value::as_str).unwrap_or("").trim();
    let key = match source {
        "steam" => text("steam_app_id").to_owned(),
        "heroic" => {
            let id = text("heroic_app_id");
            let store = {
                let hs = text("heroic_source");
                if hs.is_empty() { text("source") } else { hs }
            };
            // Both halves are required: `format!("{store}:{id}")` with an empty half is
            // `":abc"` / `"Epic:"`, which matched unrelated games.
            if id.is_empty() || store.is_empty() {
                return None;
            }
            format!("{store}:{id}")
        }
        "lutris" => text("lutris_id").to_owned(),
        _ => text("gameyfin_id").to_owned(),
    };
    if key.is_empty() { None } else { Some(key) }
}

pub fn storefront_scan_worker(
    app: &AppState,
    sources: &[String],
    include_uninstalled: bool,
) -> Result<Value, ApiError> {
    let state = app
        .load_state_view()
        .map_err(|e| ApiError::bad_request(e.to_string()))?;
    let settings = state.get("settings").cloned().unwrap_or_else(|| json!({}));
    let now = jiff::Timestamp::now()
        .strftime("%Y-%m-%dT%H:%M:%S")
        .to_string();
    let mut summary = Vec::new();
    for source in sources {
        let name = match source.as_str() {
            "steam" => "Steam",
            "heroic" => "Heroic",
            "lutris" => "Lutris",
            "gameyfin" => "Gameyfin",
            other => other,
        };
        let present = storefront_present(source, &settings);
        let mut status = json!({
            "id": source,
            "name": name,
            "status": "pending",
            "installed": present,
            "last_scan": now,
            "error": "",
            "games": 0,
        });
        if !present {
            status["status"] = json!("skipped");
            summary.push(status);
            continue;
        }
        match storefront_catalog(source, &settings) {
            Err(err) => {
                status["status"] = json!("error");
                status["error"] = json!(err.message);
                summary.push(status);
            }
            Ok(entries) => {
                let candidates = catalog_entries_to_games(&entries, false, !include_uninstalled);
                let mut map: HashMap<String, Value> = HashMap::new();
                for g in candidates {
                    if let Some(k) = storefront_match_key(source, &g) {
                        map.insert(k, g);
                    }
                }
                let mut changed = 0usize;
                let persisted = app.transact_state(|cur| {
                    if let Some(Value::Array(games)) = cur.get_mut("games") {
                        for g in games.iter_mut() {
                            let Some(k) = storefront_match_key(source, g) else {
                                continue;
                            };
                            if let Some(fresh) = map.get(&k)
                                && let Some(obj) = g.as_object_mut()
                            {
                                for f in [
                                    "store_installed",
                                    "install_dir",
                                    "path",
                                    "launch",
                                    "install_uri",
                                    "repair_uri",
                                ] {
                                    if let Some(v) = fresh.get(f) {
                                        obj.insert(f.to_owned(), v.clone());
                                    }
                                }
                                changed += 1;
                            }
                        }
                    }
                    Ok(())
                });
                match persisted {
                    // Reporting `"ok"` while the write failed told the UI the library was
                    // refreshed when nothing had been persisted.
                    Err(err) => {
                        status["status"] = json!("error");
                        status["error"] = json!(err.to_string());
                        status["games"] = json!(0);
                    }
                    Ok(_) => {
                        status["status"] = json!(if changed > 0 { "ok" } else { "skipped" });
                        status["games"] = json!(changed);
                    }
                }
                summary.push(status);
            }
        }
    }
    write_storefront_status(&app.data_dir, &summary);
    Ok(json!({"sources": summary, "checked": summary.len()}))
}

pub fn explorer_facets(games: &[Value], field: &str, limit: usize) -> Vec<Value> {
    if !matches!(
        field,
        "genre" | "developer" | "publisher" | "platform" | "progress" | "esrb"
    ) {
        return Vec::new();
    }
    let mut counts: HashMap<String, usize> = HashMap::new();
    for game in games {
        let Some(obj) = game.as_object() else {
            continue;
        };
        if obj.get("hidden").and_then(Value::as_bool).unwrap_or(false) {
            continue;
        }
        match field {
            "genre" => {
                for part in obj
                    .get("genre")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .split(',')
                {
                    let label = part.trim();
                    if !label.is_empty() {
                        *counts.entry(label.to_owned()).or_insert(0) += 1;
                    }
                }
            }
            "developer" | "publisher" => {
                let label = obj.get(field).and_then(Value::as_str).unwrap_or("").trim();
                if !label.is_empty() {
                    *counts.entry(label.to_owned()).or_insert(0) += 1;
                }
            }
            "platform" => {
                let raw = obj
                    .get("platform")
                    .and_then(Value::as_str)
                    .unwrap_or("Unspecified")
                    .trim();
                let label = if raw.is_empty() { "Unspecified" } else { raw };
                *counts.entry(label.to_owned()).or_insert(0) += 1;
            }
            "progress" => {
                let raw = obj
                    .get("progress")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                let label = if raw.is_empty() { "Unplayed" } else { raw };
                *counts.entry(label.to_owned()).or_insert(0) += 1;
            }
            "esrb" => {
                let raw = obj.get("esrb").and_then(Value::as_str).unwrap_or("").trim();
                let label = if raw.is_empty() { "Unrated" } else { raw };
                *counts.entry(label.to_owned()).or_insert(0) += 1;
            }
            _ => {}
        }
    }
    let mut items: Vec<(String, usize)> = counts.into_iter().collect();
    items.sort_by(|a, b| {
        b.1.cmp(&a.1)
            .then_with(|| a.0.to_lowercase().cmp(&b.0.to_lowercase()))
    });
    items
        .into_iter()
        .take(limit)
        .map(|(value, count)| json!({"value": value, "count": count}))
        .collect()
}

pub fn normalize_filter_rules(rules: &Value) -> Result<Map<String, Value>, ApiError> {
    let Some(obj) = rules.as_object() else {
        return Err(ApiError::bad_request("Preset rules must be an object."));
    };
    const KEYS: &[&str] = &[
        "platform",
        "view",
        "query",
        "esrb",
        "progress",
        "favorite",
        "installed",
        "platform_category",
        "genre",
        "developer",
        "publisher",
        "hidden",
        "has_saves",
        "has_achievements",
        "has_missing_media",
        "has_highscores",
        "source",
        "achievements_source",
        "region",
        "vertical",
        "requires_chd",
        "exclude",
    ];
    let mut clean = Map::new();
    for &key in KEYS {
        let Some(val) = obj.get(key) else {
            continue;
        };
        match key {
            "exclude" => {
                if let Some(m) = val.as_object()
                    && !m.is_empty()
                {
                    clean.insert(key.to_owned(), Value::Object(m.clone()));
                }
            }
            "source" | "achievements_source" => {
                let list: Vec<String> = match val {
                    Value::String(s) if !s.trim().is_empty() => vec![s.trim().to_owned()],
                    Value::Array(arr) => arr
                        .iter()
                        .filter_map(Value::as_str)
                        .map(|s| s.trim().to_owned())
                        .filter(|s| !s.is_empty())
                        .take(20)
                        .collect(),
                    _ => Vec::new(),
                };
                if !list.is_empty() {
                    let mut sorted = list;
                    sorted.sort();
                    clean.insert(
                        key.to_owned(),
                        Value::Array(sorted.into_iter().map(Value::String).collect()),
                    );
                }
            }
            "favorite" | "hidden" | "has_saves" | "has_achievements" | "has_missing_media"
            | "has_highscores" | "vertical" | "requires_chd" => match val {
                Value::Bool(b) => {
                    clean.insert(key.to_owned(), Value::Bool(*b));
                }
                Value::String(s) if s == "true" || s == "false" => {
                    clean.insert(key.to_owned(), Value::Bool(s == "true"));
                }
                _ => {}
            },
            "installed" => match val {
                Value::Bool(b) => {
                    clean.insert(
                        key.to_owned(),
                        Value::String(if *b { "installed" } else { "uninstalled" }.to_owned()),
                    );
                }
                Value::String(s) if matches!(s.as_str(), "installed" | "uninstalled" | "all") => {
                    clean.insert(key.to_owned(), Value::String(s.clone()));
                }
                _ => {}
            },
            "genre" | "developer" | "publisher" | "region" => match val {
                Value::Object(m) => {
                    let op = m.get("op").and_then(Value::as_str).unwrap_or("");
                    if !matches!(op, "contains_any" | "not_contains_any") {
                        return Err(ApiError::bad_request(
                            "Text filter operator must be contains_any or not_contains_any.",
                        ));
                    }
                    let vals: Vec<Value> = m
                        .get("values")
                        .and_then(Value::as_array)
                        .map(|a| {
                            a.iter()
                                .filter_map(Value::as_str)
                                .map(|s| Value::String(s.trim().chars().take(80).collect()))
                                .take(20)
                                .collect()
                        })
                        .unwrap_or_default();
                    if !vals.is_empty() {
                        clean.insert(key.to_owned(), json!({"op": op, "values": vals}));
                    }
                }
                _ => {
                    let text = val.as_str().unwrap_or("").trim();
                    if !text.is_empty() && text != "all" {
                        clean.insert(key.to_owned(), Value::String(text.to_owned()));
                    }
                }
            },
            _ => {
                let text = val.as_str().unwrap_or("").trim();
                let capped: String = if key == "query" {
                    text.chars().take(500).collect()
                } else {
                    text.to_owned()
                };
                if !capped.is_empty() && capped != "all" {
                    clean.insert(key.to_owned(), Value::String(capped));
                }
            }
        }
    }
    if clean.is_empty() {
        return Err(ApiError::bad_request(
            "Preset needs at least one filter rule.",
        ));
    }
    Ok(clean)
}

pub fn launcher_menu_items(games: &[Value]) -> Vec<Value> {
    let mut items = vec![
        json!({"id": "bigbox", "label": "Open Big Box"}),
        json!({"id": "settings", "label": "Open Settings"}),
        json!({"id": "search", "label": "Search library"}),
    ];
    for (idx, game) in games.iter().take(40).enumerate() {
        if let Some(name) = game.get("name").and_then(Value::as_str)
            && !name.is_empty()
        {
            let id = game.get("id").and_then(Value::as_i64).unwrap_or(idx as i64);
            items.push(json!({
                "id": format!("launch:{id}"),
                "label": name,
            }));
        }
    }
    items
}

#[cfg(test)]
mod storefront_key_tests {
    use super::*;

    #[test]
    fn a_heroic_row_without_an_app_id_never_matches() {
        // RH-156: `format!("{}:{}", source, "")` is `":"`, which matched every library
        // game with the same `source` and overwrote its path/launch/install_dir.
        assert_eq!(
            storefront_match_key("heroic", &json!({"source": "Epic"})),
            None
        );
        assert_eq!(
            storefront_match_key("heroic", &json!({"source": "Epic", "heroic_app_id": ""})),
            None
        );
        assert_eq!(
            storefront_match_key("heroic", &json!({"heroic_app_id": "abc"})),
            None,
            "no store label at all is not a key"
        );
    }

    #[test]
    fn a_heroic_row_prefers_heroic_source_over_source() {
        // RH-156: a consolidated Steam game with a Heroic secondary store was keyed
        // `Steam:<id>` and never matched `Epic:<id>` from the catalog.
        let game = json!({
            "source": "Steam",
            "heroic_source": "Epic",
            "heroic_app_id": "abc",
        });
        assert_eq!(
            storefront_match_key("heroic", &game),
            Some("Epic:abc".to_owned())
        );
        let legacy = json!({"source": "Gog", "heroic_app_id": "def"});
        assert_eq!(
            storefront_match_key("heroic", &legacy),
            Some("Gog:def".to_owned())
        );
    }

    #[test]
    fn steam_lutris_and_gameyfin_keys_are_trimmed_and_required() {
        assert_eq!(
            storefront_match_key("steam", &json!({"steam_app_id": " 440 "})),
            Some("440".to_owned())
        );
        assert_eq!(storefront_match_key("steam", &json!({})), None);
        assert_eq!(
            storefront_match_key("lutris", &json!({"lutris_id": "x"})),
            Some("x".to_owned())
        );
        assert_eq!(
            storefront_match_key("gameyfin", &json!({"gameyfin_id": "g"})),
            Some("g".to_owned())
        );
        assert_eq!(
            storefront_match_key("gameyfin", &json!({"gameyfin_id": ""})),
            None
        );
    }
}

#[cfg(test)]
mod issue101_tests {
    use super::*;
    use tempfile::tempdir;

    fn test_app(dir: &Path) -> std::sync::Arc<AppState> {
        let app = AppState::new(
            Some(dir.join("data")),
            dir.to_path_buf(),
            Some("tok".to_owned()),
        );
        app.store.save(&openbox_core::default_state()).unwrap();
        app
    }

    #[test]
    fn relink_mode_normalizes_and_defaults_to_auto() {
        assert_eq!(normalize_relink_mode(Some("auto")), "auto");
        assert_eq!(normalize_relink_mode(Some(" ASK ")), "ask");
        assert_eq!(normalize_relink_mode(Some("Off")), "off");
        assert_eq!(normalize_relink_mode(Some("weird")), "auto");
        assert_eq!(normalize_relink_mode(None), "auto");
    }

    #[test]
    fn collect_import_sources_unions_unique_existing_dirs() {
        let tmp = tempdir().unwrap();
        let d1 = tmp.path().join("r1");
        let d2 = tmp.path().join("r2");
        fs::create_dir_all(&d1).unwrap();
        fs::create_dir_all(&d2).unwrap();
        let state = json!({
            "settings": {
                "watch_folders": [d1.to_string_lossy(), tmp.path().join("gone").to_string_lossy()],
                "emulator_scan_configs": [
                    {"folder": d1.to_string_lossy()},
                    {"folder": d2.to_string_lossy()},
                    {"folder": tmp.path().join("gone2").to_string_lossy()}
                ]
            }
        });
        let sources = collect_import_sources(&state);
        assert_eq!(sources.len(), 2);
        assert_eq!(sources[0], d1.to_string_lossy());
        assert_eq!(sources[1], d2.to_string_lossy());
    }

    #[test]
    fn auto_relink_ask_off_and_ambiguity_work() {
        let tmp = tempdir().unwrap();
        let app = test_app(tmp.path());
        let moved = tmp.path().join("moved");
        fs::create_dir_all(&moved).unwrap();
        let rom = moved.join("Chrono Trigger.sfc");
        fs::write(&rom, b"rom").unwrap();
        let old_path = tmp.path().join("old").join("Chrono Trigger.sfc");

        // Auto relink preserves metadata and upgrades generic platform
        app.transact_state(|st| {
            st["games"] = json!([{
                "game_id": "g-chrono",
                "id": 7,
                "name": "Chrono Custom",
                "platform": "Disc image",
                "path": old_path.to_string_lossy(),
                "playtime_seconds": 1200,
                "favorite": true
            }]);
            Ok(())
        })
        .unwrap();
        let res = import_folder_path_detailed(
            &app,
            &moved.to_string_lossy(),
            false,
            None,
            Some("auto"),
            None,
            None,
        )
        .unwrap();
        assert_eq!(res.added, 0);
        assert_eq!(res.relinked, 1);
        assert_eq!(res.relinked_items.len(), 1);
        let st = app.load_state_view().unwrap();
        assert_eq!(st["games"].as_array().unwrap().len(), 1);
        assert_eq!(st["games"][0]["path"], json!(rom.to_string_lossy()));
        assert_eq!(st["games"][0]["game_id"], json!("g-chrono"));
        assert_eq!(st["games"][0]["name"], json!("Chrono Custom"));
        assert_eq!(st["games"][0]["playtime_seconds"], json!(1200));
        assert_eq!(st["games"][0]["favorite"], json!(true));
        assert_ne!(st["games"][0]["platform"], json!("Disc image"));

        // Ask mode does not mutate or duplicate
        app.transact_state(|st| {
            st["games"] = json!([{
                "game_id": "g-chrono",
                "name": "Chrono Custom",
                "platform": "SNES",
                "path": old_path.to_string_lossy()
            }]);
            Ok(())
        })
        .unwrap();
        let res_ask = import_folder_path_detailed(
            &app,
            &moved.to_string_lossy(),
            false,
            None,
            Some("ask"),
            None,
            None,
        )
        .unwrap();
        assert_eq!(res_ask.added, 0);
        assert_eq!(res_ask.relinked, 0);
        assert_eq!(res_ask.pending_relinks.len(), 1);
        assert_eq!(
            app.load_state_view().unwrap()["games"][0]["path"],
            json!(old_path.to_string_lossy())
        );

        // Off mode creates a new entry
        let res_off = import_folder_path_detailed(
            &app,
            &moved.to_string_lossy(),
            false,
            None,
            Some("off"),
            None,
            None,
        )
        .unwrap();
        assert_eq!(res_off.added, 1);
        assert_eq!(res_off.relinked, 0);
        assert_eq!(
            app.load_state_view().unwrap()["games"]
                .as_array()
                .unwrap()
                .len(),
            2
        );

        // Ambiguous match (2 missing with same filename + URL skipped)
        let old2 = tmp.path().join("old2").join("Chrono Trigger.sfc");
        app.transact_state(|st| {
            st["games"] = json!([
                {"game_id": "g1", "name": "C1", "platform": "SNES", "path": old_path.to_string_lossy()},
                {"game_id": "g2", "name": "C2", "platform": "SNES", "path": old2.to_string_lossy()},
                {"game_id": "g3", "name": "Steam", "platform": "PC", "path": "steam://rungameid/1"}
            ]);
            Ok(())
        })
        .unwrap();
        let res_amb = import_folder_path_detailed(
            &app,
            &moved.to_string_lossy(),
            false,
            None,
            Some("auto"),
            None,
            None,
        )
        .unwrap();
        assert_eq!(res_amb.added, 0);
        assert_eq!(res_amb.relinked, 0);
        assert_eq!(res_amb.ambiguous_relinks.len(), 1);

        // Manual relink applies valid selection, skips duplicate ownership & missing target, and clears progress
        set_import_progress(
            &app.data_dir,
            json!({
                "active": false,
                "state": "succeeded",
                "ambiguous_relinks": res_amb.ambiguous_relinks,
                "pending_relinks": []
            }),
        );
        let relink_res = apply_relink_selections(
            &app,
            &[
                json!({"game_id": "g1", "new_path": rom.to_string_lossy()}),
                json!({"game_id": "g2", "new_path": rom.to_string_lossy()}),
                json!({"game_id": "g3", "new_path": tmp.path().join("missing.sfc").to_string_lossy()}),
            ],
        )
        .unwrap();
        assert_eq!(relink_res["relinked"], json!(1));
        assert_eq!(relink_res["skipped"], json!(2));
        assert_eq!(
            get_import_progress(&app.data_dir)["ambiguous_relinks"],
            json!([])
        );
    }
}
