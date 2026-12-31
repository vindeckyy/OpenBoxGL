//! MAME and FinalBurn Neo full-set DAT/XML importer (`arcade.py`).

use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::path::{Path, PathBuf};
use std::process::Command;

use openbox_core::ApiError;
use openbox_platform::{expand_user, join_command, split_command, which};
use quick_xml::Reader;
use quick_xml::events::Event;
use serde_json::{Value, json};

#[derive(Debug, Clone)]
pub struct ArcadeRecord {
    pub name: String,
    pub description: String,
    pub cloneof: String,
    pub players: String,
    pub vertical: bool,
    pub requires_chd: bool,
    pub controls: HashMap<String, String>,
    pub merged_roms: HashSet<String>,
}

/// Input devices MAME may name in a `<control type="..."/>` element that the importer's
/// `skip_inputs` filter understands.
const CONTROL_DEVICES: &[&str] = &[
    "trackball",
    "lightgun",
    "paddle",
    "spinner",
    "keyboard",
    "mouse",
];

fn record_control(attrs: &HashMap<String, String>, rec: &mut ArcadeRecord) {
    let Some(kind) = attrs.get("type").map(|s| s.trim().to_lowercase()) else {
        return;
    };
    if CONTROL_DEVICES.contains(&kind.as_str()) {
        rec.controls.entry(kind).or_insert_with(|| "1".to_owned());
    }
}

fn local_tag(raw: &str) -> &str {
    raw.rsplit(['}', ':']).next().unwrap_or(raw)
}

fn resolve_general_ref(content: &str) -> String {
    if content.starts_with('#') {
        if let Ok(Some(decoded)) = quick_xml::events::BytesRef::new(content).resolve_char_ref() {
            return decoded.to_string();
        }
    } else if let Some(decoded) = quick_xml::escape::resolve_xml_entity(content) {
        return decoded.to_owned();
    }
    format!("&{content};")
}

fn attr_map(e: &quick_xml::events::BytesStart<'_>) -> HashMap<String, String> {
    let mut map = HashMap::new();
    for attr in e.attributes().flatten() {
        let k = attr.key.as_ref().to_owned();
        let v = attr
            .normalized_value(quick_xml::XmlVersion::Implicit1_0)
            .map(|c| c.into_owned())
            .unwrap_or_else(|_| attr.value.as_ref().to_owned());
        map.insert(k, v);
    }
    map
}

pub fn parse_catalog_bytes(data: &[u8]) -> Result<HashMap<String, ArcadeRecord>, ApiError> {
    let text = String::from_utf8_lossy(data);
    let mut reader = Reader::from_str(&text);
    let mut buf = Vec::new();
    let mut catalog = HashMap::new();

    let mut cur: Option<ArcadeRecord> = None;
    let mut skip_machine = false;
    let mut in_desc = false;
    let mut desc_buf = String::new();

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(Event::Start(e)) => {
                let tag = local_tag(e.name().as_ref()).to_owned();
                if matches!(tag.as_str(), "machine" | "game") {
                    let attrs = attr_map(&e);
                    let name = attrs.get("name").map(|s| s.trim()).unwrap_or("").to_owned();
                    let runnable = attrs.get("runnable").map(String::as_str) != Some("no");
                    let isbios = attrs.get("isbios").map(String::as_str) == Some("yes");
                    let isdevice = attrs.get("isdevice").map(String::as_str) == Some("yes");
                    if !name.is_empty() && runnable && !isbios && !isdevice {
                        skip_machine = false;
                        cur = Some(ArcadeRecord {
                            description: name.clone(),
                            name,
                            cloneof: attrs
                                .get("cloneof")
                                .map(|s| s.trim().to_owned())
                                .unwrap_or_default(),
                            players: attrs
                                .get("players")
                                .map(|s| s.trim().to_owned())
                                .unwrap_or_default(),
                            vertical: false,
                            requires_chd: false,
                            controls: HashMap::new(),
                            merged_roms: HashSet::new(),
                        });
                    } else {
                        skip_machine = true;
                        cur = None;
                    }
                } else if !skip_machine && let Some(ref mut rec) = cur {
                    match tag.as_str() {
                        "description" => {
                            in_desc = true;
                            desc_buf.clear();
                        }
                        "display" => {
                            let attrs = attr_map(&e);
                            let rot = attrs.get("rotate").map(|s| s.trim()).unwrap_or("0");
                            let orient = attrs
                                .get("orientation")
                                .map(|s| s.trim().to_lowercase())
                                .unwrap_or_default();
                            // Only 90/270 are a vertical display. `rotate="180"` is an
                            // inverted horizontal screen (a cocktail table, say).
                            if matches!(rot, "90" | "270") || orient == "vertical" {
                                rec.vertical = true;
                            }
                        }
                        "input" => {
                            let attrs = attr_map(&e);
                            if rec.players.is_empty()
                                && let Some(p) = attrs.get("players")
                            {
                                rec.players = p.trim().to_owned();
                            }
                            for k in [
                                "trackball",
                                "lightgun",
                                "paddle",
                                "spinner",
                                "keyboard",
                                "mouse",
                            ] {
                                if let Some(v) = attrs.get(k) {
                                    rec.controls.insert(k.to_owned(), v.clone());
                                }
                            }
                        }
                        // MAME declares input *devices* as `<control type="trackball"/>`
                        // children of `<input>` (since 0.107), not as attributes, so the
                        // attribute-only reader never saw them.
                        "control" => record_control(&attr_map(&e), rec),
                        "disk" => rec.requires_chd = true,
                        "rom" => {
                            let attrs = attr_map(&e);
                            if attrs.get("merge").is_some_and(|s| !s.is_empty())
                                && let Some(rn) = attrs.get("name")
                            {
                                rec.merged_roms.insert(rn.clone());
                            }
                        }
                        _ => {}
                    }
                }
            }
            Ok(Event::Empty(e)) => {
                if !skip_machine && let Some(ref mut rec) = cur {
                    let qname = e.name();
                    let tag = local_tag(qname.as_ref());
                    match tag {
                        "display" => {
                            let attrs = attr_map(&e);
                            let rot = attrs.get("rotate").map(|s| s.trim()).unwrap_or("0");
                            let orient = attrs
                                .get("orientation")
                                .map(|s| s.trim().to_lowercase())
                                .unwrap_or_default();
                            // Only 90/270 are a vertical display. `rotate="180"` is an
                            // inverted horizontal screen (a cocktail table, say).
                            if matches!(rot, "90" | "270") || orient == "vertical" {
                                rec.vertical = true;
                            }
                        }
                        "input" => {
                            let attrs = attr_map(&e);
                            if rec.players.is_empty()
                                && let Some(p) = attrs.get("players")
                            {
                                rec.players = p.trim().to_owned();
                            }
                            for k in [
                                "trackball",
                                "lightgun",
                                "paddle",
                                "spinner",
                                "keyboard",
                                "mouse",
                            ] {
                                if let Some(v) = attrs.get(k) {
                                    rec.controls.insert(k.to_owned(), v.clone());
                                }
                            }
                        }
                        // MAME declares input *devices* as `<control type="trackball"/>`
                        // children of `<input>` (since 0.107), not as attributes, so the
                        // attribute-only reader never saw them.
                        "control" => record_control(&attr_map(&e), rec),
                        "disk" => rec.requires_chd = true,
                        "rom" => {
                            let attrs = attr_map(&e);
                            if attrs.get("merge").is_some_and(|s| !s.is_empty())
                                && let Some(rn) = attrs.get("name")
                            {
                                rec.merged_roms.insert(rn.clone());
                            }
                        }
                        _ => {}
                    }
                }
            }
            Ok(Event::Text(t)) if in_desc => {
                let s = quick_xml::escape::unescape(t.as_ref())
                    .unwrap_or_else(|_| std::borrow::Cow::Borrowed(t.as_ref()));
                desc_buf.push_str(&s);
            }
            Ok(Event::GeneralRef(r)) if in_desc => {
                desc_buf.push_str(&resolve_general_ref(r.as_ref()));
            }
            Ok(Event::End(e)) => {
                let qname = e.name();
                let tag = local_tag(qname.as_ref());
                if tag == "description" && in_desc {
                    in_desc = false;
                    if let Some(ref mut rec) = cur {
                        let d = desc_buf.trim();
                        if !d.is_empty() {
                            rec.description = d.to_owned();
                        }
                    }
                } else if matches!(tag, "machine" | "game") {
                    if let Some(rec) = cur.take() {
                        catalog.insert(rec.name.to_lowercase(), rec);
                    }
                    skip_machine = false;
                }
            }
            Ok(Event::Eof) => break,
            Err(err) => {
                return Err(ApiError::bad_request(format!(
                    "Could not parse arcade DAT/XML: {err}"
                )));
            }
            _ => {}
        }
        buf.clear();
    }
    Ok(catalog)
}

pub fn load_catalog(
    dat_path: &str,
    source: &str,
) -> Result<HashMap<String, ArcadeRecord>, ApiError> {
    if !dat_path.trim().is_empty() {
        let p = expand_user(Path::new(dat_path.trim()));
        if !p.is_file() {
            return Err(ApiError::not_found(
                "The arcade DAT/XML file does not exist.",
            ));
        }
        let data = fs::read(&p).map_err(|e| ApiError::bad_request(e.to_string()))?;
        return parse_catalog_bytes(&data);
    }
    if source != "MAME" {
        return Err(ApiError::not_found(
            "Choose a DAT/XML file, or install MAME so OpenBox can run mame -listxml.",
        ));
    }
    let Some(binary) = which("mame") else {
        return Err(ApiError::not_found(
            "Choose a DAT/XML file, or install MAME so OpenBox can run mame -listxml.",
        ));
    };
    let mut cmd = Command::new(binary);
    cmd.arg("-listxml");
    let out = openbox_platform::run_command_timeout(
        cmd,
        std::time::Duration::from_secs(60),
        256 * 1024 * 1024 + 1,
    )
    .map_err(|_| ApiError::bad_request("MAME could not produce its XML catalog."))?;
    if !out.status.success() {
        return Err(ApiError::bad_request(
            "MAME could not produce its XML catalog.",
        ));
    }
    if out.stdout.len() > 256 * 1024 * 1024 {
        return Err(ApiError::bad_request("MAME catalog is too large."));
    }
    parse_catalog_bytes(&out.stdout)
}

/// The member file names of a `.zip` archive, or `None` when they cannot be listed.
///
/// `None` means "unknown", not "empty": a `.7z` archive used to come back as an empty set,
/// which made every non-merged `.7z` clone look like a `"split"` set.
fn zip_members(path: &Path) -> Option<HashSet<String>> {
    if !path
        .extension()
        .and_then(|e| e.to_str())
        .is_some_and(|e| e.eq_ignore_ascii_case("zip"))
    {
        return None;
    }
    let f = File::open(path).ok()?;
    let archive = zip::ZipArchive::new(f).ok()?;
    Some(
        archive
            .file_names()
            .filter_map(|res| res.ok())
            .filter_map(|name| name.rsplit('/').next().map(ToOwned::to_owned))
            .collect(),
    )
}

pub fn import_arcade(
    folder: &str,
    dat_path: &str,
    command: &str,
    source: &str,
    players: &str,
    skip_chd: bool,
    skip_inputs: &[String],
) -> Result<Vec<Value>, ApiError> {
    let root = expand_user(Path::new(folder));
    if !root.is_dir() {
        return Err(ApiError::not_found("The arcade ROM folder does not exist."));
    }
    let source = if source == "FinalBurn Neo" {
        "FinalBurn Neo"
    } else {
        "MAME"
    };
    let players = players.trim().to_lowercase();
    let players = if players.is_empty() {
        "any".to_owned()
    } else {
        players
    };
    if !matches!(players.as_str(), "any" | "2" | "4") {
        return Err(ApiError::bad_request("Player filter must be any, 2, or 4."));
    }
    let allowed: HashSet<&str> = [
        "trackball",
        "lightgun",
        "paddle",
        "spinner",
        "keyboard",
        "mouse",
    ]
    .into_iter()
    .collect();
    let skip_set: HashSet<String> = skip_inputs
        .iter()
        .map(|s| s.trim().to_lowercase())
        .filter(|s| !s.is_empty())
        .collect();
    for s in &skip_set {
        if !allowed.contains(s.as_str()) {
            return Err(ApiError::bad_request(format!("Unknown input filter: {s}")));
        }
    }

    let mut archives: HashMap<String, PathBuf> = HashMap::new();
    if let Ok(rd) = fs::read_dir(&root) {
        for entry in rd.filter_map(Result::ok) {
            let p = entry.path();
            if p.is_file()
                && let Some(ext) = p.extension().and_then(|e| e.to_str())
                && (ext.eq_ignore_ascii_case("zip") || ext.eq_ignore_ascii_case("7z"))
                && let Some(stem) = p.file_stem().and_then(|s| s.to_str())
            {
                archives.insert(stem.to_lowercase(), p);
            }
        }
    }

    let catalog = load_catalog(dat_path, source)?;
    let cmd = if !command.trim().is_empty() {
        command.to_owned()
    } else {
        let bin_name = if source == "MAME" { "mame" } else { "fbneo" };
        let Some(binary) = which(bin_name) else {
            return Err(ApiError::not_found(format!(
                "{source} is not installed. Enter a launch command for the configured emulator."
            )));
        };
        let bstr = binary.to_string_lossy().into_owned();
        if source == "MAME" {
            join_command(&[
                bstr,
                "-rompath".into(),
                root.to_string_lossy().into_owned(),
                "{rom_name}".into(),
            ])
        } else {
            join_command(&[bstr, "{path}".into()])
        }
    };
    if split_command(&cmd).map(|v| v.is_empty()).unwrap_or(true) {
        return Err(ApiError::bad_request("The arcade launch command is empty."));
    }

    let mut games = Vec::new();
    for (key, rec) in &catalog {
        let own = archives.get(key);
        let parent = if !rec.cloneof.is_empty() {
            archives.get(&rec.cloneof.to_lowercase())
        } else {
            None
        };
        let Some(archive) = own.or(parent) else {
            continue;
        };
        if players != "any" {
            let supported: i64 = rec.players.parse().unwrap_or(0);
            let min_p: i64 = players.parse().unwrap_or(0);
            if supported < min_p {
                continue;
            }
        }
        if skip_chd && rec.requires_chd {
            continue;
        }
        if !skip_set.is_empty()
            && skip_set
                .iter()
                .any(|k| rec.controls.get(k).is_some_and(|v| !v.is_empty()))
        {
            continue;
        }
        let set_type = if !rec.cloneof.is_empty() && own.is_none() {
            "merged"
        } else if !rec.cloneof.is_empty() {
            match own.and_then(|p| zip_members(p)) {
                Some(members) if !rec.merged_roms.is_subset(&members) => "split",
                Some(_) => "non-merged",
                // A `.7z` (or unreadable) archive cannot be inspected, so neither answer
                // can be checked: report the neutral value instead of claiming "split".
                None => "",
            }
        } else {
            "parent"
        };
        games.push(json!({
            "name": rec.description,
            "platform": "Arcade",
            "source": source,
            "collection": source,
            "path": archive.to_string_lossy(),
            "launch": cmd,
            "rom_name": rec.name,
            "clone_of": rec.cloneof,
            "set_type": set_type,
            "players": rec.players,
            "vertical": rec.vertical,
            "requires_chd": rec.requires_chd,
        }));
    }
    Ok(games)
}

#[cfg(test)]
mod tests {
    use super::*;

    const DAT: &str = r#"<?xml version="1.0"?>
<mame>
  <machine name="mk2">
    <description>Mortal Kombat II</description>
    <display rotate="90" orientation="horizontal"/>
    <input players="2">
      <control type="trackball" player="1"/>
      <control type="joy" player="1"/>
    </input>
  </machine>
  <machine name="cocktail">
    <description>Cocktail</description>
    <display rotate="180" orientation="horizontal"/>
    <input players="2"/>
  </machine>
  <machine name="upright">
    <description>Upright</description>
    <display rotate="0" orientation="vertical"/>
  </machine>
</mame>"#;

    #[test]
    fn control_children_and_rotate_are_read_like_mame_writes_them() {
        // RH-153: `<control type="..."/>` children were ignored (so `skip_inputs` filtered
        // nothing), and `rotate="180"` was treated as a vertical display.
        let catalog = parse_catalog_bytes(DAT.as_bytes()).expect("parse");
        let mk2 = catalog.get("mk2").expect("mk2");
        assert!(mk2.vertical, "rotate 90 is vertical");
        assert_eq!(mk2.controls.get("trackball").map(String::as_str), Some("1"));
        assert!(
            !mk2.controls.contains_key("joy"),
            "only filterable devices are recorded: {:?}",
            mk2.controls
        );

        let cocktail = catalog.get("cocktail").expect("cocktail");
        assert!(
            !cocktail.vertical,
            "rotate 180 is an inverted horizontal screen"
        );

        let upright = catalog.get("upright").expect("upright");
        assert!(upright.vertical, "orientation=vertical still wins");
    }

    #[test]
    fn an_uninspectable_archive_is_not_called_split() {
        // RH-153: `zip_members` returned an empty set for a `.7z`, so every non-merged
        // `.7z` clone was classified `"split"`.
        let members = zip_members(Path::new("/tmp/does-not-exist.7z"));
        assert!(members.is_none(), "a .7z cannot be inspected");
    }
}
