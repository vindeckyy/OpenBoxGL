//! Signed Ed25519 update channel for community emulator definitions (ADR 0060).
//! Mirrors `pkg/parity/parity_emulator_defs_update.py`.

use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::io::{Cursor, Read};
use std::path::{Path, PathBuf};

use base64::Engine;
use ed25519_dalek::{Signature, VerifyingKey};
use flate2::read::GzDecoder;
use openbox_core::APP_VERSION;
use openbox_io::{atomic_write_text, build_public_http_client, read_bounded_body};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tar::Archive;

use crate::defs::{normalize_adapter, parse_yaml_def};

pub const PACK_BASE: &str =
    "https://github.com/vindeckyy/OpenBoxGL/releases/download/emulator-defs";
pub const PACK_INDEX: &str =
    "https://github.com/vindeckyy/OpenBoxGL/releases/download/emulator-defs/index.json";
pub const PACK_ARCHIVE: &str =
    "https://github.com/vindeckyy/OpenBoxGL/releases/download/emulator-defs/community-defs.tar.gz";
pub const MAX_PACK_BYTES: usize = 8 * 1024 * 1024;
pub const MAX_DEFINITION_BYTES: usize = 256 * 1024;
/// The detached Ed25519 signature is a small JSON document; 64 KiB is generous.
pub const MAX_SIGNATURE_BYTES: usize = 64 * 1024;
/// Total decompressed tar bytes accepted from a pack, so skipping non-`.yaml`
/// members cannot stream an unbounded gzip payload (RH-128).
pub const MAX_TOTAL_DECOMPRESSED_BYTES: usize = 64 * 1024 * 1024;
pub const MAX_DEFINITIONS: usize = 400;
pub const SUPPORTED_SCHEMA_VERSION: u32 = 2;
pub const STATE_FILE: &str = "emulator_defs_update.json";
pub const PLACEHOLDER_PUBLIC_KEY: &str = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=";

pub const REQUIRED_KEYS: &[&str] = &[
    "emulator_id",
    "adapter_id",
    "label",
    "platform",
    "extensions",
    "executable_patterns",
    "native_exe",
    "native_exe_windows",
    "native_exe_macos",
    "flatpak_app_id",
    "priority",
    "startup_args",
    "state",
    "schema_version",
    "recommended",
];

#[derive(Debug, thiserror::Error)]
pub enum DefsUpdateError {
    #[error("{0}")]
    Signature(String),
    #[error("{0}")]
    Definition(String),
}

pub fn local_defs_dir(data_dir: &Path) -> PathBuf {
    data_dir.join("emulator_defs")
}

fn read_state(data_dir: &Path) -> Value {
    // Store the ownership ledger inside `emulator_defs/` to match Python
    // (`pkg/parity/parity_emulator_defs_update.py`), reading the legacy root
    // path as a fallback during upgrade (RH-56).
    let primary = local_defs_dir(data_dir).join(STATE_FILE);
    let legacy = data_dir.join(STATE_FILE);
    for path in [&primary, &legacy] {
        if let Ok(text) = fs::read_to_string(path)
            && let Ok(val) = serde_json::from_str::<Value>(&text)
            && val.is_object()
        {
            return val;
        }
    }
    json!({})
}

fn write_state(data_dir: &Path, payload: &Value) -> Result<(), DefsUpdateError> {
    let dir = local_defs_dir(data_dir);
    let _ = fs::create_dir_all(&dir);
    let text = serde_json::to_string_pretty(payload)
        .map_err(|e| DefsUpdateError::Definition(e.to_string()))?;
    atomic_write_text(&dir.join(STATE_FILE), &text, 0o600)
        .map(|_| ())
        .map_err(|e| DefsUpdateError::Definition(e.to_string()))
}

pub fn verify_ed25519_artifact(
    artifact_bytes: &[u8],
    sig_text: &str,
    key_text: &str,
) -> Result<(), DefsUpdateError> {
    let key_b64 = key_text.trim();
    if key_b64.is_empty() || key_b64 == PLACEHOLDER_PUBLIC_KEY {
        return Err(DefsUpdateError::Signature(
            "Placeholder release signing key cannot verify updates.".to_owned(),
        ));
    }
    let key_bytes = base64::engine::general_purpose::STANDARD
        .decode(key_b64)
        .map_err(|_| {
            DefsUpdateError::Signature("Release public key is not valid base64.".to_owned())
        })?;
    let key_arr: [u8; 32] = key_bytes.try_into().map_err(|_| {
        DefsUpdateError::Signature("Release public key must be 32 bytes.".to_owned())
    })?;
    let vk = VerifyingKey::from_bytes(&key_arr)
        .map_err(|e| DefsUpdateError::Signature(format!("Invalid release public key: {e}")))?;

    let sig_doc: Value = serde_json::from_str(sig_text)
        .map_err(|_| DefsUpdateError::Signature("Signature file is not valid JSON.".to_owned()))?;
    let sig_b64 = sig_doc
        .get("signature")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| {
            DefsUpdateError::Signature("Signature payload missing 'signature'.".to_owned())
        })?;
    let expected_sha = sig_doc
        .get("sha256")
        .and_then(Value::as_str)
        .map(|s| s.trim().to_ascii_lowercase())
        .unwrap_or_default();
    let actual_sha = hex::encode(Sha256::digest(artifact_bytes));
    if !expected_sha.is_empty() && expected_sha != actual_sha {
        return Err(DefsUpdateError::Signature(
            "Artifact SHA-256 digest does not match signature metadata.".to_owned(),
        ));
    }
    let sig_bytes = base64::engine::general_purpose::STANDARD
        .decode(sig_b64)
        .map_err(|_| DefsUpdateError::Signature("Signature is not valid base64.".to_owned()))?;
    let sig_arr: [u8; 64] = sig_bytes
        .try_into()
        .map_err(|_| DefsUpdateError::Signature("Signature must be 64 bytes.".to_owned()))?;
    let signature = Signature::from_bytes(&sig_arr);
    vk.verify_strict(artifact_bytes, &signature)
        .or_else(|_| vk.verify_strict(actual_sha.as_bytes(), &signature))
        .map_err(|e| DefsUpdateError::Signature(format!("Ed25519 verification failed: {e}")))
}

pub fn read_pack(archive_bytes: &[u8]) -> Result<BTreeMap<String, String>, DefsUpdateError> {
    read_pack_with_limit(archive_bytes, MAX_TOTAL_DECOMPRESSED_BYTES as u64)
}

/// `read_pack` with the decompressed-byte cap spelled out, so the cap is testable.
fn read_pack_with_limit(
    archive_bytes: &[u8],
    max_decompressed: u64,
) -> Result<BTreeMap<String, String>, DefsUpdateError> {
    // `take` bounds the decompressed stream: entries that are not `.yaml` are
    // skipped with `continue`, which would otherwise let a gzip bomb expand without
    // limit while `tar` walks it (RH-128).
    let gz = GzDecoder::new(Cursor::new(archive_bytes));
    let mut tar = Archive::new(gz.take(max_decompressed));
    let mut defs: BTreeMap<String, String> = BTreeMap::new();
    let entries = tar
        .entries()
        .map_err(|e| DefsUpdateError::Definition(format!("Invalid tar.gz pack: {e}")))?;
    for entry_res in entries {
        let mut entry = entry_res
            .map_err(|e| DefsUpdateError::Definition(format!("Corrupt tar entry: {e}")))?;
        if !entry.header().entry_type().is_file() {
            continue;
        }
        let path = entry
            .path()
            .map_err(|e| DefsUpdateError::Definition(format!("Bad member path: {e}")))?
            .into_owned();
        let name_str = path.to_string_lossy().into_owned();
        if name_str.starts_with('/')
            || path
                .components()
                .any(|c| matches!(c, std::path::Component::ParentDir))
        {
            return Err(DefsUpdateError::Definition(format!(
                "The pack contains an unsafe path: {name_str}"
            )));
        }
        if !name_str.ends_with(".yaml") {
            continue;
        }
        if defs.len() >= MAX_DEFINITIONS {
            return Err(DefsUpdateError::Definition(format!(
                "The pack holds more than {MAX_DEFINITIONS} definitions."
            )));
        }
        let basename = path
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_default();
        if defs.contains_key(&basename) {
            return Err(DefsUpdateError::Definition(format!(
                "The pack contains two definitions named {basename} ({name_str})."
            )));
        }
        let mut buf = Vec::new();
        (&mut entry)
            .take((MAX_DEFINITION_BYTES + 1) as u64)
            .read_to_end(&mut buf)
            .map_err(|e| DefsUpdateError::Definition(e.to_string()))?;
        if buf.len() > MAX_DEFINITION_BYTES {
            return Err(DefsUpdateError::Definition(format!(
                "Definition {basename} exceeds size limit."
            )));
        }
        let text = String::from_utf8(buf)
            .map_err(|_| DefsUpdateError::Definition(format!("{basename} is not valid UTF-8.")))?;
        defs.insert(basename, text);
    }
    if defs.is_empty() {
        return Err(DefsUpdateError::Definition(
            "The pack contains no definitions.".to_owned(),
        ));
    }
    Ok(defs)
}

pub fn validate_pack_defs(defs: &BTreeMap<String, String>) -> Result<(), DefsUpdateError> {
    for (fname, text) in defs {
        let parsed = parse_yaml_def(text)
            .map_err(|e| DefsUpdateError::Definition(format!("{fname}: {e}")))?;
        for &req in REQUIRED_KEYS {
            if !parsed.contains_key(req) {
                return Err(DefsUpdateError::Definition(format!(
                    "{fname} is missing required key '{req}'."
                )));
            }
        }
        let adapter = normalize_adapter(&parsed)
            .map_err(|e| DefsUpdateError::Definition(format!("{fname}: {e}")))?;
        if adapter.schema_version > SUPPORTED_SCHEMA_VERSION {
            return Err(DefsUpdateError::Definition(format!(
                "{fname} declares unsupported schema_version {}.",
                adapter.schema_version
            )));
        }
    }
    Ok(())
}

pub fn status(root_dir: &Path, data_dir: &Path) -> Value {
    let local_dir = local_defs_dir(data_dir);
    let state = read_state(data_dir);
    let channel_owned = state_list(&state, "installed");
    let kept_local = state_list(&state, "kept_local");
    let local_definitions = yaml_names(&local_dir);
    let bundled_definitions = yaml_names(&root_dir.join("emulator_defs"));
    // Files the user shadowed by hand: local files matching a bundled name that
    // the channel did not install (channel-owned files are not user edits).
    let locally_modified: Vec<String> = local_definitions
        .iter()
        .filter(|name| bundled_definitions.contains(name) && !channel_owned.contains(name))
        .cloned()
        .collect();
    json!({
        "ok": true,
        "version": state_version(&state),
        "dir": local_dir.to_string_lossy(),
        "installed": channel_owned,
        "kept_local": kept_local,
        "local_definitions": local_definitions,
        "bundled_definitions": bundled_definitions,
        "locally_modified": locally_modified,
    })
}

fn yaml_names(dir: &Path) -> Vec<String> {
    let Ok(entries) = fs::read_dir(dir) else {
        return Vec::new();
    };
    let mut names: Vec<String> = entries
        .flatten()
        .filter(|entry| entry.path().extension().and_then(|s| s.to_str()) == Some("yaml"))
        .map(|entry| entry.file_name().to_string_lossy().into_owned())
        .collect();
    names.sort();
    names
}

fn state_list(state: &Value, key: &str) -> Vec<String> {
    let mut values: Vec<String> = state
        .get(key)
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(|v| v.as_str().map(str::to_owned))
                .collect()
        })
        .unwrap_or_default();
    values.sort();
    values
}

/// The installed pack version. `version` is the key the Python channel writes;
/// earlier Rust builds recorded the same field as `pack_version`, so both read.
fn state_version(state: &Value) -> String {
    state
        .get("version")
        .or_else(|| state.get("pack_version"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned()
}

/// `GET /update` answer for an index that was fetched and parsed.
fn check_payload(installed: &str, index: &Value) -> Value {
    let latest = index.get("version").and_then(Value::as_str).unwrap_or("");
    let notes: String = index
        .get("notes")
        .and_then(Value::as_str)
        .unwrap_or("")
        .chars()
        .take(500)
        .collect();
    json!({
        "ok": true,
        "version": latest,
        "installed_version": installed,
        "update_available": !latest.is_empty() && latest != installed,
        "notes": notes,
    })
}

fn check_failure(installed: &str, error: &str) -> Value {
    json!({
        "ok": false,
        "error": error,
        "installed_version": installed,
    })
}

async fn fetch_index(client: &reqwest::Client) -> Result<Value, String> {
    let resp = client
        .get(PACK_INDEX)
        .header(
            "User-Agent",
            format!("OpenBox/{APP_VERSION} definition channel"),
        )
        .send()
        .await
        .map_err(|e| format!("Could not reach the definition index: {}", e.without_url()))?;
    if !resp.status().is_success() {
        // The reason phrase travels with the code so a 404 stays recognizable
        // as "nothing published yet" rather than a failed check.
        return Err(format!(
            "Could not reach the definition index: HTTP {} {}",
            resp.status().as_u16(),
            resp.status().canonical_reason().unwrap_or("")
        ));
    }
    let bytes = read_bounded_body(resp, 512 * 1024)
        .await
        .map_err(|e| format!("Could not read the definition index: {e}"))?;
    match serde_json::from_slice::<Value>(&bytes) {
        Ok(doc) if doc.is_object() => Ok(doc),
        Ok(_) => Err("The definition index is not an object.".to_owned()),
        Err(e) => Err(format!("Could not parse the definition index: {e}")),
    }
}

/// Best-effort index version for the ownership ledger; an unreachable index
/// leaves the recorded version alone instead of failing a verified install.
async fn fetch_index_version(client: &reqwest::Client) -> String {
    match fetch_index(client).await {
        Ok(index) => index
            .get("version")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned(),
        Err(_) => String::new(),
    }
}

pub async fn check(data_dir: &Path) -> Value {
    let installed = state_version(&read_state(data_dir));
    let Ok(client) = build_public_http_client(20) else {
        return check_failure(
            &installed,
            "Could not reach the definition index: no HTTP client.",
        );
    };
    match fetch_index(&client).await {
        Ok(index) => check_payload(&installed, &index),
        Err(error) => check_failure(&installed, &error),
    }
}

pub async fn install(root_dir: &Path, data_dir: &Path) -> Result<Value, DefsUpdateError> {
    let key_path = root_dir.join("openbox-release.pub");
    let key_text = fs::read_to_string(&key_path).map_err(|_| {
        DefsUpdateError::Signature(format!(
            "The release key {} is missing.",
            key_path.file_name().unwrap_or_default().to_string_lossy()
        ))
    })?;
    let client =
        build_public_http_client(20).map_err(|e| DefsUpdateError::Definition(e.to_string()))?;
    let ua = format!("OpenBox/{APP_VERSION} definition channel");
    let archive_resp = client
        .get(PACK_ARCHIVE)
        .header("User-Agent", &ua)
        .send()
        .await
        .map_err(|e| DefsUpdateError::Definition(format!("Could not fetch pack: {e}")))?;
    if !archive_resp.status().is_success() {
        return Err(DefsUpdateError::Definition(format!(
            "Pack download failed with HTTP {}.",
            archive_resp.status().as_u16()
        )));
    }
    // Bounded while streaming: the previous `bytes().await` buffered the whole body
    // before the size check could reject it (RH-128).
    let archive_bytes = read_bounded_body(archive_resp, MAX_PACK_BYTES)
        .await
        .map_err(|e| match e {
            openbox_io::BoundedBodyError::TooLarge => DefsUpdateError::Definition(
                "The definition pack is larger than the allowed size.".to_owned(),
            ),
            openbox_io::BoundedBodyError::Transport(msg) => DefsUpdateError::Definition(msg),
        })?;
    let sig_resp = client
        .get(format!("{PACK_ARCHIVE}.sig"))
        .header("User-Agent", &ua)
        .send()
        .await
        .map_err(|e| DefsUpdateError::Signature(format!("Could not fetch signature: {e}")))?;
    if !sig_resp.status().is_success() {
        return Err(DefsUpdateError::Signature(format!(
            "Signature download failed with HTTP {}.",
            sig_resp.status().as_u16()
        )));
    }
    let sig_bytes = read_bounded_body(sig_resp, MAX_SIGNATURE_BYTES)
        .await
        .map_err(|e| match e {
            openbox_io::BoundedBodyError::TooLarge => DefsUpdateError::Signature(
                "The pack signature is larger than the allowed size.".to_owned(),
            ),
            openbox_io::BoundedBodyError::Transport(msg) => {
                DefsUpdateError::Signature(format!("Could not fetch signature: {msg}"))
            }
        })?;
    let sig_text = String::from_utf8(sig_bytes).map_err(|_| {
        DefsUpdateError::Signature("The pack signature is not valid UTF-8.".to_owned())
    })?;

    verify_ed25519_artifact(&archive_bytes, &sig_text, &key_text)?;
    let defs = read_pack(&archive_bytes)?;
    validate_pack_defs(&defs)?;

    let target_dir = local_defs_dir(data_dir);
    fs::create_dir_all(&target_dir).map_err(|e| DefsUpdateError::Definition(e.to_string()))?;
    let prev = read_state(data_dir);
    let prev_owned: HashSet<String> = prev
        .get("installed")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(|v| v.as_str().map(str::to_owned))
                .collect()
        })
        .unwrap_or_default();
    // The ledger version is the published one; an unreachable index leaves the
    // previous version recorded instead of failing a pack that already verified.
    let previous_version = state_version(&prev);
    let index_version = fetch_index_version(&client).await;
    let version = if index_version.is_empty() {
        previous_version.clone()
    } else {
        index_version
    };

    let mut installed = Vec::new();
    let mut updated = Vec::new();
    let mut kept_local = Vec::new();
    // RH-56: snapshot previous contents so a mid-install I/O error rolls back cleanly.
    let mut rollback: Vec<(PathBuf, Option<Vec<u8>>)> = Vec::new();
    let mut current_pack: HashSet<String> = HashSet::new();
    for (fname, text) in &defs {
        current_pack.insert(fname.clone());
        let dst = target_dir.join(fname);
        let existed = dst.exists();
        if existed && !prev_owned.contains(fname) {
            // A user's own definition wins: never clobber a deliberate edit.
            kept_local.push(fname.clone());
            continue;
        }
        let backup = if existed { fs::read(&dst).ok() } else { None };
        if let Err(e) = atomic_write_text(&dst, text, 0o644) {
            for (path, prev_bytes) in rollback.into_iter().rev() {
                match prev_bytes {
                    Some(bytes) => {
                        let _ = openbox_io::atomic_write_bytes(&path, &bytes, 0o644);
                    }
                    None => {
                        let _ = fs::remove_file(&path);
                    }
                }
            }
            return Err(DefsUpdateError::Definition(e.to_string()));
        }
        rollback.push((dst, backup));
        // The two lists are what the UI reports as new versus refreshed.
        if existed {
            updated.push(fname.clone());
        } else {
            installed.push(fname.clone());
        }
    }
    let mut removed = Vec::new();
    for old_name in &prev_owned {
        if current_pack.contains(old_name) {
            continue;
        }
        let old_path = target_dir.join(old_name);
        if old_path.is_file() {
            let _ = fs::remove_file(&old_path);
            removed.push(old_name.clone());
        }
    }
    installed.sort();
    updated.sort();
    kept_local.sort();
    removed.sort();
    let mut channel_owned: Vec<String> = installed.iter().chain(updated.iter()).cloned().collect();
    channel_owned.sort();
    let state_payload = json!({
        "version": version,
        "installed": channel_owned,
        "kept_local": kept_local,
        "removed": removed,
        "previous_version": previous_version,
        "installed_at": jiff::Timestamp::now().to_string(),
    });
    write_state(data_dir, &state_payload)?;
    Ok(install_payload(
        &version,
        &installed,
        &updated,
        &kept_local,
        &target_dir,
    ))
}

/// `POST /update` answer, shaped like the Python channel so `static/defs.js`
/// reads the same fields from either backend.
fn install_payload(
    version: &str,
    installed: &[String],
    updated: &[String],
    kept_local: &[String],
    target_dir: &Path,
) -> Value {
    json!({
        "ok": true,
        "version": version,
        "installed": installed,
        "updated": updated,
        "kept_local": kept_local,
        // Earlier builds named this list `skipped_user_owned`; keep answering
        // to that name so no consumer of the old shape breaks.
        "skipped_user_owned": kept_local,
        "dir": target_dir.to_string_lossy(),
    })
}

pub fn rollback(data_dir: &Path) -> Value {
    let state = read_state(data_dir);
    let local_dir = local_defs_dir(data_dir);
    let installed: Vec<String> = state
        .get("installed")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(|v| v.as_str().map(str::to_owned))
                .collect()
        })
        .unwrap_or_default();
    let mut removed = Vec::new();
    for fname in installed {
        if let Ok(clean) = openbox_platform::safe_identifier(&fname, "definition") {
            let path = local_dir.join(clean);
            if path.is_file() && fs::remove_file(&path).is_ok() {
                removed.push(fname);
            }
        }
    }
    let _ = fs::remove_file(data_dir.join(STATE_FILE));
    json!({
        "ok": true,
        "removed": removed,
        "count": removed.len(),
        "dir": local_dir.to_string_lossy(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    /// Root with a bundled `emulator_defs` set plus an empty data directory.
    fn fixture() -> (TempDir, PathBuf, PathBuf) {
        let tmp = tempfile::tempdir().expect("tempdir");
        let root = tmp.path().join("root");
        let data = tmp.path().join("data");
        fs::create_dir_all(root.join("emulator_defs")).expect("bundled dir");
        fs::create_dir_all(&data).expect("data dir");
        for name in ["dolphin-gamecube.yaml", "pcsx2-ps2.yaml"] {
            fs::write(root.join("emulator_defs").join(name), "emulator_id: test\n")
                .expect("bundled definition");
        }
        (tmp, root, data)
    }

    fn write_def(dir: &Path, name: &str) {
        fs::create_dir_all(dir).expect("defs dir");
        fs::write(dir.join(name), "emulator_id: test\n").expect("definition");
    }

    /// Build a `.tar.gz` holding `members` as `(name, contents)`.
    fn tar_gz(members: &[(&str, Vec<u8>)]) -> Vec<u8> {
        use flate2::Compression;
        use flate2::write::GzEncoder;
        use std::io::Write;

        let mut tar_bytes = Vec::new();
        {
            let mut builder = tar::Builder::new(&mut tar_bytes);
            for (name, body) in members {
                let mut header = tar::Header::new_gnu();
                header.set_size(body.len() as u64);
                header.set_mode(0o644);
                header.set_cksum();
                builder
                    .append_data(&mut header, name, body.as_slice())
                    .unwrap();
            }
            builder.finish().unwrap();
        }
        let mut encoder = GzEncoder::new(Vec::new(), Compression::fast());
        encoder.write_all(&tar_bytes).unwrap();
        encoder.finish().unwrap()
    }

    #[test]
    fn read_pack_caps_the_decompressed_stream() {
        // RH-128: non-`.yaml` members are skipped with `continue`, so the gzip stream
        // was walked without any total-decompressed bound (a gzip bomb).
        let pack = tar_gz(&[
            ("padding.bin", vec![0u8; 256 * 1024]),
            ("community.yaml", b"emulator_id: test\n".to_vec()),
        ]);
        let parsed = read_pack(&pack).expect("a small pack still parses");
        assert!(parsed.contains_key("community.yaml"));

        let err = read_pack_with_limit(&pack, 4096)
            .expect_err("a pack larger than the decompressed cap must be refused");
        assert!(
            matches!(err, DefsUpdateError::Definition(_)),
            "unexpected error: {err}"
        );
    }

    #[test]
    fn status_reports_the_shape_static_defs_js_reads() {
        let (_tmp, root, data) = fixture();
        let local = local_defs_dir(&data);
        write_def(&local, "community.yaml");
        write_def(&local, "dolphin-gamecube.yaml");
        write_def(&local, "extra.yaml");
        // A local file shadowing a bundled name the channel does not own.
        write_def(&local, "pcsx2-ps2.yaml");
        write_state(
            &data,
            &json!({
                "version": "2026.02",
                "installed": ["community.yaml", "dolphin-gamecube.yaml"],
                "kept_local": ["extra.yaml"],
            }),
        )
        .expect("state file");

        let value = status(&root, &data);

        assert_eq!(value["ok"], json!(true));
        assert_eq!(value["version"], json!("2026.02"));
        assert_eq!(value["dir"], json!(local.to_string_lossy()));
        assert_eq!(
            value["installed"],
            json!(["community.yaml", "dolphin-gamecube.yaml"])
        );
        assert_eq!(value["kept_local"], json!(["extra.yaml"]));
        assert_eq!(
            value["local_definitions"],
            json!([
                "community.yaml",
                "dolphin-gamecube.yaml",
                "extra.yaml",
                "pcsx2-ps2.yaml"
            ])
        );
        assert_eq!(
            value["bundled_definitions"],
            json!(["dolphin-gamecube.yaml", "pcsx2-ps2.yaml"])
        );
        // Only a local file that shadows a bundled name and is not channel
        // owned counts as a hand edit.
        assert_eq!(value["locally_modified"], json!(["pcsx2-ps2.yaml"]));
        // The pre-3.2.1 keys the frontend never read are gone.
        assert!(value.get("pack_version").is_none());
        assert!(value.get("user_owned").is_none());
    }

    #[test]
    fn status_reads_the_legacy_pack_version_key() {
        let (_tmp, root, data) = fixture();
        write_state(&data, &json!({ "pack_version": "abc123", "installed": [] }))
            .expect("state file");

        assert_eq!(status(&root, &data)["version"], json!("abc123"));
    }

    #[test]
    fn check_payload_flags_a_newer_pack() {
        let value = check_payload("2.0.0", &json!({"version": "3.0.0", "notes": "hi"}));

        assert_eq!(value["ok"], json!(true));
        assert_eq!(value["version"], json!("3.0.0"));
        assert_eq!(value["installed_version"], json!("2.0.0"));
        assert_eq!(value["update_available"], json!(true));
        assert_eq!(value["notes"], json!("hi"));
    }

    #[test]
    fn check_payload_reports_an_installed_pack_as_up_to_date() {
        let value = check_payload("3.0.0", &json!({"version": "3.0.0"}));

        assert_eq!(value["ok"], json!(true));
        assert_eq!(value["installed_version"], json!("3.0.0"));
        assert_eq!(value["update_available"], json!(false));
        assert_eq!(value["notes"], json!(""));
    }

    #[test]
    fn check_payload_truncates_notes_to_the_python_limit() {
        let long = "x".repeat(600);
        let value = check_payload("2.0.0", &json!({"version": "3.0.0", "notes": long}));

        assert_eq!(value["notes"].as_str().map(str::len), Some(500));
    }

    #[test]
    fn check_failure_carries_the_message_the_frontend_renders() {
        let value = check_failure(
            "2.0.0",
            "Could not reach the definition index: HTTP 404 Not Found",
        );

        assert_eq!(value["ok"], json!(false));
        assert_eq!(value["installed_version"], json!("2.0.0"));
        assert!(
            value["error"]
                .as_str()
                .expect("error string")
                .contains("404"),
            "a 404 must stay recognizable as an unpublished channel"
        );
        // `message` was the key JS never read, which left #defsInstall stuck.
        assert!(value.get("message").is_none());
    }

    #[test]
    fn install_payload_carries_the_lists_the_frontend_counts() {
        let value = install_payload(
            "3.0.0",
            &["new.yaml".to_owned()],
            &["refreshed.yaml".to_owned()],
            &["mine.yaml".to_owned()],
            Path::new("/data/emulator_defs"),
        );

        assert_eq!(value["ok"], json!(true));
        assert_eq!(value["version"], json!("3.0.0"));
        assert_eq!(value["installed"], json!(["new.yaml"]));
        assert_eq!(value["updated"], json!(["refreshed.yaml"]));
        assert_eq!(value["kept_local"], json!(["mine.yaml"]));
        // Backwards-compatible alias of kept_local.
        assert_eq!(value["skipped_user_owned"], json!(["mine.yaml"]));
        assert_eq!(value["dir"], json!("/data/emulator_defs"));
    }
}
