"""Safe, cached extraction for compressed game files."""

import hashlib
import os
import stat
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from pathlib import Path, PureWindowsPath

from pkg.platform_compat import file_lock, user_symlink_component


MAX_ARCHIVE_MEMBERS = 25_000
MAX_ARCHIVE_MEMBER_BYTES = 2 * 1024 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = 8 * 1024 * 1024 * 1024
MAX_ARCHIVE_LISTING_BYTES = 16 * 1024 * 1024


def _snapshot_archive(archive, directory):
    """Copy one securely opened archive to a private temporary pathname.

    7z has to receive a pathname, so validating the source and then invoking
    7z on the original pathname leaves a replacement race.  The extractor
    only ever sees this owner-only snapshot, whose descriptor was opened with
    ``O_NOFOLLOW``.
    """
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    source_fd = os.open(archive, flags)
    snapshot_fd = -1
    snapshot_name = None
    source = None
    output = None
    try:
        source_info = os.fstat(source_fd)
        if not stat.S_ISREG(source_info.st_mode):
            raise ValueError("Archive source must be a regular file.")
        if source_info.st_size > MAX_ARCHIVE_TOTAL_BYTES:
            raise ValueError("Archive source is too large.")
        snapshot_fd, snapshot_name = tempfile.mkstemp(
            prefix=".openbox-archive-",
            suffix=Path(archive).suffix,
            dir=directory,
        )
        source = os.fdopen(source_fd, "rb")
        source_fd = -1
        output = os.fdopen(snapshot_fd, "wb")
        snapshot_fd = -1
        copied = 0
        with source, output:
            while True:
                chunk = source.read(min(1024 * 1024, MAX_ARCHIVE_TOTAL_BYTES + 1 - copied))
                if not chunk:
                    break
                copied += len(chunk)
                if copied > MAX_ARCHIVE_TOTAL_BYTES:
                    raise ValueError("Archive source is too large.")
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        return Path(snapshot_name)
    except Exception:
        if source is not None:
            source.close()
        if output is not None:
            output.close()
        if source_fd >= 0:
            os.close(source_fd)
        if snapshot_fd >= 0:
            os.close(snapshot_fd)
        if snapshot_name:
            Path(snapshot_name).unlink(missing_ok=True)
        raise


def _validate_extracted_tree(destination):
    """Reject links and special files before an extracted tree is promoted."""
    root = Path(destination).resolve()
    for path in Path(destination).rglob("*"):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Archive links are not supported: {path.name}")
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise ValueError(f"Archive special files are not supported: {path.name}")
        resolved = path.resolve(strict=False)
        if resolved != root and root not in resolved.parents:
            raise ValueError(f"Archive extraction escaped its destination: {path.name}")


def extraction_dir(archive, cache_root):
    stat = archive.stat()
    digest = hashlib.sha256(f"{archive.resolve()}:{stat.st_size}:{stat.st_mtime_ns}".encode()).hexdigest()[:20]
    return cache_root / digest


def _zip_entry_is_dir(info) -> bool:
    """True for a directory member, whichever separator the writer used.

    ``ZipInfo.is_dir()`` only recognizes a trailing ``/``. Archives built on
    Windows routinely mark directories with a trailing backslash instead, so
    such an entry used to be extracted as a regular *file* -- and then blocked
    every member below it.
    """
    if info.is_dir():
        return True
    return str(info.filename).replace("\\", "/").endswith("/")


def safe_zip_extract(
    archive,
    destination,
    *,
    max_members=MAX_ARCHIVE_MEMBERS,
    max_member_bytes=MAX_ARCHIVE_MEMBER_BYTES,
    max_total_bytes=MAX_ARCHIVE_TOTAL_BYTES,
):
    destination = Path(destination)
    if user_symlink_component(destination) is not None:
        raise ValueError("Archive destination contains a symlink.")
    root = destination.resolve()
    with zipfile.ZipFile(archive) as package:
        infos = package.infolist()
        if len(infos) > max_members:
            raise ValueError("Archive contains too many entries.")
        total_bytes = 0
        names = set()
        for info in infos:
            name = info.filename.replace("\\", "/")
            relative = Path(name)
            if not name or "\x00" in name or relative.is_absolute() or ".." in relative.parts:
                raise ValueError(f"Unsafe archive path: {info.filename}")
            normalized = "/".join(part for part in relative.parts if part not in {"."})
            if normalized in names:
                raise ValueError(f"Archive contains a duplicate entry: {info.filename}")
            names.add(normalized)
            if info.file_size > max_member_bytes:
                raise ValueError("Archive member is too large.")
            total_bytes += info.file_size
            if total_bytes > max_total_bytes:
                raise ValueError("Archive expands beyond the allowed size.")
            target = (destination / relative).resolve(strict=False)
            if root != target and root not in target.parents:
                raise ValueError(f"Unsafe archive path: {info.filename}")
            mode = (info.external_attr >> 16) & 0o170000
            if mode in {0o120000, 0o060000}:
                raise ValueError(f"Archive links are not supported: {info.filename}")
        destination.mkdir(parents=True, exist_ok=True)
        for info in infos:
            relative = Path(info.filename.replace("\\", "/"))
            target = destination / relative
            if _zip_entry_is_dir(info):
                target.mkdir(parents=True, exist_ok=True)
                continue
            if user_symlink_component(target) is not None:
                raise ValueError(f"Archive destination contains a symlink: {info.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with package.open(info) as source, target.open("xb") as output:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)


def _read_7z_listing(extractor, archive):
    """Run 7z -slt and stream its listing back under strict bounds.

    A reader thread plus a deadline replaces ``selectors``: Windows only
    supports select() on sockets, never on pipes.
    """
    process = subprocess.Popen(
        # ``-p-`` answers the password prompt with an empty password and a
        # closed stdin keeps 7z from reading the terminal: without either, an
        # encrypted archive hangs the listing until the timeout, holding a slot
        # in the launch path.
        [extractor, "l", "-slt", "-p-", str(archive)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    output = bytearray()
    failure: list[BaseException] = []
    finished = threading.Event()

    def reader():
        try:
            while True:
                chunk = process.stdout.read1(64 * 1024)
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > MAX_ARCHIVE_LISTING_BYTES:
                    raise ValueError("Archive listing is too large.")
        except BaseException as error:  # noqa: BLE001 - re-raised on the main thread
            failure.append(error)
        finally:
            finished.set()

    thread = threading.Thread(target=reader, name="openbox-7z-listing", daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 60
        if not finished.wait(timeout=60):
            raise subprocess.TimeoutExpired(process.args, 60)
        if failure:
            raise failure[0]
        return_code = process.wait(timeout=max(0.1, deadline - time.monotonic()))
    except Exception:
        if process.poll() is None:
            process.kill()
        process.wait()
        raise
    finally:
        thread.join(timeout=5)
        if process.stdout is not None:
            try:
                process.stdout.close()
            except OSError:
                pass
    if return_code != 0:
        raise ValueError("7z could not inspect the archive.")
    return bytes(output).decode("utf-8", errors="replace")


MEMBER_SEPARATOR_7Z = "----------"


def _parse_7z_records(text):
    """Split 7z -slt output into one dict per member record.

    ``7z l -slt`` prints an archive-level record (``Physical Size`` and no
    member ``Size``) before a ``----------`` separator and one record per
    member after it.  Only records past the separator describe members, so
    nothing before it may reach the member checks or the extraction limits.
    """
    records = []
    record = {}
    members = False
    for line in text.splitlines():
        stripped = line.strip()
        if not members:
            if stripped == MEMBER_SEPARATOR_7Z:
                members = True
                record = {}
            continue
        if not stripped:
            if record:
                records.append(record)
                record = {}
            continue
        key, separator, value = line.partition(" = ")
        if separator:
            record[key] = value
    if record:
        records.append(record)
    return records


def _validate_7z_member_record(record):
    """Validate one member record; return its size, or 0 for a directory."""
    # Every record past the separator is a member: its path, its kind and its
    # declared size are checked whether or not ``Size`` is present, so a
    # member that omits the field cannot slip past the checks.
    current_path = record.get("Path", "")
    if not current_path:
        raise ValueError("Archive member has no path.")
    if "\x00" in current_path:
        raise ValueError(f"Unsafe archive path: {current_path}")
    candidate = Path(current_path.replace("\\", "/"))
    if (
        current_path.startswith(("/", "\\"))
        or candidate.is_absolute()
        or PureWindowsPath(current_path).drive
        or ".." in candidate.parts
    ):
        raise ValueError(f"Unsafe archive path: {current_path}")
    attributes = record.get("Attributes", "").casefold()
    attribute_tokens = attributes.split()
    # ``7z -slt`` marks directories either in ``Attributes`` (``D drwxr-xr-x``) or
    # with ``Folder = +``; neither field is guaranteed, so accept both to keep
    # valid directory entries from being rejected as unsized members.
    is_directory = str(record.get("Folder", "")).strip() in {"+", "1", "true", "True"} or any(
        token.startswith("d") for token in attribute_tokens
    )
    link_fields = {"Symbolic Link", "Hard Link", "Reparse Point"}
    if any(field in record for field in link_fields) or any(
        token.startswith("l") for token in attribute_tokens
    ):
        raise ValueError(f"Archive links are not supported: {current_path}")
    current_size = record.get("Size", "").strip()
    if not current_size:
        # A directory owns no member size of its own; every other entry has
        # to declare one so the expansion limits can see it.
        if is_directory:
            return 0
        raise ValueError("Archive member size is missing.")
    try:
        current_size = int(current_size)
    except ValueError:
        raise ValueError("Archive member size is invalid.") from None
    if current_size < 0 or current_size > MAX_ARCHIVE_MEMBER_BYTES:
        raise ValueError("Archive member is too large.")
    return current_size


def validate_7z_paths(extractor, archive):
    records = _parse_7z_records(_read_7z_listing(extractor, archive))
    members = 0
    total_bytes = 0
    for record in records:
        total_bytes += _validate_7z_member_record(record)
        members += 1
        if members > MAX_ARCHIVE_MEMBERS or total_bytes > MAX_ARCHIVE_TOTAL_BYTES:
            raise ValueError("Archive expands beyond the allowed size.")


def find_archive_lister():
    """``("7z", path)`` for the first 7-Zip binary on PATH, else ``("bsdtar", path)``, else ``None``."""
    for name in ("7z", "7zz", "7za"):
        found = shutil.which(name)
        if found:
            return "7z", found
    found = shutil.which("bsdtar")
    if found:
        return "bsdtar", found
    return None


def _normalize_member_name(name):
    """A forward-slash relative member path, or ``""`` for a directory or unsafe entry."""
    text = str(name or "").replace("\\", "/")
    if not text or text.endswith("/") or "\x00" in text:
        return ""
    parts = [part for part in text.split("/") if part not in {"", "."}]
    if not parts or ".." in parts or PureWindowsPath(text).drive:
        return ""
    return "/".join(parts)


def _read_bsdtar_listing(extractor, archive):
    result = subprocess.run(
        [extractor, "-tf", str(archive)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError("bsdtar could not inspect the archive.")
    if len(result.stdout) > MAX_ARCHIVE_LISTING_BYTES:
        raise ValueError("Archive listing is too large.")
    return result.stdout.decode("utf-8", errors="replace").splitlines()


def list_archive_members(path):
    """Relative file paths inside a ``.zip``, ``.7z`` or ``.rar``, without extracting.

    Directory entries are skipped and separators are normalized to ``/``. A
    corrupt archive, a missing lister, or a listing that breaks the safety
    limits returns ``[]`` rather than raising: callers use the listing only as
    a detection hint.
    """
    archive = Path(path)
    suffix = archive.suffix.casefold()
    members = []
    try:
        if suffix == ".zip":
            with zipfile.ZipFile(archive) as package:
                infos = package.infolist()
                if len(infos) > MAX_ARCHIVE_MEMBERS:
                    return []
                for info in infos:
                    if _zip_entry_is_dir(info):
                        continue
                    name = _normalize_member_name(info.filename)
                    if name:
                        members.append(name)
            return members
        if suffix not in {".7z", ".rar"}:
            return []
        lister = find_archive_lister()
        if lister is None:
            return []
        kind, extractor = lister
        if kind == "7z":
            for record in _parse_7z_records(_read_7z_listing(extractor, archive)):
                attributes = str(record.get("Attributes", "")).casefold().split()
                folder = str(record.get("Folder", "")).strip() in {"+", "1", "true", "True"}
                if folder or any(token.startswith("d") for token in attributes):
                    continue
                name = _normalize_member_name(record.get("Path", ""))
                if name:
                    members.append(name)
        else:
            for line in _read_bsdtar_listing(extractor, archive):
                name = _normalize_member_name(line.strip("\r"))
                if name:
                    members.append(name)
    except (OSError, ValueError, zipfile.BadZipFile, subprocess.SubprocessError, RuntimeError, EOFError):
        return []
    return members[:MAX_ARCHIVE_MEMBERS]


def choose_game_file(destination, member=""):
    if member:
        raw = destination / member
        if raw.is_symlink():
            raise ValueError("Archive member is a symlink.")
        selected = raw.resolve()
        if destination.resolve() not in selected.parents or not selected.is_file():
            raise FileNotFoundError(f"Archive member not found: {member}")
        return selected
    ignored = {".txt", ".nfo", ".diz", ".jpg", ".jpeg", ".png", ".gif", ".pdf"}
    files = [path for path in destination.rglob("*") if not path.is_symlink() and path.is_file() and path.name != ".complete" and path.suffix.lower() not in ignored]
    if not files:
        raise FileNotFoundError("No launchable file was found in the archive.")
    return max(files, key=lambda path: path.stat().st_size)


def extract_game(archive_path, cache_root, member=""):
    archive = Path(archive_path)
    if archive.is_symlink():
        raise ValueError("Archive source is a symlink.")
    destination = extraction_dir(archive, Path(cache_root))
    complete = destination / ".complete"
    # Check every component, not just the final one: the 7z branch extracts with
    # an external command that follows a symlinked parent on its own, so a link
    # anywhere in the cache path put the extracted files outside the cache.
    link = user_symlink_component(destination)
    if link is not None:
        raise ValueError(f"Archive cache destination contains a symlink: {link}")
    if not complete.is_file():
        destination.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{destination.name}.extracting-", dir=destination.parent))
        lock_path = destination.with_suffix(".lock")
        with file_lock(lock_path, exclusive=True):
            if not complete.is_file():
                snapshot = None
                try:
                    if archive.suffix.lower() == ".zip":
                        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
                        source_fd = os.open(archive, flags)
                        try:
                            source_info = os.fstat(source_fd)
                            if not stat.S_ISREG(source_info.st_mode):
                                raise ValueError("Archive source must be a regular file.")
                            if source_info.st_size > MAX_ARCHIVE_TOTAL_BYTES:
                                raise ValueError("Archive source is too large.")
                            with os.fdopen(source_fd, "rb") as source_file:
                                source_fd = -1
                                safe_zip_extract(source_file, staging)
                        finally:
                            if source_fd >= 0:
                                os.close(source_fd)
                    else:
                        snapshot = _snapshot_archive(archive, destination.parent)
                        extractor = shutil.which("7z") or shutil.which("7zz")
                        if not extractor:
                            raise FileNotFoundError("7z or 7zz is required to extract this archive.")
                        validate_7z_paths(extractor, snapshot)
                        subprocess.run(
                            # See _read_7z_listing: -p- plus a closed stdin so an
                            # encrypted archive fails instead of waiting on a prompt.
                            [extractor, "x", "-y", "-snl-", "-snh-", "-p-", f"-o{staging}", str(snapshot)],
                            check=True, capture_output=True, timeout=300, stdin=subprocess.DEVNULL,
                        )
                    _validate_extracted_tree(staging)
                    (staging / ".complete").touch()
                    if destination.exists():
                        shutil.rmtree(destination)
                    staging.replace(destination)
                except Exception:
                    shutil.rmtree(staging, ignore_errors=True)
                    raise
                finally:
                    if snapshot is not None:
                        snapshot.unlink(missing_ok=True)
    return choose_game_file(destination, member)
