//! Layered ROM platform detection and archive member inspection (issue #101).
//!
//! Mirrors `pkg/parity/parity_rom_detect.py`: delegates header sniffing, folder
//! hints, and filename tag/serial matching to `openbox_emulators::defs::rom_detect`
//! and adds `.zip` / `.7z` / `.rar` member inspection via `openbox_io::archives`.

use std::cmp::Ordering;
use std::collections::HashMap;
use std::path::{Path, PathBuf};

use openbox_emulators::defs::rom_detect::{
    self, ARCADE, PSP, SniffOutcome, console_rom_platform, cue_targets_from_text, hints_for,
    in_arcade_folder, is_cascade_extension, longest_or_last_extension, m3u_targets_from_text,
    sniff_bytes,
};
use openbox_io::archives::{list_archive_members, read_zip_member_prefix};

pub const ARCHIVE_EXTENSIONS: &[&str] = &["zip", "7z", "rar"];

const SIDECAR_EXTENSIONS: &[&str] = &[
    "txt", "nfo", "diz", "md", "jpg", "jpeg", "png", "gif", "bmp", "pdf", "srm", "sav", "ips",
    "bps", "ups", "cht", "xml", "json",
];

const MAX_SHEET_BYTES: usize = 64 * 1024;
const MAX_ZIP_PROBE_BYTES: usize = 1024 * 1024;
const MAX_SHEET_DEPTH: usize = 3;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DetectionResult {
    pub platform: String,
    pub archive_member: Option<String>,
    pub extract_archive: bool,
    pub reason: String,
}

impl DetectionResult {
    fn plain(platform: impl Into<String>, reason: impl Into<String>) -> Self {
        Self {
            platform: platform.into(),
            archive_member: None,
            extract_archive: false,
            reason: reason.into(),
        }
    }

    fn archived(
        platform: impl Into<String>,
        member: impl Into<String>,
        reason: impl Into<String>,
    ) -> Self {
        Self {
            platform: platform.into(),
            archive_member: Some(member.into()),
            extract_archive: true,
            reason: reason.into(),
        }
    }
}

#[derive(Debug, Clone, Copy)]
pub struct DetectOptions {
    pub inspect_archives: bool,
}

impl Default for DetectOptions {
    fn default() -> Self {
        Self {
            inspect_archives: true,
        }
    }
}

pub fn is_archive_name(name: &str) -> bool {
    let ext = longest_or_last_extension(name);
    ARCHIVE_EXTENSIONS.contains(&ext.as_str())
}

pub fn is_ambiguous_name(name: &str) -> bool {
    let ext = longest_or_last_extension(name);
    is_cascade_extension(&ext)
}

fn is_sidecar(member: &str) -> bool {
    let lower = member.to_ascii_lowercase();
    if lower.ends_with(".p8.png") {
        return false;
    }
    let ext = Path::new(&lower)
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("");
    SIDECAR_EXTENSIONS.contains(&ext)
}

fn natural_cmp(a: &str, b: &str) -> Ordering {
    let mut ai = a.as_bytes();
    let mut bi = b.as_bytes();
    while !ai.is_empty() && !bi.is_empty() {
        if ai[0].is_ascii_digit() && bi[0].is_ascii_digit() {
            let a_end = ai
                .iter()
                .position(|c| !c.is_ascii_digit())
                .unwrap_or(ai.len());
            let b_end = bi
                .iter()
                .position(|c| !c.is_ascii_digit())
                .unwrap_or(bi.len());
            let an = std::str::from_utf8(&ai[..a_end]).unwrap_or("0");
            let bn = std::str::from_utf8(&bi[..b_end]).unwrap_or("0");
            let av = an.parse::<u128>().unwrap_or(0);
            let bv = bn.parse::<u128>().unwrap_or(0);
            let ord = av.cmp(&bv).then_with(|| a_end.cmp(&b_end));
            if ord != Ordering::Equal {
                return ord;
            }
            ai = &ai[a_end..];
            bi = &bi[b_end..];
        } else {
            let ord = ai[0].to_ascii_lowercase().cmp(&bi[0].to_ascii_lowercase());
            if ord != Ordering::Equal {
                return ord;
            }
            ai = &ai[1..];
            bi = &bi[1..];
        }
    }
    ai.len().cmp(&bi.len())
}

fn member_rank(member: &str) -> u8 {
    match longest_or_last_extension(member).as_str() {
        "m3u" => 0,
        "cue" => 1,
        "gdi" => 2,
        "bin" | "rom" => 4,
        _ => 3,
    }
}

/// Pick the best console ROM member inside an archive, or `None` for an arcade set.
pub fn choose_archive_member(members: &[String]) -> Result<Option<String>, &'static str> {
    let candidates: Vec<&String> = members.iter().filter(|m| !is_sidecar(m)).collect();
    if candidates.is_empty() {
        return Ok(None);
    }
    let chips = candidates
        .iter()
        .filter(|m| matches!(longest_or_last_extension(m).as_str(), "bin" | "rom"))
        .count();
    let has_sheet = candidates
        .iter()
        .any(|m| matches!(longest_or_last_extension(m).as_str(), "cue" | "m3u"));
    if chips > 4 && !has_sheet {
        return Err("arcade-chip-dumps");
    }
    let mut recognized: Vec<&String> = candidates
        .into_iter()
        .filter(|m| console_rom_platform(&longest_or_last_extension(m)).is_some())
        .collect();
    if recognized.is_empty() {
        return Err("arcade-set");
    }
    recognized.sort_by(|a, b| {
        member_rank(a)
            .cmp(&member_rank(b))
            .then_with(|| a.matches('/').count().cmp(&b.matches('/').count()))
            .then_with(|| natural_cmp(a, b))
    });
    Ok(Some(recognized[0].clone()))
}

fn resolve_zip_member_by_rel(
    by_lower: &HashMap<String, &String>,
    base_dir: &str,
    raw_ref: &str,
) -> Option<String> {
    let joined = if base_dir.is_empty() {
        raw_ref.replace('\\', "/")
    } else {
        format!("{base_dir}/{}", raw_ref.replace('\\', "/"))
    };
    let mut parts = Vec::new();
    for part in joined.split('/') {
        match part {
            "" | "." => continue,
            ".." => {
                parts.pop();
            }
            other => parts.push(other),
        }
    }
    let key = parts.join("/").to_ascii_lowercase();
    by_lower.get(&key).map(|s| (*s).clone())
}

fn sniff_zip_member_sheet(
    archive: &Path,
    by_lower: &HashMap<String, &String>,
    member: &str,
    ext: &str,
    depth: usize,
) -> Option<String> {
    if depth > MAX_SHEET_DEPTH {
        return None;
    }
    let (bytes, _) = read_zip_member_prefix(archive, member, MAX_SHEET_BYTES).ok()?;
    let text = String::from_utf8_lossy(&bytes);
    let refs = if ext == "cue" {
        cue_targets_from_text(&text)
    } else {
        m3u_targets_from_text(&text)
    };
    let base_dir = member.rsplit_once('/').map(|(d, _)| d).unwrap_or("");
    for r in refs.into_iter().take(4) {
        let Some(target) = resolve_zip_member_by_rel(by_lower, base_dir, &r) else {
            continue;
        };
        let target_ext = longest_or_last_extension(&target);
        if matches!(target_ext.as_str(), "cue" | "m3u") {
            if let Some(p) =
                sniff_zip_member_sheet(archive, by_lower, &target, &target_ext, depth + 1)
            {
                return Some(p);
            }
        } else if is_cascade_extension(&target_ext) {
            if let Ok((prefix, size)) =
                read_zip_member_prefix(archive, &target, MAX_ZIP_PROBE_BYTES)
            {
                match sniff_bytes(&prefix, &target_ext, size) {
                    SniffOutcome::Platform(p) => return Some(p),
                    SniffOutcome::DefaultPsp => return Some(PSP.to_owned()),
                    SniffOutcome::Unknown => {}
                }
            }
        } else if let Some(p) = console_rom_platform(&target_ext)
            && !p.is_empty()
        {
            return Some(p.to_owned());
        }
    }
    None
}

fn detect_archive(path: &Path, plat_map: &HashMap<String, String>) -> DetectionResult {
    let ext = longest_or_last_extension(&path.to_string_lossy());
    let fallback = plat_map
        .get(&format!(".{ext}"))
        .cloned()
        .unwrap_or_else(|| ARCADE.to_owned());
    if in_arcade_folder(path) {
        return DetectionResult::plain(ARCADE, "arcade-folder");
    }
    let members = match list_archive_members(path) {
        Ok(m) if !m.is_empty() => m,
        _ => {
            let reason = if fallback == ARCADE {
                "arcade-empty"
            } else {
                "archive-unreadable"
            };
            return DetectionResult::plain(fallback, reason);
        }
    };
    let member = match choose_archive_member(&members) {
        Ok(Some(m)) => m,
        Ok(None) => return DetectionResult::plain(ARCADE, "arcade-empty"),
        Err(reason) => return DetectionResult::plain(ARCADE, reason),
    };
    let member_ext = longest_or_last_extension(&member);
    if !is_cascade_extension(&member_ext) {
        let platform = console_rom_platform(&member_ext)
            .filter(|p| !p.is_empty())
            .map(ToOwned::to_owned)
            .or_else(|| plat_map.get(&format!(".{member_ext}")).cloned())
            .unwrap_or_default();
        return DetectionResult::archived(platform, member, "archive-member");
    }
    let member_name = member.rsplit('/').next().unwrap_or(&member);
    let archive_name = path.file_name().and_then(|n| n.to_str()).unwrap_or("");
    let mut default_psp = false;
    if ext == "zip" {
        if matches!(member_ext.as_str(), "cue" | "m3u") {
            let by_lower: HashMap<String, &String> = members
                .iter()
                .map(|m| (m.to_ascii_lowercase(), m))
                .collect();
            if let Some(p) = sniff_zip_member_sheet(path, &by_lower, &member, &member_ext, 0) {
                return DetectionResult::archived(p, member, "archive-sheet");
            }
        } else if let Ok((prefix, size)) =
            read_zip_member_prefix(path, &member, MAX_ZIP_PROBE_BYTES)
        {
            match sniff_bytes(&prefix, &member_ext, size) {
                SniffOutcome::Platform(p) => {
                    return DetectionResult::archived(p, member, "archive-header");
                }
                SniffOutcome::DefaultPsp => default_psp = true,
                SniffOutcome::Unknown => {}
            }
        }
    }
    if let Some(found) = hints_for(path, &member_ext, &[member_name, archive_name]) {
        return DetectionResult::archived(
            found.platform,
            member,
            format!("archive-{}", found.reason),
        );
    }
    if default_psp {
        return DetectionResult::archived(PSP, member, "archive-header-default");
    }
    if member_ext == "bin" {
        return DetectionResult::plain(ARCADE, "arcade-unresolved-bin");
    }
    DetectionResult::archived("", member, "archive-unresolved")
}

/// Detect one ROM's platform (and inner archive member, when applicable).
///
/// For ambiguous disc formats that no layer decides, `platform` is `""` so the
/// caller preserves its own fallback (`"Disc image"` in `folder_import`, or
/// ambiguity picker in `setup_preview`).
pub fn detect_rom_platform(
    path: &Path,
    plat_map: &HashMap<String, String>,
    opts: DetectOptions,
) -> DetectionResult {
    let name = path.file_name().and_then(|n| n.to_str()).unwrap_or("");
    let ext = longest_or_last_extension(name);
    if ARCHIVE_EXTENSIONS.contains(&ext.as_str()) {
        if !opts.inspect_archives {
            let platform = plat_map
                .get(&format!(".{ext}"))
                .cloned()
                .unwrap_or_default();
            return DetectionResult::plain(platform, "extension");
        }
        return detect_archive(path, plat_map);
    }
    if is_cascade_extension(&ext) {
        return match rom_detect::detect_disc_platform(path) {
            Some(found) => DetectionResult::plain(found.platform, found.reason),
            None => DetectionResult::plain("", "unresolved"),
        };
    }
    let platform = plat_map
        .get(&format!(".{ext}"))
        .cloned()
        .unwrap_or_default();
    let reason = if platform.is_empty() {
        "unknown"
    } else {
        "extension"
    };
    DetectionResult::plain(platform, reason)
}

/// Return the effective extension (dotted lowercase) for `platform_options_for_extension`,
/// using the archive member suffix when one was selected.
pub fn effective_options_extension(path: &Path, archive_member: Option<&str>) -> String {
    let target = archive_member
        .filter(|m| !m.is_empty())
        .unwrap_or_else(|| path.file_name().and_then(|n| n.to_str()).unwrap_or(""));
    let ext = longest_or_last_extension(target);
    if ext.is_empty() {
        String::new()
    } else {
        format!(".{ext}")
    }
}

/// Helper for `sheet_platform`: resolve a cue/m3u sheet's target path through `detect_rom_platform`.
pub fn detect_sheet_target(
    sheet: &Path,
    targets: &[PathBuf],
    plat_map: &HashMap<String, String>,
) -> Option<String> {
    if let Some(found) = rom_detect::detect_disc_platform(sheet) {
        return Some(found.platform);
    }
    for target in targets.iter().take(4) {
        let name = target.file_name().and_then(|n| n.to_str()).unwrap_or("");
        let ext = longest_or_last_extension(name);
        if is_cascade_extension(&ext) {
            if let Some(found) = rom_detect::detect_disc_platform(target) {
                return Some(found.platform);
            }
        } else if let Some(p) = plat_map.get(&format!(".{ext}")) {
            return Some(p.clone());
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs::{self, File};
    use std::io::Write;
    use tempfile::tempdir;

    fn sample_map() -> HashMap<String, String> {
        HashMap::from([
            (".zip".to_owned(), "Arcade".to_owned()),
            (".7z".to_owned(), "Arcade".to_owned()),
            (".gba".to_owned(), "Game Boy Advance".to_owned()),
            (".sfc".to_owned(), "SNES".to_owned()),
            (".iso".to_owned(), "Disc image".to_owned()),
            (".bin".to_owned(), "PlayStation".to_owned()),
            (".cue".to_owned(), "Disc image".to_owned()),
            (".p8.png".to_owned(), "PICO-8".to_owned()),
        ])
    }

    fn write_zip(path: &Path, entries: &[(&str, &[u8])]) {
        let file = File::create(path).unwrap();
        let mut zip = zip::ZipWriter::new(file);
        let opts: zip::write::SimpleFileOptions = zip::write::SimpleFileOptions::default();
        for (name, data) in entries {
            zip.start_file(*name, opts).unwrap();
            zip.write_all(data).unwrap();
        }
        zip.finish().unwrap();
    }

    fn make_iso(system_id: &str, root: &[(&str, &[u8])]) -> Vec<u8> {
        let sectors = 24 + root.len();
        let mut logical = vec![vec![0u8; 2048]; sectors];
        let pvd = &mut logical[16];
        pvd[0] = 1;
        pvd[1..6].copy_from_slice(b"CD001");
        let sid = format!("{system_id:<32}");
        pvd[8..40].copy_from_slice(&sid.as_bytes()[..32]);
        let mut rootrec = vec![0u8; 34];
        rootrec[0] = 34;
        rootrec[2..6].copy_from_slice(&20u32.to_le_bytes());
        rootrec[10..14].copy_from_slice(&2048u32.to_le_bytes());
        pvd[156..190].copy_from_slice(&rootrec);
        let mut dir = Vec::new();
        for (i, (name, data)) in root.iter().enumerate() {
            let lba = 21 + i as u32;
            let ident = format!("{name};1");
            let len = 33 + ident.len() + (ident.len() + 1) % 2;
            let mut rec = vec![0u8; len];
            rec[0] = len as u8;
            rec[2..6].copy_from_slice(&lba.to_le_bytes());
            rec[10..14].copy_from_slice(&(data.len() as u32).to_le_bytes());
            rec[32] = ident.len() as u8;
            rec[33..33 + ident.len()].copy_from_slice(ident.as_bytes());
            dir.extend_from_slice(&rec);
            logical[lba as usize][..data.len()].copy_from_slice(data);
        }
        logical[20][..dir.len()].copy_from_slice(&dir);
        logical.concat()
    }

    #[test]
    fn archive_recognizes_console_rom_and_ignores_sidecars() {
        let dir = tempdir().unwrap();
        let zip_path = dir.path().join("Metroid.zip");
        write_zip(
            &zip_path,
            &[
                ("readme.txt", b"info"),
                ("cover.png", b"png"),
                ("Metroid Zero Mission.gba", b"rom"),
            ],
        );
        let res = detect_rom_platform(&zip_path, &sample_map(), DetectOptions::default());
        assert_eq!(res.platform, "Game Boy Advance");
        assert_eq!(
            res.archive_member.as_deref(),
            Some("Metroid Zero Mission.gba")
        );
        assert!(res.extract_archive);

        // inspect_archives = false keeps the extension mapping.
        let skipped = detect_rom_platform(
            &zip_path,
            &sample_map(),
            DetectOptions {
                inspect_archives: false,
            },
        );
        assert_eq!(skipped.platform, "Arcade");
        assert_eq!(skipped.archive_member, None);
        assert!(!skipped.extract_archive);
    }

    #[test]
    fn archive_preserves_mame_sets_and_arcade_folders() {
        let dir = tempdir().unwrap();
        let mame_dir = dir.path().join("mame");
        fs::create_dir_all(&mame_dir).unwrap();
        let in_mame = mame_dir.join("sf2.zip");
        write_zip(&in_mame, &[("sf2.gba", b"weird")]);
        let r1 = detect_rom_platform(&in_mame, &sample_map(), DetectOptions::default());
        assert_eq!(r1.platform, "Arcade");
        assert!(!r1.extract_archive);

        let chips = dir.path().join("pacman.zip");
        write_zip(
            &chips,
            &[
                ("p1.bin", b"1"),
                ("p2.bin", b"2"),
                ("p3.bin", b"3"),
                ("p4.bin", b"4"),
                ("p5.bin", b"5"),
            ],
        );
        let r2 = detect_rom_platform(&chips, &sample_map(), DetectOptions::default());
        assert_eq!(r2.platform, "Arcade");
        assert!(!r2.extract_archive);

        let lone_bin = dir.path().join("chip.zip");
        write_zip(&lone_bin, &[("u1.bin", b"unknown")]);
        let r3 = detect_rom_platform(&lone_bin, &sample_map(), DetectOptions::default());
        assert_eq!(r3.platform, "Arcade");
        assert!(!r3.extract_archive);
    }

    #[test]
    fn archive_prefers_cue_over_bin_and_sniffs_inner_iso() {
        let dir = tempdir().unwrap();
        let psp_zip = dir.path().join("Lumines.zip");
        let psp_iso = make_iso("PSP GAME", &[("PSP_GAME", b"")]);
        write_zip(&psp_zip, &[("Lumines.iso", &psp_iso)]);
        let res = detect_rom_platform(&psp_zip, &sample_map(), DetectOptions::default());
        assert_eq!(res.platform, "PSP");
        assert_eq!(res.archive_member.as_deref(), Some("Lumines.iso"));
        assert!(res.extract_archive);

        let cue_zip = dir.path().join("Ridge.zip");
        let ps1_bin = make_iso(
            "PLAYSTATION",
            &[("SYSTEM.CNF", b"BOOT = cdrom:\\SLUS_000.01;1")],
        );
        write_zip(
            &cue_zip,
            &[
                (
                    "Ridge.cue",
                    b"FILE \"Ridge.bin\" BINARY\n  TRACK 01 MODE2/2352\n",
                ),
                ("Ridge.bin", &ps1_bin),
            ],
        );
        let cue_res = detect_rom_platform(&cue_zip, &sample_map(), DetectOptions::default());
        assert_eq!(cue_res.platform, "PlayStation");
        assert_eq!(cue_res.archive_member.as_deref(), Some("Ridge.cue"));
        assert!(cue_res.extract_archive);
    }

    #[test]
    fn pico8_double_extension_beats_plain_png_sidecar() {
        let dir = tempdir().unwrap();
        let zip_path = dir.path().join("celeste.zip");
        write_zip(
            &zip_path,
            &[("cover.png", b"png"), ("celeste.p8.png", b"cart")],
        );
        let res = detect_rom_platform(&zip_path, &sample_map(), DetectOptions::default());
        assert_eq!(res.platform, "PICO-8");
        assert_eq!(res.archive_member.as_deref(), Some("celeste.p8.png"));
        assert!(res.extract_archive);
    }

    #[test]
    fn unresolved_iso_returns_empty_platform_for_ambiguity_handling() {
        let dir = tempdir().unwrap();
        let iso = dir.path().join("mystery.iso");
        fs::write(&iso, vec![0u8; 4096]).unwrap();
        let res = detect_rom_platform(&iso, &sample_map(), DetectOptions::default());
        assert_eq!(res.platform, "");
        assert!(!res.extract_archive);
    }
}
