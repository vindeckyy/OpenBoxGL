#!/usr/bin/env python3
"""Comprehensive unit and integration tests for OpenBox importers and parallel scanner."""

import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pkg" / "parity"))

from pkg.platform_compat import steam_candidate_roots  # noqa: E402

import importers
from arcade import import_arcade, parse_catalog, zip_members
from importers import (
    import_heroic,
    import_lutris,
    import_steam,
    json_records,
    steam_command,
    steam_libraries,
    steam_roots,
    vdf_values,
)
from pkg.parity.parity_import import (
    _disc_base,
    _parallel_scandir,
    dedupe_ranked_imports,
    detect_dependencies,
    generate_m3u,
    group_multi_disc,
    import_multi_platform,
    import_rpcs3_hdd,
    import_scummvm,
    import_vita3k,
    parse_cue,
    parse_m3u,
)


class ImportersUnitTests(unittest.TestCase):
    def test_vdf_values(self):
        self.assertEqual(vdf_values('"appid" "42"\n"name" "Real Game"'), {"appid": "42", "name": "Real Game"})
        self.assertEqual(vdf_values(""), {})

    @unittest.skipUnless(sys.platform == "darwin", "macOS launches Steam through the steam:// URL scheme")
    def test_steam_launches_through_the_url_scheme(self):
        binary, command = steam_command(roots=[Path("/Applications/Steam.app")], opener="/usr/bin/open")
        self.assertEqual(binary, "/usr/bin/open")
        self.assertIn("steam://rungameid/{app_id}", command)

    @unittest.skipUnless(sys.platform == "darwin", "macOS launches Steam through the steam:// URL scheme")
    def test_steam_without_an_installation_is_refused(self):
        with self.assertRaises(FileNotFoundError):
            steam_command(roots=[], opener="/usr/bin/open")

    @unittest.skipUnless(sys.platform == "darwin", "Heroic has no macOS build")
    def test_heroic_import_is_refused_on_macos(self):
        with self.assertRaises(FileNotFoundError):
            import_heroic(Path("/tmp"))

    @unittest.skipIf(sys.platform != "linux", "the Flatpak and xdg-open fallbacks are Linux-only")
    def test_steam_flatpak_fallback(self):
        failed = type("Result", (), {"returncode": 1, "stdout": "", "stderr": ""})()

        def which(name):
            if name == "flatpak":
                return "/usr/bin/flatpak"
            if name == "xdg-open":
                return "/usr/bin/xdg-open"
            return None

        with mock.patch.object(importers.shutil, "which", side_effect=which), \
             mock.patch.object(importers.subprocess, "run", return_value=failed):
            binary, command = steam_command()
        self.assertIn("xdg-open", command)
        self.assertEqual(binary, "/usr/bin/xdg-open")

    def test_lutris_flatpak_fallback(self):
        failed = type("Result", (), {"returncode": 1, "stdout": "", "stderr": ""})()

        def which(name):
            if name == "flatpak":
                return "/usr/bin/flatpak"
            return None

        with mock.patch.object(importers.shutil, "which", side_effect=which), \
             mock.patch.object(importers.subprocess, "run", return_value=failed):
            with self.assertRaises(FileNotFoundError):
                import_lutris(Path("/tmp"), run=lambda *args, **kwargs: failed, which=which)

    @unittest.skipIf(sys.platform != "linux", "the Steam, Heroic, and Lutris layouts here are the Linux ones")
    def test_steam_heroic_lutris_import_e2e(self):
        with tempfile.TemporaryDirectory() as directory:
            dir_path = Path(directory)
            steamapps = dir_path / ".local/share/Steam/steamapps"
            steamapps.mkdir(parents=True)
            (steamapps / "appmanifest_42.acf").write_text('"AppState"\n{\n"appid" "42"\n"name" "Real Game"\n"installdir" "RealGame"\n}', encoding="utf-8")
            games = import_steam(dir_path)
            self.assertEqual(len(games), 1)
            self.assertEqual(games[0]["steam_app_id"], "42")
            self.assertTrue(games[0]["launch"])

            heroic = dir_path / ".config/heroic"
            (heroic / "legendaryConfig/legendary").mkdir(parents=True)
            (heroic / "gog_store").mkdir()
            (heroic / "nile_config").mkdir()
            (heroic / "legendaryConfig/legendary/installed.json").write_text('{"epic-id":{"title":"Epic Game","install_path":"/games/epic"}}', encoding="utf-8")
            (heroic / "gog_store/installed.json").write_text('{"gog-id":{"title":"GOG Game","install_path":"/games/gog"}}', encoding="utf-8")
            (heroic / "nile_config/installed.json").write_text('{"amazon-id":{"title":"Amazon Game","install_path":"/games/amazon"}}', encoding="utf-8")
            heroic_games = import_heroic(dir_path)
            self.assertEqual({game["source"] for game in heroic_games}, {"Epic", "GOG", "Amazon"})
            self.assertTrue(all("heroic://launch/" in game["launch"] for game in heroic_games))

            class Result:
                stdout = '[{"id":7,"name":"EA Game","installed":true,"service":"ea app","runner":"wine"}]'

            lutris_games = import_lutris(
                dir_path,
                run=lambda *args, **kwargs: Result(),
                which=lambda name: "/usr/bin/lutris" if name == "lutris" else None,
            )
            self.assertEqual(len(lutris_games), 1)
            self.assertEqual(lutris_games[0]["source"], "EA")
            self.assertIn("lutris:rungameid/{lutris_id}", lutris_games[0]["launch"])

    def test_steam_libraries_and_json_records(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            steam_root = steam_candidate_roots(root)[0]
            (steam_root / "steamapps").mkdir(parents=True)
            (steam_root / "steamapps/libraryfolders.vdf").write_text(f'"libraryfolders"\n{{\n"0"\n{{\n"path" "{steam_root}"\n}}\n}}', encoding="utf-8")
            roots = steam_roots(root)
            self.assertEqual(len(roots), 1)
            libs = steam_libraries(steam_root)
            self.assertEqual(len(libs), 1)

            json_file = root / "test.json"
            json_file.write_text('{"g1": {"name": "Test"}}', encoding="utf-8")
            records = json_records(json_file)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0][1]["name"], "Test")

            # Nonexistent json returns empty
            self.assertEqual(json_records(root / "missing.json"), [])


class ParallelScannerAndDiscTests(unittest.TestCase):
    def test_parallel_scanner_correctness(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Create nested directory tree
            (root / "nes").mkdir()
            (root / "snes" / "rpg").mkdir(parents=True)
            (root / "psx" / "multi").mkdir(parents=True)
            (root / "ignored").mkdir()

            # Create files
            (root / "nes" / "mario.nes").write_bytes(b"NES\x1a")
            (root / "nes" / "zelda.NES").write_bytes(b"NES\x1a")
            (root / "snes" / "rpg" / "chrono.smc").write_bytes(b"SNES")
            (root / "psx" / "multi" / "ff7 (Disc 1).chd").write_bytes(b"CHD")
            (root / "psx" / "multi" / "ff7 (Disc 2).chd").write_bytes(b"CHD")
            (root / "ignored" / "readme.txt").write_text("readme", encoding="utf-8")
            (root / "ignored" / "game.bin").write_bytes(b"BIN")

            exts = {".nes", ".smc", ".chd"}
            scanned = _parallel_scandir(root, exts)

            # Sequential comparison
            seq_found = sorted(
                path for path in root.rglob("*")
                if path.is_file() and path.suffix.casefold() in exts
            )
            self.assertEqual(len(scanned), len(seq_found))
            self.assertEqual([p.name.casefold() for p in scanned], [p.name.casefold() for p in seq_found])

    def test_parallel_scanner_resilience(self):
        with self.assertRaises(ValueError):
            _parallel_scandir("/nonexistent/directory/path/here", {".nes"})

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "valid.nes").write_bytes(b"NES")
            # Create broken symlink
            broken = root / "broken.nes"
            try:
                broken.symlink_to(root / "does_not_exist.nes")
            except OSError:
                pass
            scanned = _parallel_scandir(root, {".nes"})
            # Should safely skip broken symlinks
            self.assertTrue(any(p.name == "valid.nes" for p in scanned))

    def test_parallel_scanner_non_utf8_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "normal.chd").write_bytes(b"CHD")
            if os.name == "nt":
                self.skipTest("NTFS rejects invalid-UTF-8 byte names")
            if sys.platform == "darwin":
                self.skipTest("the macOS file system only accepts valid UTF-8 names")
            # A filename that is not valid UTF-8 arrives via surrogateescape.
            fd = os.open(os.fsencode(root) + b"/bad\xff\xfe name.chd", os.O_WRONLY | os.O_CREAT, 0o644)
            os.write(fd, b"CHD")
            os.close(fd)
            scanned = _parallel_scandir(root, {".chd"})
            self.assertEqual(len(scanned), 2)
            # Import must survive the surrogate name without crashing.
            imported = import_multi_platform(root, {".chd"}, {".chd": "Disc image"})
            self.assertEqual(len(imported), 2)

    def test_cue_referenced_bin_is_not_imported_twice(self):
        # A cue sheet and the .bin it names are one game. They land in
        # different platform buckets ("Disc image" vs the adapter's platform),
        # so the ranked-import dedupe cannot merge them -- the bin has to be
        # excluded at the scan, the way an m3u target already is.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Crash Bandicoot.cue").write_bytes(
                b'FILE "Crash Bandicoot.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
            )
            (root / "Crash Bandicoot.bin").write_bytes(b"BIN")
            imported = import_multi_platform(
                root, {".cue", ".bin"}, {".cue": "Disc image", ".bin": "PlayStation"}
            )
            self.assertEqual(1, len(imported))
            self.assertEqual("Crash Bandicoot.cue", Path(imported[0]["path"]).name)

    def test_m3u_referenced_bin_is_not_imported_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Sonic.m3u").write_bytes(b"Sonic.bin\n")
            (root / "Sonic.bin").write_bytes(b"BIN")
            imported = import_multi_platform(
                root, {".m3u", ".bin"}, {".m3u": "Disc image", ".bin": "PlayStation"}
            )
            self.assertEqual(1, len(imported))
            self.assertEqual("Sonic.m3u", Path(imported[0]["path"]).name)

    def test_unreferenced_bin_still_imports(self):
        # Excluding referenced files must not exclude a bin nobody points at.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Standalone.bin").write_bytes(b"BIN")
            imported = import_multi_platform(
                root, {".cue", ".bin"}, {".cue": "Disc image", ".bin": "PlayStation"}
            )
            self.assertEqual(1, len(imported))
            self.assertEqual("Standalone.bin", Path(imported[0]["path"]).name)

    def test_cue_whose_target_is_missing_still_imports(self):
        # A sheet pointing at a file that is not present is still a game.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Ghost.cue").write_bytes(b'FILE "missing.bin" BINARY\n  TRACK 01 MODE1\n')
            imported = import_multi_platform(
                root, {".cue", ".bin"}, {".cue": "Disc image", ".bin": "PlayStation"}
            )
            self.assertEqual(1, len(imported))
            self.assertEqual("Ghost.cue", Path(imported[0]["path"]).name)

    def test_non_binary_cue_sheet_also_suppresses_its_data_file(self):
        # BINARY is the common file type, but MOTOROLA, WAVE and AIFF are all
        # valid and appear in mixed-mode and legacy tooling. Matching only
        # BINARY let those sheets' data file through as a second row.
        for file_type in ("BINARY", "MOTOROLA", "WAVE", "AIFF"):
            with self.subTest(file_type=file_type), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "g.cue").write_text(
                    f'FILE "g.bin" {file_type}\n  TRACK 01 MODE1/2352\n', encoding="utf-8"
                )
                (root / "g.bin").write_bytes(b"BIN")
                imported = import_multi_platform(
                    root, {".cue", ".bin"}, {".cue": "Disc image", ".bin": "PlayStation"}
                )
                self.assertEqual(1, len(imported))
                self.assertEqual("g.cue", Path(imported[0]["path"]).name)

    def test_cue_row_inherits_the_platform_of_the_file_it_names(self):
        # "Disc image" recommends no emulator, so a PlayStation cue left
        # under it offers the user nothing while its .bin maps to a real
        # platform. The m3u branch already inherits the inner file's.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Crash.cue").write_bytes(b'FILE "Crash.bin" BINARY\n  TRACK 01 MODE1/2352\n')
            (root / "Crash.bin").write_bytes(b"BIN")
            imported = import_multi_platform(
                root, {".cue", ".bin"}, {".cue": "Disc image", ".bin": "PlayStation"}
            )
            self.assertEqual(1, len(imported))
            self.assertEqual("PlayStation", imported[0]["platform"])

    def test_cue_without_a_mappable_target_keeps_its_own_platform(self):
        # A sheet whose target maps to nothing must not be rewritten to a
        # blank platform; it keeps the platform the map gives the .cue.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Unknown.cue").write_bytes(b'FILE "Unknown.qqq" BINARY\n  TRACK 01 MODE1\n')
            (root / "Unknown.qqq").write_bytes(b"DATA")
            imported = import_multi_platform(
                root, {".cue", ".qqq"}, {".cue": "Disc image"}
            )
            self.assertEqual(1, len(imported))
            self.assertEqual("Disc image", imported[0]["platform"])

    def test_playlist_absolute_entry_with_dot_dot_still_suppresses_its_target(self):
        # A sheet may name its target with an absolute path carrying ".."
        # segments. The parsers hand absolute entries back verbatim, so those
        # segments have to be normalized on both sides of the comparison or
        # the same game imports twice.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            detour = f"{root / '..' / root.name / 'g.bin'}"
            (root / "g.m3u").write_text(f"{detour}\n", encoding="utf-8")
            (root / "g.bin").write_bytes(b"BIN")
            imported = import_multi_platform(
                root, {".m3u", ".bin"}, {".m3u": "Playlist", ".bin": "PlayStation"}
            )
            self.assertEqual(1, len(imported))
            self.assertEqual("g.m3u", Path(imported[0]["path"]).name)

    def test_playlist_chaining_to_cue_sheets_resolves_the_real_platform(self):
        # Redump-style sets ship Game.m3u alongside Game (Disc N).cue/.bin
        # pairs. Every target is a sheet that maps to "Disc image", which
        # recommends nothing, so the row has to be followed through to the
        # disc image to find the platform the user can actually launch.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Game.m3u").write_text(
                "\n".join(str(root / f"Game (Disc {i}).cue") for i in (1, 2)) + "\n",
                encoding="utf-8",
            )
            for index in (1, 2):
                (root / f"Game (Disc {index}).cue").write_text(
                    f'FILE "Game (Disc {index}).bin" BINARY\n  TRACK 01 MODE1/2352\n',
                    encoding="utf-8",
                )
                (root / f"Game (Disc {index}).bin").write_bytes(b"BIN")
            imported = import_multi_platform(
                root,
                {".m3u", ".cue", ".bin"},
                {".m3u": "Playlist", ".cue": "Disc image", ".bin": "PlayStation"},
            )
            self.assertEqual(1, len(imported))
            self.assertEqual("PlayStation", imported[0]["platform"])

    def test_shipped_playlist_resolves_platform_from_its_target(self):
        # A playlist that was not written by this importer is a group of one
        # once its targets are excluded, so the group's own suffix says
        # nothing about the platform.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Sonic.m3u").write_text("Sonic.bin\n", encoding="utf-8")
            (root / "Sonic.bin").write_bytes(b"BIN")
            imported = import_multi_platform(
                root,
                {".m3u", ".bin"},
                {".m3u": "Playlist", ".bin": "PlayStation"},
            )
            self.assertEqual(1, len(imported))
            self.assertEqual("PlayStation", imported[0]["platform"])

    def test_self_referential_sheet_terminates_without_recursing(self):
        # A sheet naming itself must resolve to its own platform, not spin.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Loop.cue").write_bytes(b'FILE "Loop.cue" BINARY\n  TRACK 01 MODE1\n')
            import_multi_platform(root, {".cue"}, {".cue": "Disc image"})

    def test_group_multi_disc_formats(self):
        formats = [
            ("Final Fantasy VII (Disc 1).chd", "Final Fantasy VII (Disc 2).chd", "Final Fantasy VII"),
            ("Metal Gear Solid [Disk 1].iso", "Metal Gear Solid [Disk 2].iso", "Metal Gear Solid"),
            ("Shenmue_CD1.cue", "Shenmue_CD2.cue", "Shenmue"),
            ("Xenogears - DVD1.iso", "Xenogears - DVD2.iso", "Xenogears"),
            ("Chrono Cross (Side A).bin", "Chrono Cross (Side B).bin", "Chrono Cross"),
            ("Resident Evil 2 Disc 1.gcm", "Resident Evil 2 Disc 2.gcm", "Resident Evil 2"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            all_paths = []
            for d1, d2, _ in formats:
                p1, p2 = root / d1, root / d2
                p1.write_bytes(b"1")
                p2.write_bytes(b"2")
                all_paths.extend([p1, p2])
            single = root / "Super Mario.nes"
            single.write_bytes(b"NES")
            all_paths.append(single)

            groups = group_multi_disc(all_paths)
            multi_groups = [g for g in groups if len(g) > 1]
            single_groups = [g for g in groups if len(g) == 1]
            self.assertEqual(len(multi_groups), len(formats))
            self.assertEqual(len(single_groups), 1)
            self.assertEqual(single_groups[0][0].name, "Super Mario.nes")

    def test_disc_base_and_multi_platform_import(self):
        self.assertEqual(_disc_base(Path("Metal Gear Solid (Disc 1).iso")), "Metal Gear Solid")
        self.assertEqual(_disc_base(Path("Standalone.iso")), "Standalone")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Game (Disc 1).iso").write_bytes(b"ISO1")
            (root / "Game (Disc 2).iso").write_bytes(b"ISO2")
            (root / "Single.iso").write_bytes(b"ISO")

            imported = import_multi_platform(root, {".iso"}, {".iso": "Disc image"})
            self.assertEqual(len(imported), 2)
            multi = next(g for g in imported if g["name"] == "Game")
            self.assertEqual(len(multi["discs"]), 2)

    def test_m3u_cue_parsing_and_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            d1 = root / "Game (Disc 1).cue"
            d2 = root / "Game (Disc 2).cue"
            d1.write_bytes(b"FILE \"Game (Disc 1).bin\" BINARY\n  TRACK 01 MODE1/2352\n")
            d2.write_bytes(b"FILE \"Game (Disc 2).bin\" BINARY\n  TRACK 01 MODE1/2352\n")
            (root / "Game (Disc 1).bin").write_bytes(b"BIN1")
            (root / "Game (Disc 2).bin").write_bytes(b"BIN2")

            m3u_path = generate_m3u([d1, d2], root / "Game.m3u")
            self.assertTrue(m3u_path.is_file())
            parsed = parse_m3u(m3u_path)
            self.assertEqual(len(parsed), 2)
            self.assertEqual(parsed[0].name, "Game (Disc 1).cue")

            cue_parsed = parse_cue(d1)
            self.assertEqual(len(cue_parsed), 1)
            self.assertEqual(cue_parsed[0].name, "Game (Disc 1).bin")

            # Malformed M3U handling
            bad_m3u = root / "bad.m3u"
            bad_m3u.write_bytes(b"# comment\n\xff\xfe\xfa\nrelative_game.chd\n")
            entries = parse_m3u(bad_m3u)
            self.assertTrue(any("relative_game.chd" in str(e) for e in entries))

    def test_dedupe_ranked_imports_fast(self):
        additions = [
            {"name": "Chrono Trigger (USA)", "platform": "SNES", "path": "/roms/ct_usa.smc"},
            {"name": "Chrono Trigger (Japan)", "platform": "SNES", "path": "/roms/ct_jap.smc"},
            {"name": "Super Mario World", "platform": "SNES", "path": "/roms/smw.smc"},
        ]
        with mock.patch("pkg.parity.parity_premium.rank_rom_group", side_effect=lambda paths: paths):
            deduped = dedupe_ranked_imports(additions)
        self.assertEqual(len(deduped), 2)
        ct = next(item for item in deduped if "chrono" in item["name"].casefold())
        self.assertIn("version_candidates", ct)

    def test_scummvm_rpcs3_vita3k_importers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scumm_dir = root / ".config/scummvm"
            scumm_dir.mkdir(parents=True)
            (scumm_dir / "scummvm.ini").write_text("[monkey]\ndescription=The Secret of Monkey Island\npath=/games/monkey\n", encoding="utf-8")
            scumm_games = import_scummvm(root)
            self.assertEqual(len(scumm_games), 1)
            self.assertEqual(scumm_games[0]["name"], "The Secret of Monkey Island")

            # RPCS3 HDD import
            rpcs3_dir = root / ".config/rpcs3/dev_hdd0/game/NPUB30001"
            rpcs3_dir.mkdir(parents=True)
            (rpcs3_dir / "PARAM.SFO").write_bytes(b"\x00PSF" + b"\x00" * 30)
            rpcs3_games = import_rpcs3_hdd(root)
            self.assertEqual(len(rpcs3_games), 1)

            # Vita3K import
            vita_dir = root / ".config/Vita3K/ux0/app/PCSB00001/sce_sys"
            vita_dir.mkdir(parents=True)
            (vita_dir / "param.sfo").write_bytes(b"\x00PSF" + b"\x00" * 30)
            vita_games = import_vita3k(root)
            self.assertEqual(len(vita_games), 1)

            # BIOS dependencies
            deps = detect_dependencies("DuckStation", root)
            self.assertTrue("required" in deps)

    def test_vita3k_titles_fall_back_to_the_game_folder_not_sce_sys(self):
        """PP-150: the Vita manifest's parent is literally `sce_sys`."""
        import struct as _struct

        def write_sfo(path, title):
            key = b"TITLE\x00"
            value = title.encode() + b"\x00"
            key_table = 20 + 16
            data_table = key_table + len(key)
            header = b"\x00PSF" + _struct.pack("<I", 0x101) + _struct.pack("<III", key_table, data_table, 1)
            entry = _struct.pack("<HHIII", 0, 0x0204, len(value), len(value), 0)
            path.write_bytes(header + entry + key + value)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app_root = root / ".config/Vita3K/ux0/app"
            # A wrapped TITLE: the newline must not reach the library name.
            wrapped = app_root / "PCSE00001" / "sce_sys"
            wrapped.mkdir(parents=True)
            write_sfo(wrapped / "param.sfo", "Persona 4\nGolden")
            # A malformed manifest falls back to the *game folder*, never "sce_sys".
            broken = app_root / "PCSG00002" / "sce_sys"
            broken.mkdir(parents=True)
            (broken / "param.sfo").write_bytes(b"not an sfo")
            # No manifest at all.
            (app_root / "PCSG00003").mkdir(parents=True)
            names = [game["name"] for game in import_vita3k(root)]
        self.assertEqual(names, ["Persona 4 Golden", "PCSG00002", "PCSG00003"])

    def test_arcade_fast_scan(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pacman.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
            xml_data = io.BytesIO(b"""<mame>
                <machine name="pacman" runnable="yes">
                    <description>Pac-Man (Midway)</description>
                </machine>
            </mame>""")
            catalog = parse_catalog(xml_data)
            self.assertIn("pacman", catalog)

            games = import_arcade(root, command="mame {path}", catalog=catalog)
            self.assertEqual(len(games), 1)
            self.assertEqual(games[0]["name"], "Pac-Man (Midway)")
            self.assertEqual(games[0]["set_type"], "parent")

            members = zip_members(root / "pacman.zip")
            self.assertIsInstance(members, set)

    def test_importer_edge_cases_and_error_handling(self):
        # generate_m3u across drives / roots (ValueError on relative_to)
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
            p1 = Path(d1) / "disc1.chd"
            p1.write_bytes(b"1")
            m3u = Path(d2) / "game.m3u"
            out = generate_m3u([p1], m3u)
            self.assertTrue(out.is_file())
            content = out.read_text(encoding="utf-8")
            self.assertIn(str(p1), content)

        # parse_m3u nonexistent and OSError
        self.assertEqual(parse_m3u("/nonexistent/file.m3u"), [])
        with mock.patch("pathlib.Path.read_text", side_effect=OSError("Read error")):
            self.assertEqual(parse_m3u(Path(__file__)), [])

        # parse_cue nonexistent and OSError
        self.assertEqual(parse_cue("/nonexistent/file.cue"), [])
        with mock.patch("pathlib.Path.read_text", side_effect=OSError("Read error")):
            self.assertEqual(parse_cue(Path(__file__)), [])

        # _parallel_scandir invalid root
        with self.assertRaises(ValueError):
            _parallel_scandir("/nonexistent/directory/123", [".nes"])

        # _parallel_scandir progress callback exception resilience
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "game.nes").write_bytes(b"NES")
            def failing_callback(**kwargs):
                raise RuntimeError("callback explosion")
            found = _parallel_scandir(root, [".nes"], progress_callback=failing_callback)
            self.assertEqual(len(found), 1)

        # steam_roots and libraries with corrupt/missing files
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            libs = steam_libraries(root)
            self.assertEqual(libs, [root])

            # Corrupt manifest in steam
            steamapps = steam_candidate_roots(root)[0] / "steamapps"
            steamapps.mkdir(parents=True)
            (steamapps / "appmanifest_bad.acf").write_bytes(b"\x00\xff")
            games = import_steam(root)
            self.assertEqual(len(games), 0)

        # A steamapps dir the process cannot read reports the path, not silence.
        # (Mocked: chmod semantics for stat-vs-read differ across filesystems.)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            steamapps = steam_candidate_roots(root)[0] / "steamapps"
            steamapps.mkdir(parents=True)
            real_scandir = os.scandir

            def denied(path, *args, **kwargs):
                if Path(path) == steamapps:
                    raise PermissionError(13, "Permission denied", str(path))
                return real_scandir(path, *args, **kwargs)

            errors = []
            with mock.patch.object(os, "scandir", side_effect=denied):
                games = import_steam(root, errors=errors)
            self.assertEqual(games, [])
            self.assertTrue(errors)
            self.assertIn(str(steamapps), errors[0])

        # A stat-able but unreadable libraryfolders.vdf reports the root too.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            steamapps = steam_candidate_roots(root)[0] / "steamapps"
            steamapps.mkdir(parents=True)
            (steamapps / "libraryfolders.vdf").write_text('"path" "x"', encoding="utf-8")
            errors = []
            with mock.patch.object(Path, "read_text", side_effect=PermissionError(13, "denied")):
                games = import_steam(root, errors=errors)
            self.assertEqual(games, [])
            self.assertTrue(errors)

        # json_records nonexistent and corrupt
        self.assertEqual(json_records("/nonexistent/file.json"), [])
        with tempfile.TemporaryDirectory() as directory:
            corrupt = Path(directory) / "corrupt.json"
            corrupt.write_text("{not valid json", encoding="utf-8")
            self.assertEqual(json_records(corrupt), [])

        # arcade catalog error and zip_members bad zip
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bad_zip = root / "bad.zip"
            bad_zip.write_bytes(b"not a zip file")
            # `None` means "not inspectable"; an empty set would claim the archive
            # really has no members (and made every `.7z` clone look "split").
            self.assertIsNone(zip_members(bad_zip))
            self.assertIsNone(zip_members(root / "clone.7z"))

            with self.assertRaises(FileNotFoundError):
                import_arcade(root / "nonexistent")


class MacOSImportNameTests(unittest.TestCase):
    """macOS shows NFC names and hints only the folders upstream documents (ADR 0085)."""

    def test_a_disc_base_name_is_nfc_on_macos(self):
        import unicodedata

        from pkg.parity import parity_import
        import pkg.platform_compat as platform_compat

        decomposed = unicodedata.normalize("NFD", "Café (Disc 1).iso")
        with mock.patch.object(platform_compat, "IS_MACOS", True):
            base = parity_import._disc_base(Path(decomposed))
        self.assertEqual(base, unicodedata.normalize("NFC", "Café"))

    def test_bios_hints_on_macos_name_only_documented_folders(self):
        from pkg.parity import parity_import

        with mock.patch.object(parity_import, "IS_MACOS", True), \
             mock.patch("pathlib.Path.home", return_value=Path("/Users/example")):
            hints = parity_import._get_bios_hints()
        self.assertEqual(
            str(hints["DuckStation"][0][1]),
            str(Path("/Users/example/Library/Application Support/DuckStation/bios")),
        )
        self.assertNotIn("PCSX2", hints)


    @unittest.skipIf(sys.platform != "linux", "the Steam layout here is the Linux one")
    def test_a_steam_app_without_installdir_is_not_reported_installed(self):
        # The empty installdir resolved to steamapps/common itself, which always
        # exists: the game looked installed and shared every other game's folder.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            steamapps = steam_candidate_roots(root)[0] / "steamapps"
            steamapps.mkdir(parents=True)
            (steamapps / "common").mkdir()
            (steamapps / "appmanifest_7.acf").write_text(
                '"AppState"\n{\n"appid" "7"\n"name" "No Install Dir"\n}', encoding="utf-8"
            )
            games = import_steam(root)
        self.assertEqual(len(games), 1)
        self.assertEqual(games[0]["install_dir"], "")
        self.assertFalse(games[0]["store_installed"])

    @unittest.skipIf(sys.platform != "linux", "the Steam layout here is the Linux one")
    def test_steam_discovery_uses_the_caller_supplied_home(self):
        # steam_command() was called without ``home``, so the launch path came
        # from the real user's install roots instead of the supplied one.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            steamapps = steam_candidate_roots(root)[0] / "steamapps"
            steamapps.mkdir(parents=True)
            requested = []

            def fake_steam_command(home=None, roots=None, opener=None):
                requested.append(home)
                return "", "steam -applaunch {app_id}"

            with mock.patch.object(importers, "steam_command", side_effect=fake_steam_command):
                self.assertEqual(import_steam(root), [])
        self.assertEqual(requested, [root])

    def test_lutris_output_with_log_lines_still_imports(self):
        # A leading "[INFO]" line made output.find("[") slice between the log
        # bracket and the JSON's last bracket, which never parses.
        noisy = '[INFO] Starting Lutris\n[WARNING] no wine\n[{"id":7,"name":"EA Game","installed":true,"runner":"wine"}]'
        record = importers._extract_json_document(noisy)
        assert isinstance(record, list) and record[0]["name"] == "EA Game"
        pretty = '[INFO] start\n[\n  {"id": 8, "name": "Pretty"}\n]'
        assert importers._extract_json_document(pretty)[0]["name"] == "Pretty"
        assert importers._extract_json_document('{"games": []}') == {"games": []}
        try:
            importers._extract_json_document("[INFO] nothing here")
        except ValueError as error:
            assert "invalid game list" in str(error)
        else:
            raise AssertionError("output without JSON must be refused")

    def test_windows_heroic_import_runs_with_a_caller_supplied_home(self):
        # ``IS_WINDOWS and home is None`` sent a Windows import with a home down
        # the POSIX branch, which builds an xdg-open Heroic URL that cannot launch.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "AppData" / "Roaming" / "heroic"
            (base / "gog_store").mkdir(parents=True)
            (base / "gog_store" / "installed.json").write_text(
                '{"gog-id": {"title": "GOG Game", "install_path": "C:/Games/GOG", "executable": "game.exe"}}',
                encoding="utf-8",
            )
            with mock.patch.object(importers, "IS_WINDOWS", True), \
                 mock.patch.object(importers, "IS_MACOS", False), \
                 mock.patch.object(importers, "heroic_bases", return_value=[base]), \
                 mock.patch.object(importers, "_import_heroic_windows", return_value=[{"name": "x"}]) as windows:
                games = importers.import_heroic(root)
            windows.assert_called_once_with(root)
        self.assertEqual(games, [{"name": "x"}])

    def test_heroic_launch_uses_the_resolved_opener(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / ".config" / "heroic"
            (base / "gog_store").mkdir(parents=True)
            (base / "gog_store" / "installed.json").write_text(
                '{"gog-id": {"title": "GOG Game", "install_path": "/games/gog"}}', encoding="utf-8"
            )
            with mock.patch.object(importers, "url_opener_command", return_value="/usr/bin/my-opener"), \
                 mock.patch.object(importers, "IS_WINDOWS", False), \
                 mock.patch.object(importers, "IS_MACOS", False):
                games = importers.import_heroic(root)
        self.assertEqual(len(games), 1)
        self.assertTrue(games[0]["launch"].startswith("/usr/bin/my-opener "), games[0]["launch"])
        self.assertNotIn("xdg-open", games[0]["launch"])


if __name__ == "__main__":
    unittest.main()
