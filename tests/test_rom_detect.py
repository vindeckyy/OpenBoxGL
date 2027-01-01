#!/usr/bin/env python3
"""Tests for archive listing, layered ROM platform detection, and preview wiring (#101)."""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

import archives  # noqa: E402
from pkg.parity import parity_rom_detect as rd  # noqa: E402
from pkg.parity.parity_emulator_defs import (  # noqa: E402
    AMBIGUOUS_DISC_EXTENSIONS,
    build_platform_by_extension,
    platform_options_for_extension,
    scan_folder,
)
from pkg.parity.parity_import import import_multi_platform  # noqa: E402
from pkg.parity.parity_setup_preview import classify_candidates, scan_sources  # noqa: E402


# --------------------------------------------------------------------------- synthetic image builders


def _dir_record(name: bytes, lba: int, size: int, flags: int = 0) -> bytes:
    body = bytearray(33 + len(name))
    body[0] = len(body) + (len(name) + 1) % 2
    struct.pack_into("<I", body, 2, lba)
    struct.pack_into(">I", body, 6, lba)
    struct.pack_into("<I", body, 10, size)
    struct.pack_into(">I", body, 14, size)
    body[25] = flags
    body[32] = len(name)
    body[33 : 33 + len(name)] = name
    if len(body) % 2:
        body.append(0)
    return bytes(body)


def _build_iso(
    *,
    system_id: bytes = b"",
    entries: list[tuple[bytes, bytes | None]] = (),
    raw_2352: bool = False,
    data_offset: int = 24,
) -> bytes:
    """Minimal ISO9660 image with PVD at sector 16, root dir at sector 18, files from sector 20."""
    sector_size = 2352 if raw_2352 else 2048
    offset_in_sector = data_offset if raw_2352 else 0
    sync = b"\x00" + b"\xff" * 10 + b"\x00" + b"\x00" * 4

    file_sectors: dict[int, bytes] = {}
    root = bytearray()
    root.extend(_dir_record(b"\x00", 18, 2048, flags=2))
    root.extend(_dir_record(b"\x01", 18, 2048, flags=2))
    next_lba = 20
    for name, payload in entries:
        if payload is None:
            root.extend(_dir_record(name, next_lba, 2048, flags=2))
            next_lba += 1
        else:
            file_sectors[next_lba] = payload
            root.extend(_dir_record(name, next_lba, len(payload), flags=0))
            next_lba += max(1, (len(payload) + 2047) // 2048)

    pvd = bytearray(2048)
    pvd[0:6] = b"\x01CD001"
    pvd[8 : 8 + len(system_id)] = system_id
    pvd[156:190] = _dir_record(b"\x00", 18, 2048, flags=2)[:34]

    image = bytearray(next_lba * sector_size)
    if raw_2352:
        for sector in range(next_lba):
            base = sector * sector_size
            image[base : base + 16] = sync
    image[16 * sector_size + offset_in_sector : 16 * sector_size + offset_in_sector + 2048] = pvd
    root_bytes = bytes(root).ljust(2048, b"\x00")
    image[18 * sector_size + offset_in_sector : 18 * sector_size + offset_in_sector + 2048] = root_bytes
    for lba, payload in file_sectors.items():
        padded = payload.ljust(((len(payload) + 2047) // 2048) * 2048, b"\x00")
        for idx in range(0, len(padded), 2048):
            base = (lba + idx // 2048) * sector_size + offset_in_sector
            image[base : base + 2048] = padded[idx : idx + 2048]
    return bytes(image)


def _build_cso(iso_bytes: bytes, *, block_size: int = 2048, compress: bool = True) -> bytes:
    """Minimal CISO/CSO image wrapping *iso_bytes*."""
    num_blocks = (len(iso_bytes) + block_size - 1) // block_size
    padded = iso_bytes.ljust(num_blocks * block_size, b"\x00")
    data_start = 24 + (num_blocks + 1) * 4
    index_entries: list[int] = []
    chunks = bytearray()
    for i in range(num_blocks):
        block = padded[i * block_size : (i + 1) * block_size]
        pos = data_start + len(chunks)
        if compress:
            comp = zlib.compressobj(level=6, wbits=-15)
            payload = comp.compress(block) + comp.flush()
            index_entries.append(pos)
            chunks.extend(payload)
        else:
            index_entries.append(pos | 0x80000000)
            chunks.extend(block)
    index_entries.append(data_start + len(chunks))
    header = struct.pack("<4sIQIBBH", b"CISO", 24, len(padded), block_size, 1, 0, 0)
    return header + struct.pack(f"<{len(index_entries)}I", *index_entries) + bytes(chunks)


def _build_pbp(fields: dict[str, str]) -> bytes:
    """Minimal PBP holding a PARAM.SFO with string fields."""
    keys = bytearray()
    values = bytearray()
    entries = bytearray()
    for key, value in fields.items():
        key_bytes = key.encode("ascii") + b"\x00"
        val_bytes = value.encode("utf-8") + b"\x00"
        entries.extend(struct.pack("<HHIII", len(keys), 0x0204, len(val_bytes), len(val_bytes), len(values)))
        keys.extend(key_bytes)
        values.extend(val_bytes)
    key_table = 20 + len(entries)
    data_table = key_table + len(keys)
    sfo = struct.pack("<4sIIII", b"\x00PSF", 0x00010100, key_table, data_table, len(fields))
    sfo += bytes(entries) + bytes(keys) + bytes(values)
    sfo_offset = 0x28
    offsets = [sfo_offset, sfo_offset + len(sfo)] + [sfo_offset + len(sfo)] * 6
    return b"\x00PBP" + struct.pack("<I", 0x00010000) + struct.pack("<8I", *offsets) + sfo


# --------------------------------------------------------------------------- tests


class ArchiveListingTests(unittest.TestCase):
    def test_list_zip_members_skips_dirs_and_normalizes(self):
        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "bundle.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("sub/", "")
                zf.writestr("win\\", "")
                zf.writestr("sub\\game.gba", b"rom")
                zf.writestr("../escape.gba", b"bad")
                zf.writestr("readme.txt", b"hi")
            self.assertEqual(archives.list_archive_members(zpath), ["sub/game.gba", "readme.txt"])

    def test_list_corrupt_and_unknown_return_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.zip"
            bad.write_bytes(b"not a zip")
            self.assertEqual(archives.list_archive_members(bad), [])
            other = Path(tmp) / "plain.txt"
            other.write_text("hi", encoding="utf-8")
            self.assertEqual(archives.list_archive_members(other), [])

    def test_list_7z_and_rar_via_7z_and_bsdtar_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "game.7z"
            fake.write_bytes(b"7z")
            slt = (
                "Path = game.7z\n\n----------\n"
                "Path = dir\nFolder = +\nSize = \n\n"
                "Path = dir\\game.sfc\nSize = 1024\n\n"
                "Path = dir/notes.txt\nSize = 12\n"
            )
            with mock.patch.object(archives, "find_archive_lister", return_value=("7z", "/usr/bin/7z")), \
                 mock.patch.object(archives, "_read_7z_listing", return_value=slt):
                self.assertEqual(archives.list_archive_members(fake), ["dir/game.sfc", "dir/notes.txt"])

            rar = Path(tmp) / "game.rar"
            rar.write_bytes(b"Rar!")
            proc = subprocess.CompletedProcess(["bsdtar", "-tf", str(rar)], 0, b"dir/\ndir\\game.nes\n", b"")
            with mock.patch.object(archives, "find_archive_lister", return_value=("bsdtar", "/usr/bin/bsdtar")), \
                 mock.patch.object(archives.subprocess, "run", return_value=proc):
                self.assertEqual(archives.list_archive_members(rar), ["dir/game.nes"])

            with mock.patch.object(archives, "find_archive_lister", return_value=None):
                self.assertEqual(archives.list_archive_members(fake), [])

            bad_proc = subprocess.CompletedProcess(["bsdtar", "-tf", str(rar)], 1, b"", b"err")
            with mock.patch.object(archives, "find_archive_lister", return_value=("bsdtar", "/usr/bin/bsdtar")), \
                 mock.patch.object(archives.subprocess, "run", return_value=bad_proc):
                self.assertEqual(archives.list_archive_members(rar), [])


class DiscHeaderSniffingTests(unittest.TestCase):
    def _write(self, root: Path, name: str, data: bytes) -> Path:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_iso9660_psp_ps2_ps1_ps3_xbox_and_raw_mode2(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            psp_sys = self._write(root, "a.iso", _build_iso(system_id=b"PSP GAME"))
            self.assertEqual(rd.detect_disc_platform(psp_sys), "PSP")
            self.assertEqual(rd.detect_rom_platform(psp_sys)["reason"], "header")

            psp_dir = self._write(root, "b.iso", _build_iso(entries=[(b"PSP_GAME", None)]))
            self.assertEqual(rd.detect_disc_platform(psp_dir), "PSP")

            psp_umd = self._write(root, "c.iso", _build_iso(entries=[(b"UMD_DATA.BIN;1", b"ULUS-10001")]))
            self.assertEqual(rd.detect_disc_platform(psp_umd), "PSP")

            ps2 = self._write(
                root, "d.iso", _build_iso(entries=[(b"SYSTEM.CNF;1", b"BOOT2 = cdrom0:\\SLUS_200.01;1\r\n")])
            )
            self.assertEqual(rd.detect_disc_platform(ps2), "PlayStation 2")

            ps1 = self._write(
                root, "e.iso", _build_iso(entries=[(b"SYSTEM.CNF;1", b"BOOT = cdrom:\\SLUS_000.01;1\r\n")])
            )
            self.assertEqual(rd.detect_disc_platform(ps1), "PlayStation")

            ps1_raw = self._write(
                root,
                "f.bin",
                _build_iso(entries=[(b"SYSTEM.CNF;1", b"BOOT = cdrom:\\SCUS_941.63;1\r\n")], raw_2352=True, data_offset=24),
            )
            self.assertEqual(rd.detect_disc_platform(ps1_raw), "PlayStation")

            ps3 = self._write(root, "g.iso", _build_iso(entries=[(b"PS3_DISC.SFB;1", b"sf")]))
            self.assertEqual(rd.detect_disc_platform(ps3), "PlayStation 3")

            x360 = self._write(root, "h.iso", _build_iso(entries=[(b"DEFAULT.XEX;1", b"xex")]))
            self.assertEqual(rd.detect_disc_platform(x360), "Xbox 360")

            xbox_root = self._write(root, "i.iso", _build_iso(entries=[(b"DEFAULT.XBE;1", b"xbe")]))
            self.assertEqual(rd.detect_disc_platform(xbox_root), "Xbox")

            ps_sysid = self._write(root, "j.iso", _build_iso(system_id=b"PLAYSTATION"))
            self.assertEqual(rd.detect_disc_platform(ps_sysid), "PlayStation")
            with mock.patch.object(rd, "PS2_SIZE_THRESHOLD", 1024):
                self.assertEqual(rd.detect_disc_platform(ps_sysid), "PlayStation 2")

    def test_cso_and_dolphin_ciso(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            psp_iso = _build_iso(system_id=b"PSP GAME")
            cso_comp = self._write(root, "game.cso", _build_cso(psp_iso, compress=True))
            self.assertEqual(rd.detect_disc_platform(cso_comp), "PSP")

            ps2_iso = _build_iso(entries=[(b"SYSTEM.CNF;1", b"BOOT2 = cdrom0:\\SLUS_200.01;1\n")])
            cso_raw = self._write(root, "ps2.cso", _build_cso(ps2_iso, compress=False))
            self.assertEqual(rd.detect_disc_platform(cso_raw), "PlayStation 2")

            blank_cso = self._write(root, "blank.cso", _build_cso(b"\x00" * 4096, compress=True))
            self.assertEqual(rd.detect_disc_platform(blank_cso), "PSP")
            self.assertEqual(rd.detect_rom_platform(blank_cso)["reason"], "header-default")

            bad_cso = self._write(root, "bad.cso", b"NOTCSO")
            self.assertEqual(rd.detect_disc_platform(bad_cso), "")

            gc_disc = bytearray(0x40)
            struct.pack_into(">I", gc_disc, 0x1C, 0xC2339F3D)
            dolphin_ciso = self._write(
                root, "gc.ciso", b"CISO" + struct.pack("<I", 0x200000) + b"\x00" * (0x8000 - 8) + bytes(gc_disc)
            )
            self.assertEqual(rd.detect_disc_platform(dolphin_ciso), "GameCube")

    def test_pbp_ps1_and_psp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ps1_cat = self._write(root, "ps1.pbp", _build_pbp({"CATEGORY": "ME"}))
            self.assertEqual(rd.detect_disc_platform(ps1_cat), "PlayStation")

            ps1_id = self._write(root, "ps1b.pbp", _build_pbp({"DISC_ID": "SLUS00594"}))
            self.assertEqual(rd.detect_disc_platform(ps1_id), "PlayStation")

            psp_cat = self._write(root, "psp.pbp", _build_pbp({"CATEGORY": "UG"}))
            self.assertEqual(rd.detect_disc_platform(psp_cat), "PSP")

            psp_id = self._write(root, "pspb.pbp", _build_pbp({"DISC_ID": "ULUS10041"}))
            self.assertEqual(rd.detect_disc_platform(psp_id), "PSP")

            unknown_pbp = self._write(root, "u.pbp", _build_pbp({"TITLE": "Mystery"}))
            self.assertEqual(rd.detect_disc_platform(unknown_pbp), "PSP")

            bad_pbp = self._write(root, "bad.pbp", b"NOTPBP")
            self.assertEqual(rd.detect_disc_platform(bad_pbp), "")

    def test_console_magic_signatures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gc = bytearray(0x40)
            struct.pack_into(">I", gc, 0x1C, 0xC2339F3D)
            self.assertEqual(rd.detect_disc_platform(self._write(root, "gc.iso", bytes(gc))), "GameCube")

            wii = bytearray(0x40)
            struct.pack_into(">I", wii, 0x18, 0x5D1C9EA3)
            self.assertEqual(rd.detect_disc_platform(self._write(root, "wii.iso", bytes(wii))), "Wii")

            wbfs = self._write(root, "w.iso", b"WBFS" + b"\x00" * 0x40)
            self.assertEqual(rd.detect_disc_platform(wbfs), "Wii")

            dc = self._write(root, "dc.bin", b"SEGA SEGAKATANA " + b"\x00" * 0x40)
            self.assertEqual(rd.detect_disc_platform(dc), "Sega Dreamcast")

            sat = self._write(root, "sat.bin", b"SEGA SEGASATURN " + b"\x00" * 0x40)
            self.assertEqual(rd.detect_disc_platform(sat), "Sega Saturn")

            scd = self._write(root, "scd.bin", b"SEGADISCSYSTEM  " + b"\x00" * 0x40)
            self.assertEqual(rd.detect_disc_platform(scd), "Sega CD")

            xbox = bytearray(0x10020)
            xbox[0x10000:0x10014] = b"MICROSOFT*XBOX*MEDIA"
            self.assertEqual(rd.detect_disc_platform(self._write(root, "xb.iso", bytes(xbox))), "Xbox")

            threedo = self._write(root, "3do.iso", b"\x01\x5a\x5a\x5a\x5a\x5a\x01" + b"\x00" * 0x40)
            self.assertEqual(rd.detect_disc_platform(threedo), "3DO")

            gen = bytearray(0x120)
            gen[0x100:0x10F] = b"SEGA MEGA DRIVE"
            self.assertEqual(rd.detect_disc_platform(self._write(root, "sonic.bin", bytes(gen))), "Sega Genesis")

            wad = self._write(root, "vc.wad", b"\x00\x00\x00\x20Is\x00\x00")
            self.assertEqual(rd.detect_disc_platform(wad), "WiiWare")


class FolderSerialAndSheetTests(unittest.TestCase):
    def test_closest_parent_folder_beats_ancestor(self):
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp) / "PlayStation" / "PSP" / "game.iso"
            iso.parent.mkdir(parents=True)
            iso.write_bytes(b"opaque")
            res = rd.detect_rom_platform(iso)
            self.assertEqual(res["platform"], "PSP")
            self.assertEqual(res["reason"], "folder")

            # Incompatible folder slug does not relabel an unambiguous .gba.
            gba = Path(tmp) / "PSP" / "mario.gba"
            gba.parent.mkdir(parents=True, exist_ok=True)
            gba.write_bytes(b"gba")
            self.assertEqual(rd.detect_rom_platform(gba)["platform"], "Game Boy Advance")

    def test_filename_serial_and_bracket_tags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, expected in (
                ("ULUS-10001.iso", "PSP"),
                ("Game [PS2].iso", "PlayStation 2"),
                ("Game (PSX).bin", "PlayStation"),
                ("Game (GameCube).iso", "GameCube"),
                ("Game [DC].chd", "Sega Dreamcast"),
                ("Game [Saturn].cue", "Sega Saturn"),
                ("Game [Sega CD].bin", "Sega CD"),
            ):
                path = root / name
                path.write_bytes(b"opaque")
                res = rd.detect_rom_platform(path)
                self.assertEqual(res["platform"], expected, name)
                self.assertEqual(res["reason"], "filename", name)

            unresolved = root / "mystery.iso"
            unresolved.write_bytes(b"opaque")
            self.assertEqual(rd.detect_rom_platform(unresolved)["platform"], "")

    def test_cue_and_m3u_follow_sniffed_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "game.bin").write_bytes(
                _build_iso(entries=[(b"SYSTEM.CNF;1", b"BOOT2 = cdrom0:\\SLUS_200.01;1\n")], raw_2352=True)
            )
            cue = root / "game.cue"
            cue.write_text('FILE "game.bin" BINARY\n  TRACK 01 MODE2/2352\n', encoding="utf-8")
            m3u = root / "game.m3u"
            m3u.write_text("game.cue\n", encoding="utf-8")
            self.assertEqual(rd.detect_rom_platform(cue)["platform"], "PlayStation 2")
            self.assertEqual(rd.detect_rom_platform(m3u)["platform"], "PlayStation 2")


class ArchiveDetectionTests(unittest.TestCase):
    def test_zipped_console_roms_and_cue_over_bin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gba = root / "advance.zip"
            with zipfile.ZipFile(gba, "w") as zf:
                zf.writestr("readme.txt", "notes")
                zf.writestr("advance.gba", b"rom")
            res = rd.detect_rom_platform(gba)
            self.assertEqual(res["platform"], "Game Boy Advance")
            self.assertEqual(res["archive_member"], "advance.gba")
            self.assertTrue(res["extract_archive"])

            # inspect_archives=False returns extension fallback (Arcade).
            skipped = rd.detect_rom_platform(gba, inspect_archives=False)
            self.assertEqual(skipped["platform"], "Arcade")
            self.assertFalse(skipped["extract_archive"])

            sfc = root / "chrono.zip"
            with zipfile.ZipFile(sfc, "w") as zf:
                zf.writestr("chrono.sfc", b"snes")
            self.assertEqual(rd.detect_rom_platform(sfc)["platform"], "SNES")

            pico = root / "celeste.zip"
            with zipfile.ZipFile(pico, "w") as zf:
                zf.writestr("cover.png", b"png")
                zf.writestr("celeste.p8.png", b"cart")
            pico_res = rd.detect_rom_platform(pico)
            self.assertEqual(pico_res["platform"], "PICO-8")
            self.assertEqual(pico_res["archive_member"], "celeste.p8.png")

            cue_zip = root / "ps2.zip"
            with zipfile.ZipFile(cue_zip, "w") as zf:
                zf.writestr("game.cue", 'FILE "game.bin" BINARY\n  TRACK 01 MODE2/2352\n')
                zf.writestr(
                    "game.bin",
                    _build_iso(entries=[(b"SYSTEM.CNF;1", b"BOOT2 = cdrom0:\\SLUS_200.01;1\n")], raw_2352=True),
                )
            cue_res = rd.detect_rom_platform(cue_zip)
            self.assertEqual(cue_res["platform"], "PlayStation 2")
            self.assertEqual(cue_res["archive_member"], "game.cue")
            self.assertTrue(cue_res["extract_archive"])

            psp_zip = root / "psp.zip"
            with zipfile.ZipFile(psp_zip, "w") as zf:
                zf.writestr("daxter.iso", _build_iso(system_id=b"PSP GAME"))
            psp_res = rd.detect_rom_platform(psp_zip)
            self.assertEqual(psp_res["platform"], "PSP")
            self.assertEqual(psp_res["archive_member"], "daxter.iso")
            self.assertTrue(psp_res["extract_archive"])

    def test_mame_arcade_sets_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Chip dumps (>4 .bin/.rom, no .cue) stay Arcade.
            chips = root / "mslug.zip"
            with zipfile.ZipFile(chips, "w") as zf:
                for i in range(6):
                    zf.writestr(f"201-p{i}.bin", b"\x00" * 16)
            res = rd.detect_rom_platform(chips)
            self.assertEqual(res["platform"], "Arcade")
            self.assertFalse(res["extract_archive"])

            # Unrecognized extensions stay Arcade.
            mame = root / "sf2.zip"
            with zipfile.ZipFile(mame, "w") as zf:
                zf.writestr("sf2_30.rom1", b"chip")
            self.assertEqual(rd.detect_rom_platform(mame)["platform"], "Arcade")

            # Arcade parent folder always stays Arcade even with .bin/.gba inside.
            arc_dir = root / "MAME"
            arc_dir.mkdir()
            in_mame = arc_dir / "game.zip"
            with zipfile.ZipFile(in_mame, "w") as zf:
                zf.writestr("game.gba", b"rom")
            self.assertEqual(rd.detect_rom_platform(in_mame)["platform"], "Arcade")
            self.assertEqual(rd.detect_rom_platform(in_mame)["reason"], "arcade-folder")

            # Lone unrecognized .bin inside a zip stays Arcade.
            lone_bin = root / "romdump.zip"
            with zipfile.ZipFile(lone_bin, "w") as zf:
                zf.writestr("ic1.bin", b"opaque")
            self.assertEqual(rd.detect_rom_platform(lone_bin)["platform"], "Arcade")
            self.assertFalse(rd.detect_rom_platform(lone_bin)["extract_archive"])


class IntegrationWiringTests(unittest.TestCase):
    def test_priority_and_ambiguous_extensions(self):
        mapping = build_platform_by_extension()
        # dolphin-iso (priority 30) must no longer beat priority-10 adapters on .iso.
        self.assertNotEqual(mapping[".iso"], "GameCube")
        for ext in (".bin", ".cue", ".iso", ".chd", ".ciso", ".pbp", ".wad"):
            self.assertIn(ext, AMBIGUOUS_DISC_EXTENSIONS)
        self.assertIn("PSP", platform_options_for_extension(".pbp"))
        self.assertIn("PlayStation", platform_options_for_extension(".pbp"))
        self.assertIn("Wii", platform_options_for_extension(".wad"))

    def test_scan_folder_and_import_multi_platform(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            psp = root / "daxter.iso"
            psp.write_bytes(_build_iso(system_id=b"PSP GAME"))
            gba_zip = root / "minish.zip"
            with zipfile.ZipFile(gba_zip, "w") as zf:
                zf.writestr("minish.gba", b"rom")

            scanned = {Path(g["path"]).name: g for g in scan_folder(root)}
            self.assertEqual(scanned["daxter.iso"]["platform"], "PSP")
            self.assertEqual(scanned["minish.zip"]["platform"], "Game Boy Advance")
            self.assertTrue(scanned["minish.zip"]["extract_archive"])
            self.assertEqual(scanned["minish.zip"]["archive_member"], "minish.gba")

            # Explicit emulator_id still forces that emulator's platform.
            forced = scan_folder(root, emulator_id="org.duckstation.DuckStation")
            self.assertEqual(forced[0]["platform"], "PlayStation")

            events = []
            imported = import_multi_platform(
                root,
                {".iso", ".zip"},
                {".iso": "Disc image", ".zip": "Arcade"},
                progress_callback=lambda **kw: events.append(kw),
            )
            by_name = {Path(g["path"]).name: g for g in imported}
            self.assertEqual(by_name["daxter.iso"]["platform"], "PSP")
            self.assertEqual(by_name["minish.zip"]["platform"], "Game Boy Advance")
            self.assertEqual(by_name["minish.zip"]["archive_member"], "minish.gba")
            self.assertTrue(by_name["minish.zip"]["extract_archive"])
            self.assertTrue(any(e.get("phase") == "importing" and "current_path" in e and "total" in e for e in events))

            no_arch = import_multi_platform(
                root, {".zip"}, {".zip": "Arcade"}, inspect_archives=False
            )
            self.assertEqual(no_arch[0]["platform"], "Arcade")

    def test_setup_preview_detects_psp_and_relinks_moved_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_path = root / "old" / "daxter.iso"
            new_path = root / "new" / "daxter.iso"
            new_path.parent.mkdir(parents=True)
            new_path.write_bytes(_build_iso(system_id=b"PSP GAME"))
            mystery = root / "new" / "unknown.iso"
            mystery.write_bytes(b"opaque")

            old_env = os.environ.get("OPENBOX_DATA_DIR")
            os.environ["OPENBOX_DATA_DIR"] = str(root / "data")
            try:
                raw, _fp = scan_sources([{"type": "folder", "id": "f1", "path": str(root / "new")}])
                state = {
                    "games": [
                        {"game_id": "g1", "name": "Daxter", "platform": "PSP", "path": str(old_path)},
                    ],
                    "settings": {},
                }
                items = {it["detected_title"]: it for it in classify_candidates(raw, state=state)}
                self.assertEqual(items["daxter"]["group"], "merges")
                self.assertEqual(items["daxter"]["existing_game_target"]["game_id"], "g1")
                self.assertEqual(items["daxter"]["detected_platform"], "PSP")
                self.assertTrue(any(d["field"] == "path" and d["proposed"] == str(new_path) for d in items["daxter"]["merge_diff"]))
                self.assertEqual(items["unknown"]["group"], "ambiguities")
                self.assertIn("PSP", items["unknown"]["platform_options"])
            finally:
                if old_env is None:
                    os.environ.pop("OPENBOX_DATA_DIR", None)
                else:
                    os.environ["OPENBOX_DATA_DIR"] = old_env


if __name__ == "__main__":
    unittest.main()
