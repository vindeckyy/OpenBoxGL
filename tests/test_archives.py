import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import archives
from archives import extract_game, safe_zip_extract, validate_7z_paths


def _fake_7z_script(root, *members):
    """An executable stand-in for 7z that prints a -slt listing.

    Real 7z prints an archive-level record, a ``----------`` separator, and
    then one blank-line-separated record per member; only the final trailing
    separator is omitted, which is the case the flush must handle.  A member
    is either a raw record string or ``(path, size, *attributes)``, where
    ``size=None`` omits ``Size`` and any further attribute entries are
    appended verbatim as extra record lines.  Invoked with ``x`` the fixture
    writes ``game.rom`` into the ``-o`` directory so extraction can run
    without a real 7z.
    """
    records = []
    for member in members:
        if isinstance(member, str):
            records.append(member)
            continue
        path, size, *attributes = member
        lines = [f"Path = {path}"]
        if size is not None:
            lines.append(f"Size = {size}")
        if attributes:
            lines.append(f"Attributes = {attributes[0]}")
            lines.extend(attributes[1:])
        records.append("\n".join(lines))
    archive = root / "listing.7z"
    listing = (
        "7-Zip 24.09 (x64) : Copyright (c) 1999-2024 Igor Pavlov : 2024-11-29\n\n"
        "Scanning the drive for archives:\n1 file, 1234 bytes (2 KiB)\n\n"
        f"Listing archive: {archive}\n\n--\n"
        f"Path = {archive}\nType = 7z\nPhysical Size = 1234\nHeaders Size = 138\n\n"
        "----------\n" + "\n\n".join(records)
    )
    if sys.platform == "win32":
        # A Python stand-in keeps the fixture executable on Windows without
        # relying on a shell interpreter being installed.
        script = root / "fake-7z.py"
        script.write_text(
            "import os, sys\n"
            "argv = sys.argv[1:]\n"
            "if argv and argv[0] == 'x':\n"
            "    out = next((a[2:] for a in argv if a.startswith('-o')), '.')\n"
            "    os.makedirs(out, exist_ok=True)\n"
            "    open(os.path.join(out, 'game.rom'), 'wb').write(b'game')\n"
            "else:\n"
            f"    sys.stdout.write({listing!r})\n",
            encoding="utf-8",
        )
        launcher = root / "fake-7z.cmd"
        launcher.write_text(f'@echo off\r\n"{sys.executable}" "%~dp0fake-7z.py" %*\r\n', encoding="utf-8")
        return str(launcher)
    script = root / "fake-7z"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "x" ]; then\n'
        '  for arg in "$@"; do\n'
        '    case "$arg" in -o*) out="${arg#-o}" ;; esac\n'
        "  done\n"
        '  mkdir -p "$out"\n'
        "  printf 'game' > \"$out/game.rom\"\n"
        "  exit 0\n"
        "fi\n"
        f"printf '%b' {listing!r}\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return str(script)


def test():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        archive = root / "game.zip"
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("readme.txt", "notes")
            package.writestr("game.rom", b"real game data")
        selected = extract_game(archive, root / "cache")
        assert selected.name == "game.rom"
        unsafe = root / "unsafe.zip"
        with zipfile.ZipFile(unsafe, "w") as package:
            package.writestr("../escape.rom", b"bad")
        try:
            safe_zip_extract(unsafe, root / "unsafe")
        except ValueError:
            pass
        else:
            raise AssertionError("path traversal must be rejected")

        # A listing without a trailing blank separator must still count its
        # final member against the archive safety limits.
        fake = _fake_7z_script(root, ("last.rom", 5))
        with mock.patch.object(archives, "MAX_ARCHIVE_MEMBERS", 1):
            validate_7z_paths(fake, root / "listing.7z")
        # Two members cross MAX_ARCHIVE_MEMBERS=1; the second must trip the
        # limit even though the listing has no trailing blank line.
        fake = _fake_7z_script(root, ("last.rom", 5), ("last2.rom", 5))
        with mock.patch.object(archives, "MAX_ARCHIVE_MEMBERS", 1):
            try:
                validate_7z_paths(fake, root / "listing.7z")
            except ValueError as error:
                assert "beyond" in str(error)
            else:
                raise AssertionError("final members must not dodge the limits")

        fake = _fake_7z_script(root, ("link.rom", 5, "A lrwxrwxrwx"))
        try:
            validate_7z_paths(fake, root / "listing.7z")
        except ValueError as error:
            assert "links" in str(error)
        else:
            raise AssertionError("7z symbolic links must be rejected")

        if shutil.which("7z"):
            source = root / "game.7z"
            (root / "game.rom").write_bytes(b"game")
            subprocess.run(
                ["7z", "a", "-t7z", str(source), "game.rom"],
                cwd=root,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            seen = []
            original_validate = archives.validate_7z_paths

            def capture_validate(extractor, archive_path):
                seen.append(Path(archive_path))
                return original_validate(extractor, archive_path)

            with mock.patch.object(archives, "validate_7z_paths", side_effect=capture_validate):
                selected = extract_game(source, root / "cache-7z")
            assert selected.read_bytes() == b"game"
            assert seen and seen[0] != source

            link_source = root / "symlink.7z"
            (root / "link.rom").symlink_to("game.rom")
            subprocess.run(
                ["7z", "a", "-t7z", "-snl", str(link_source), "link.rom"],
                cwd=root,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                listing = subprocess.run(
                    ["7z", "l", str(link_source)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            except FileNotFoundError:
                print("  skipped real 7z symlink case (7z not installed)")
            else:
                has_symlink = " l " in listing.stdout or " L " in listing.stdout
                if not has_symlink:
                    print("  skipped real 7z symlink case (archive has no symlink entries)")
                else:
                    try:
                        extract_game(link_source, root / "cache-link")
                    except ValueError as error:
                        assert "links" in str(error)
                    else:
                        raise AssertionError("real 7z symbolic links must be rejected")
    print("archive self-test: ok")


def test_7z_member_records_are_validated_without_size():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        archive = root / "listing.7z"

        # Records before the "----------" separator describe the archive, not
        # its members: the absolute archive path must never be validated as an
        # entry, and the members after it must always be reached.
        fake = _fake_7z_script(root, ("game.rom", 5))
        validate_7z_paths(fake, archive)
        records = archives._parse_7z_records(
            "Path = /tmp/game.7z\nType = 7z\nPhysical Size = 99\n\n"
            "----------\n\nPath = game.rom\nSize = 5\n"
        )
        assert [record["Path"] for record in records] == ["game.rom"]
        assert archives._parse_7z_records("Path = /tmp/game.7z\nPhysical Size = 99\n") == []

        # A crafted member that omits Size must still have its path checked.
        for path in ("../escape.rom", "..\\escape.rom", "/etc/passwd", "C:\\evil.rom", "c:evil.rom"):
            fake = _fake_7z_script(root, (path, None))
            try:
                validate_7z_paths(fake, archive)
            except ValueError as error:
                assert "Unsafe archive path" in str(error), (path, str(error))
            else:
                raise AssertionError(f"a member without Size must not skip checks: {path}")

        for record in (
            {"Path": "game\x00.rom", "Size": "5"},
            {"Path": "game\x00.rom"},
            {"Path": "../escape.rom", "Size": "5"},
            {"Path": "C:escape.rom", "Size": "5"},
            {"Path": "game/../../escape.rom", "Size": "5"},
        ):
            try:
                archives._validate_7z_member_record(record)
            except ValueError as error:
                assert "Unsafe archive path" in str(error), (record, str(error))
            else:
                raise AssertionError(f"unsafe member path must be rejected: {record}")

        # A member without any path is never a valid entry.
        try:
            archives._validate_7z_member_record({"Size": "5"})
        except ValueError as error:
            assert "no path" in str(error)
        else:
            raise AssertionError("a member without a path must be rejected")

        # Links are rejected for every entry, whether or not Size is present.
        for record in (
            {"Path": "link.rom", "Attributes": "A lrwxrwxrwx"},
            {"Path": "link.rom", "Symbolic Link": "game.rom"},
            {"Path": "hard.rom", "Attributes": "A", "Hard Link": "game.rom"},
            {"Path": "junction", "Attributes": "D reparse point", "Reparse Point": "x"},
        ):
            try:
                archives._validate_7z_member_record(record)
            except ValueError as error:
                assert "links" in str(error), (record, str(error))
            else:
                raise AssertionError(f"links must be rejected: {record}")
        fake = _fake_7z_script(root, ("link.rom", None, "A lrwxrwxrwx", "Symbolic Link = game.rom"))
        try:
            validate_7z_paths(fake, archive)
        except ValueError as error:
            assert "links" in str(error)
        else:
            raise AssertionError("a symlink record without Size must be rejected")

        # Only directories may omit Size; everything else must declare one.
        for record in (
            {"Path": "game.rom"},
            {"Path": "game.rom", "Size": ""},
            {"Path": "game.rom", "Size": " "},
        ):
            try:
                archives._validate_7z_member_record(record)
            except ValueError as error:
                assert "size is missing" in str(error), (record, str(error))
            else:
                raise AssertionError(f"a member without a size must be rejected: {record}")
        assert archives._validate_7z_member_record({"Path": "roms", "Attributes": "D drwxr-xr-x"}) == 0
        # Directories are also marked with ``Folder = +`` (no ``Attributes`` on
        # some 7z builds), and an empty ``Size = `` must not reject them.
        assert archives._validate_7z_member_record({"Path": "roms", "Folder": "+", "Size": ""}) == 0
        assert archives._validate_7z_member_record({"Path": "roms", "Folder": "+"}) == 0
        try:
            archives._validate_7z_member_record({"Path": "roms", "Folder": "-", "Size": ""})
        except ValueError as error:
            assert "size is missing" in str(error)
        else:
            raise AssertionError("only directories may omit Size")
        assert archives._validate_7z_member_record({"Path": "game.rom", "Size": "5"}) == 5
        fake = _fake_7z_script(root, ("roms", None, "D drwxr-xr-x"), ("roms/game.rom", 4))
        validate_7z_paths(fake, archive)
    print("archive 7z member validation self-test: ok")


def test_7z_extraction_blocks_unsized_traversal_member():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        archive = root / "crafted.7z"
        archive.write_bytes(b"not a real 7z archive")

        fake = _fake_7z_script(root, ("../escape.rom", None))
        with mock.patch.object(archives.shutil, "which", return_value=fake):
            try:
                extract_game(archive, root / "cache-crafted")
            except ValueError as error:
                assert "Unsafe archive path" in str(error)
            else:
                raise AssertionError("a crafted 7z member must block extraction")
        assert not (root / "escape.rom").exists()

        # The same path still extracts an archive whose listing is clean.
        fake = _fake_7z_script(root, ("roms", None, "D drwxr-xr-x"), ("game.rom", 4))
        with mock.patch.object(archives.shutil, "which", return_value=fake):
            selected = extract_game(archive, root / "cache-clean")
        assert selected.name == "game.rom"
        assert selected.read_bytes() == b"game"
    print("archive 7z extraction validation self-test: ok")


def test_safe_streaming_extraction():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        archive = root / "stream_game.zip"
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("manual.txt", "Manual content")
            package.writestr("stream_game.rom", b"ROM payload data 12345")
        
        with mock.patch("archives._snapshot_archive") as mock_snapshot:
            selected = extract_game(archive, root / "cache-stream")
            # Snapshot must NOT be called for .zip extraction (direct safe streaming)
            mock_snapshot.assert_not_called()
        
        assert selected.name == "stream_game.rom"
        assert selected.read_bytes() == b"ROM payload data 12345"
        # Verify no snapshot files exist in cache parent
        snapshots = list((root / "cache-stream").parent.glob(".openbox-archive-*"))
        assert len(snapshots) == 0
    print("archive safe streaming extraction self-test: ok")


def test_zip_stream_fd_and_bounds():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        archive = root / "large_member.zip"
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("big.rom", b"1234567890")
        
        # Test max_member_bytes limit
        with open(archive, "rb") as source:
            try:
                safe_zip_extract(source, root / "dest_big", max_member_bytes=5)
                raise AssertionError("Expected member size limit ValueError")
            except ValueError as error:
                assert "large" in str(error)

        # Test max_members limit
        with open(archive, "rb") as source:
            try:
                safe_zip_extract(source, root / "dest_members", max_members=0)
                raise AssertionError("Expected max members limit ValueError")
            except ValueError as error:
                assert "entries" in str(error)

        # Test extract_game non-regular file and oversize bounds check
        from archives import extract_game
        from unittest.mock import patch

        dir_as_file = root / "dir_as_file.zip"
        dir_as_file.mkdir()
        try:
            extract_game(dir_as_file, root / "cache-dir")
            raise AssertionError("Expected regular file check failure")
        except ValueError as error:
            assert "regular file" in str(error)
        except PermissionError:
            # Windows refuses to open a directory as a file before the
            # regular-file guard runs; that is the same rejection.
            if sys.platform != "win32":
                raise

        with patch("archives.MAX_ARCHIVE_TOTAL_BYTES", 5):
            try:
                extract_game(archive, root / "cache-oversize")
                raise AssertionError("Expected archive too large error")
            except ValueError as error:
                assert "too large" in str(error)

    print("archive zip stream fd and bounds self-test: ok")


def test_windows_backslash_directory_entries_extract_as_directories():
    """PC-68: `ZipInfo.is_dir()` misses a trailing backslash."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        archive = root / "windows.zip"
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("assets\\", "")
            package.writestr("assets\\readme.rom", b"rom")
        destination = root / "out"
        safe_zip_extract(archive, destination)
        assert (destination / "assets").is_dir(), "a backslash directory entry must not become a file"
        assert (destination / "assets" / "readme.rom").read_bytes() == b"rom"
    print("archive windows directory entries: ok")


def test_the_7z_listing_and_extraction_cannot_wait_on_a_prompt():
    """PC-68: `-p-` plus a closed stdin, or an encrypted archive hangs."""
    with TemporaryDirectory() as directory:
        archive = Path(directory) / "encrypted.7z"
        archive.write_bytes(b"7z\xbc\xaf")
        with mock.patch.object(archives.subprocess, "Popen", side_effect=OSError("stop")) as popen:
            try:
                validate_7z_paths("/usr/bin/7z", archive)
            except OSError:
                pass
            else:
                raise AssertionError("the listing failure must surface")
        command, kwargs = popen.call_args
        assert "-p-" in command[0], command[0]
        assert command[0][1] == "l"
        assert kwargs["stdin"] is subprocess.DEVNULL
    print("archive 7z prompt handling: ok")


def test_extract_game_refuses_a_symlinked_cache_parent():
    """PC-68: the 7z branch runs an external extractor that follows the parent."""
    if sys.platform == "win32":
        print("archive symlinked cache destination: skipped on Windows")
        return
    with TemporaryDirectory() as directory:
        root = Path(directory)
        real_cache = root / "real-cache"
        real_cache.mkdir()
        link = root / "cache"
        link.symlink_to(real_cache, target_is_directory=True)
        archive = root / "game.zip"
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("game.rom", b"rom")
        try:
            extract_game(archive, link)
        except ValueError as error:
            assert "symlink" in str(error), error
        else:
            raise AssertionError("a symlinked cache destination must be refused")
        assert not any(real_cache.iterdir()), "nothing may be written through the link"
    print("archive symlinked cache destination: ok")


def test_find_archive_manual_survives_an_extractor_failure():
    """PC-68: a 7z exit code is a SubprocessError, not an OSError."""
    from metadata import find_archive_manual

    with TemporaryDirectory() as directory:
        root = Path(directory)
        archive = root / "game.7z"
        archive.write_bytes(b"7z\xbc\xaf")
        game = {"path": str(archive), "name": "Game"}
        with mock.patch.object(
            archives, "extract_game",
            side_effect=subprocess.CalledProcessError(2, "7z"),
        ):
            assert find_archive_manual(game, root / "media" / "Game") is None
    print("archive manual extraction failure: ok")


def test_find_archive_manual_scans_the_extraction_root():
    """PC-116: extract_game returns the launch file, which can sit in a subdirectory."""
    from metadata import find_archive_manual

    with TemporaryDirectory() as directory:
        root = Path(directory)
        archive = root / "game.zip"
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("manual.pdf", "%PDF-1.4 manual")
            # The largest launchable member wins choose_game_file, so the launch
            # file lands in bin/ while the manual stays at the archive root.
            package.writestr("bin/game.rom", b"\0" * 4096)
        game = {"path": str(archive), "name": "Game"}
        found = find_archive_manual(game, root / "media" / "Game")
        assert found is not None, "a manual at the archive root must still be found"
        assert Path(found).name == "manual.pdf", found
        assert Path(found).read_bytes() == b"%PDF-1.4 manual"
    print("archive manual at the extraction root: ok")


if __name__ == "__main__":
    test()
    test_7z_member_records_are_validated_without_size()
    test_7z_extraction_blocks_unsized_traversal_member()
    test_safe_streaming_extraction()
    test_zip_stream_fd_and_bounds()
    test_windows_backslash_directory_entries_extract_as_directories()
    test_the_7z_listing_and_extraction_cannot_wait_on_a_prompt()
    test_extract_game_refuses_a_symlinked_cache_parent()
    test_find_archive_manual_survives_an_extractor_failure()
    test_find_archive_manual_scans_the_extraction_root()

