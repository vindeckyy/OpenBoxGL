"""Granular library backups with rotation."""

import hashlib
import json
import os
import re
import stat
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from api_errors import BackupFormatRetired, BackupFormatUnsupported
from backend_io import atomic_copy_stream, atomic_write_text, fsync_directory
from state_store import STATE_SCHEMA_VERSION, app_version, default_state
from pkg.parity.parity_redact import redact_settings, redact_state_for_export, merge_preserved_credentials
from pkg.platform_compat import parse_timestamp, user_symlink_component


BACKUP_ITEMS = {
    "settings": "settings.json",
    "library": "library.json",
    "media": "media",
    "plugins": "plugins",
    "themes": "themes",
    "extension_data": "extension-data",
}
# Backups live under <data_dir>/backups; automatic recovery points get their own
# folder and prefix so their rotation can never prune a user's backups.
BACKUP_FOLDER = "backups"
BACKUP_PREFIX = "OpenBoxBackup"
MAX_BACKUP_MEMBERS = 50_000
MAX_BACKUP_MEMBER_BYTES = 4 * 1024 * 1024 * 1024
MAX_BACKUP_TOTAL_BYTES = 32 * 1024 * 1024 * 1024
# JSON documents are parsed in memory, so they get their own, far smaller caps:
# a media file can legitimately be gigabytes, a manifest cannot.
MAX_BACKUP_JSON_BYTES = 8 * 1024 * 1024
MAX_BACKUP_STATE_BYTES = 256 * 1024 * 1024


def _restore_budget(used):
    """Remaining cumulative expansion budget for one restore (RC-14)."""
    remaining = MAX_BACKUP_TOTAL_BYTES - int(used.get("bytes") or 0)
    return max(0, min(MAX_BACKUP_MEMBER_BYTES, remaining))


def _account_restored(used, path):
    """Charge a written file's real size against the cumulative budget."""
    try:
        size = Path(path).stat().st_size
    except OSError:
        size = 0
    used["bytes"] = int(used.get("bytes") or 0) + size
    if used["bytes"] > MAX_BACKUP_TOTAL_BYTES:
        raise ValueError("Backup expands beyond the allowed size.")
# Format 2 writes a manifest that lists every member with its SHA-256 (ADR 0093).
# 2.1 still reads format 1 for older archives, but writes format 2 only (ADR 0104).
BACKUP_FORMAT_VERSION = 2
READABLE_BACKUP_FORMATS = (1, 2)
WRITABLE_BACKUP_FORMATS = (2,)
# Kept for callers that still speak in terms of what this build can read.
SUPPORTED_BACKUP_FORMATS = READABLE_BACKUP_FORMATS
AUTO_BACKUP_DAYS = 7
AUTO_BACKUP_KEEP = 4
AUTO_BACKUP_ITEMS = ["library", "settings", "media", "plugins", "themes"]


def games_running(running_map):
    return bool(running_map)


def auto_backup_due(settings, now=None):
    """True when the weekly automatic backup is enabled and overdue (1.12.0).

    A missing or unparsable ``last_auto_backup`` counts as due — a fresh
    install backs up on its first scheduled tick rather than waiting a week.
    """
    settings = settings if isinstance(settings, dict) else {}
    if not settings.get("backup_auto_enabled"):
        return False
    raw = str(settings.get("last_auto_backup") or "").strip()
    if not raw:
        return True
    try:
        last = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (moment - last).total_seconds() >= AUTO_BACKUP_DAYS * 86400


def settings_snapshot(state):
    return state.get("settings", {})


def normalize_items(items):
    if not items:
        return ["library", "settings"]
    if isinstance(items, str):
        items = [part.strip() for part in items.split(",")]
    clean = []
    for item in items:
        key = str(item).strip().casefold()
        if key in BACKUP_ITEMS and key not in clean:
            clean.append(key)
    if not clean:
        raise ValueError("Select at least one backup item.")
    return clean


def backup_path(data_dir, prefix="OpenBoxBackup", folder=BACKUP_FOLDER):
    stamp = datetime.now().strftime("%Y-%m-%d-%H-%M-%S-%f")
    return Path(data_dir) / folder / f"{prefix}-{stamp}.zip"


def _reject_symlink_components(path):
    component = user_symlink_component(path)
    if component is not None:
        raise ValueError(f"Backup path may not contain symlinks: {component}")


def _read_zip_limited(package, name, max_bytes):
    """Read one archive member, refusing to expand past ``max_bytes``.

    ``ZipInfo.file_size`` comes from the archive's central directory, which the
    archive author controls, so a crafted header can declare a hundred bytes and
    still decompress to gigabytes. Counting the bytes actually streamed is the
    only bound that holds.
    """
    chunks = []
    total = 0
    with package.open(name) as source:
        while True:
            chunk = source.read(min(1024 * 1024, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"Backup member {name} is larger than the allowed size.")
            chunks.append(chunk)
    return b"".join(chunks)


def _restore_target(target_root, relative):
    """The file a member restores to, refusing every symlink on the way.

    ``Path.resolve()`` dereferences symlinks, so testing a *resolved* path with
    ``is_symlink()`` can never fire: an existing ``media/cover.png ->
    media/important.png`` made the restore overwrite ``important.png``, and a
    directory link sent a whole subtree somewhere else. Every component is
    therefore checked exactly as the archive spells it.
    """
    relative = Path(relative)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Backup contains an unsafe path.")
    cursor = target_root
    for part in relative.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError("Backup destination contains a symlink.")
    return cursor


def _archive_relative(target_root, target):
    """The POSIX path of a restore destination inside its item folder."""
    return Path(target).relative_to(target_root).as_posix()


def _restrict_archive_permissions(folder, pattern):
    for existing in Path(folder).glob(pattern):
        if existing.is_symlink():
            continue
        os.chmod(existing, 0o600)


def _write_archive_file(package, source, archive_name):
    """Copy one regular file into the archive. Returns (sha256, size) of the bytes actually written."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(source, flags)
    except OSError as error:
        raise ValueError(f"Backup source could not be opened safely: {source}") from error
    digest = hashlib.sha256()
    size = 0
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"Backup source is not a regular file: {source}")
        with os.fdopen(descriptor, "rb") as input_file:
            descriptor = -1
            with package.open(archive_name, "w") as output:
                while True:
                    chunk = input_file.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                    size += len(chunk)
                    output.write(chunk)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    return digest.hexdigest(), size


def _write_private_archive(archive, populate, prefix="OpenBoxBackup"):
    archive = Path(archive)
    _reject_symlink_components(archive.parent)
    archive.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _reject_symlink_components(archive.parent)
    os.chmod(archive.parent, 0o700)
    _restrict_archive_permissions(archive.parent, f"{prefix}-*.zip")
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{archive.name}.", suffix=".tmp", dir=archive.parent
    )
    temporary = Path(temporary_name)
    os.chmod(temporary, 0o600)
    try:
        with os.fdopen(descriptor, "w+b") as output:
            descriptor = -1
            with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as package:
                populate(package)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, archive)
        os.chmod(archive, 0o600)
        fsync_directory(archive.parent)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def _plugin_secret_names(manifest):
    """Password-format setting names declared by one plugin manifest."""
    settings = manifest.get("settings") if isinstance(manifest, dict) else {}
    properties = settings.get("properties") if isinstance(settings, dict) else {}
    if not isinstance(properties, dict):
        return set()
    return {
        str(name) for name, field in properties.items()
        if isinstance(field, dict) and field.get("format") == "password"
    }


def _plugin_secrets(plugins_root, plugin_id):
    """Password-format setting names for an installed plugin.

    A package that cannot be read contributes no names: there is no schema to
    identify which values are secret, so the state is copied unchanged rather
    than guessing.
    """
    try:
        from plugins import read_manifest

        manifest = read_manifest(Path(plugins_root) / str(plugin_id))
    except (OSError, ValueError):
        return set()
    return _plugin_secret_names(manifest)


def redact_plugin_state(payload, plugins_root):
    """Copy a plugin-state document with password settings blanked.

    Used only for backups. The key is preserved with an empty value so a
    required setting still validates on restore; local values are merged back
    in :func:`merge_preserved_plugin_settings` when a backup is restored.
    """
    if not isinstance(payload, dict):
        return {}
    state = json.loads(json.dumps(payload))
    settings = state.get("settings")
    if not isinstance(settings, dict):
        return state
    for plugin_id, values in settings.items():
        if not isinstance(values, dict):
            continue
        for name in _plugin_secrets(plugins_root, plugin_id):
            if name in values:
                values[name] = ""
    return state


def merge_preserved_plugin_settings(restored, existing, plugins_root):
    """Preserve local password settings that a redacted backup omitted."""
    if not isinstance(restored, dict):
        restored = {}
    if not isinstance(existing, dict):
        existing = {}
    restored_settings = restored.get("settings")
    existing_settings = existing.get("settings")
    if not isinstance(restored_settings, dict) or not isinstance(existing_settings, dict):
        return restored
    for plugin_id, values in restored_settings.items():
        if not isinstance(values, dict):
            continue
        current = existing_settings.get(plugin_id)
        if not isinstance(current, dict):
            continue
        for name in _plugin_secrets(plugins_root, plugin_id):
            if not values.get(name) and current.get(name):
                values[name] = current[name]
    return restored


def create_backup(
    data_dir,
    state,
    items,
    keep=0,
    running_map=None,
    format_version=BACKUP_FORMAT_VERSION,
    prefix="OpenBoxBackup",
    folder=BACKUP_FOLDER,
):
    """Write a backup archive. Format 2 (default) manifests every member's size, mode, and SHA-256.

    The manifest is written last so it can describe the bytes actually archived.
    2.1 writes format 2 only. Format 1 remains readable so archives written by
    1.19.x or the 2.0.x compatibility export still restore.
    """
    if format_version not in WRITABLE_BACKUP_FORMATS:
        if format_version in READABLE_BACKUP_FORMATS:
            raise BackupFormatRetired(
                f"Backup format {format_version} is no longer written by OpenBox 2.1. "
                "Use a 2.0.x build to create a 1.19-compatible export.",
                detail={"retired": format_version, "writable": list(WRITABLE_BACKUP_FORMATS), "since": "2.1.0"},
            )
        raise BackupFormatUnsupported(f"Backup format {format_version} cannot be written.")
    if running_map is not None and games_running(running_map):
        raise ValueError("Close running games before creating a backup.")
    selected = normalize_items(items)
    root = Path(data_dir)
    _reject_symlink_components(root)
    archive = backup_path(root, prefix=prefix, folder=folder)
    manifest = {
        "items": selected,
        # UTC with an explicit offset. A naive local stamp here made a backup
        # written by one backend look older than the live library to the other
        # one in any non-zero UTC offset, which blocked the restore.
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "redacted_secrets": True,
    }
    if format_version == 2:
        manifest.update({
            "format": BACKUP_FORMAT_VERSION,
            "app_version": app_version(),
            "state_schema": STATE_SCHEMA_VERSION,
            "library_id": str(state.get("library_id") or ""),
            "created_by": "openbox",
            "encryption": "none",
        })
    listed = []

    def add_json(package, name, payload):
        data = json.dumps(payload, indent=2).encode("utf-8")
        package.writestr(name, data)
        listed.append({"name": name, "size": len(data), "mode": "0600", "sha256": hashlib.sha256(data).hexdigest()})

    def add_file(package, source, name):
        digest, size = _write_archive_file(package, source, name)
        mode = format(stat.S_IMODE(os.stat(source).st_mode), "04o")
        listed.append({"name": name, "size": size, "mode": mode, "sha256": digest})

    def populate(package):
        if "settings" in selected:
            add_json(package, "settings.json", redact_settings(settings_snapshot(state)))
        if "library" in selected:
            library = redact_state_for_export(state)
            add_json(package, "library.json", library)
        for key in ("media", "plugins", "themes", "extension_data"):
            if key not in selected:
                continue
            folder = root / BACKUP_ITEMS[key]
            _reject_symlink_components(folder)
            if not folder.exists():
                continue
            if folder.is_symlink():
                raise ValueError(f"Backup source is a symlink: {folder}")
            for path in folder.rglob("*"):
                relative = path.relative_to(folder)
                if key == "plugins" and relative.parts and relative.parts[0] == "credentials":
                    # Capability credentials never enter a backup. They are
                    # local-only by design, like the device keychain.
                    continue
                if path.is_symlink():
                    raise ValueError(f"Backup source contains a symlink: {path}")
                if not path.is_file():
                    continue
                member = f"{BACKUP_ITEMS[key]}/{relative.as_posix()}"
                if key == "plugins" and relative.as_posix() == "plugins-state.json":
                    try:
                        plugin_state = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                        plugin_state = {}
                    add_json(package, member, redact_plugin_state(plugin_state, folder))
                    continue
                add_file(package, path, member)
        if format_version == 2:
            manifest["files"] = listed
        package.writestr("manifest.json", json.dumps(manifest, indent=2))

    _write_private_archive(archive, populate, prefix=prefix)
    if keep and keep > 0:
        # Rotate this archive family only: a caller with its own prefix must
        # never prune the user's full/weekly backups.
        rotate_backups(archive.parent, keep, prefix=prefix)
    return archive


def rotate_backups(folder, keep, prefix="OpenBoxBackup"):
    if keep < 1:
        raise ValueError("Backup retention must be at least 1.")
    folder = Path(folder)
    _reject_symlink_components(folder)
    archives = []
    for path in folder.glob(f"{prefix}-*.zip"):
        if path.is_symlink() or not path.is_file():
            continue
        archives.append(path)
    archives.sort(key=lambda path: path.stat().st_mtime)
    for path in archives[:-keep]:
        path.unlink(missing_ok=True)


def _validate_backup_entries(package):
    """Validate every archive member; returns the infolist when all pass."""
    infos = package.infolist()
    if len(infos) > MAX_BACKUP_MEMBERS:
        raise ValueError("Backup contains too many files.")
    total_bytes = 0
    seen_names = set()
    for info in infos:
        name = info.filename
        # Split the raw name, never a Path: ``Path("plugins/./x").parts`` has
        # already dropped the ``.`` that makes the name different from the one
        # the restore compares against.
        parts = name.split("/")
        if len(parts) > 1 and name.endswith("/"):
            parts = parts[:-1]  # a directory entry, not an empty component
        relative = Path(name)
        if not name or "\x00" in name or relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Backup contains an unsafe path.")
        # ``plugins/./plugins-state.json`` is trivial to spell and normalizes onto
        # the real plugin state, so a ``.`` component is refused outright. A
        # backup this module wrote never contains one.
        if any(part in {"", "."} for part in parts) or "\\" in name:
            raise ValueError("Backup contains an unsafe path.")
        # ``C:foo`` is relative on POSIX and drive-qualified on Windows, and
        # ``is_absolute()`` says nothing about it.
        if ":" in parts[0]:
            raise ValueError("Backup contains an unsafe path.")
        normalized = "/".join(parts)
        if normalized in seen_names:
            raise ValueError("Backup contains duplicate entries.")
        seen_names.add(normalized)
        mode = (info.external_attr >> 16) & 0o170000
        if mode in {0o120000, 0o060000}:
            raise ValueError("Backup links are not supported.")
        if info.file_size > MAX_BACKUP_MEMBER_BYTES:
            raise ValueError("Backup member is too large.")
        total_bytes += info.file_size
        if total_bytes > MAX_BACKUP_TOTAL_BYTES:
            raise ValueError("Backup expands beyond the allowed size.")
    return infos


def _load_backup_manifest(package):
    """Parse manifest.json; raises the identical ValueError on any problem."""
    manifest = {}
    if "manifest.json" in package.namelist():
        try:
            manifest = json.loads(_read_zip_limited(package, "manifest.json", MAX_BACKUP_JSON_BYTES))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("Backup manifest is invalid.") from error
        if not isinstance(manifest, dict):
            raise ValueError("Backup manifest is invalid.")
    return manifest


def _verify_manifest_files(package, manifest):
    """Format 2: check every archived member against the manifest before anything is written.

    A manifest with no ``format`` is format 1 (no hashes) and is accepted as written.
    A format above this build's is refused with BACKUP_FORMAT_UNSUPPORTED.
    """
    declared = manifest.get("format", 1)
    if isinstance(declared, bool) or not isinstance(declared, int) or declared < 1:
        raise ValueError("Backup manifest format is invalid.")
    if declared > BACKUP_FORMAT_VERSION:
        raise BackupFormatUnsupported(
            f"This backup uses format {declared}; this build reads formats 1 and {BACKUP_FORMAT_VERSION}. "
            "Install a newer OpenBox."
        )
    if declared < 2:
        return {}
    listed = manifest.get("files")
    if not isinstance(listed, list):
        raise ValueError("Backup manifest lists no files.")
    entries = {}
    for entry in listed:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise ValueError("Backup manifest file entries are invalid.")
        if not re.fullmatch(r"[0-9a-f]{64}", str(entry.get("sha256", ""))) or not isinstance(entry.get("size"), int):
            raise ValueError(f"Backup manifest has no valid hash for {entry['name']}.")
        entries[entry["name"]] = entry
    members = {name for name in package.namelist() if name != "manifest.json" and not name.endswith("/")}
    unlisted = sorted(members - set(entries))
    if unlisted:
        raise ValueError(f"Backup contains files its manifest does not list: {unlisted[0]}")
    missing = sorted(set(entries) - members)
    if missing:
        raise ValueError(f"Backup manifest lists a file missing from the archive: {missing[0]}")
    verified = {}
    read_total = 0
    for name, entry in entries.items():
        # The declared size is a hint from the central directory, so it is
        # checked *and* the real stream is counted against it.
        if package.getinfo(name).file_size != entry["size"]:
            raise ValueError(f"Backup file {name} failed its size check; nothing was restored.")
        digest = hashlib.sha256()
        actual = 0
        with package.open(name) as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                actual += len(chunk)
                read_total += len(chunk)
                if actual > entry["size"] or actual > MAX_BACKUP_MEMBER_BYTES:
                    raise ValueError(f"Backup file {name} failed its size check; nothing was restored.")
                if read_total > MAX_BACKUP_TOTAL_BYTES:
                    raise ValueError("Backup expands beyond the allowed size.")
                digest.update(chunk)
        if actual != entry["size"]:
            raise ValueError(f"Backup file {name} failed its size check; nothing was restored.")
        if digest.hexdigest() != entry["sha256"]:
            raise ValueError(f"Backup file {name} failed its SHA-256 check; nothing was restored.")
        verified[name] = entry
    return verified


def _resolve_restore_items(manifest, selected):
    restore_items = selected or manifest.get("items") or ["library", "settings"]
    return normalize_items(restore_items)


def _check_restore_age(manifest, root, restore_items, force, package):
    created = str(manifest.get("created", "")).strip()
    if not force and created and "library" in restore_items and "library.json" in package.namelist():
        current = root / "library.json"
        if current.is_file():
            try:
                current_time = datetime.fromisoformat(
                    datetime.fromtimestamp(current.stat().st_mtime).isoformat(timespec="seconds")
                )
                backup_time = parse_timestamp(created)
            except (TypeError, ValueError):
                current_time = backup_time = None
            if current_time is not None and backup_time is not None and backup_time < current_time:
                raise ValueError(
                    "This backup is older than the current library. "
                    "Pass force=True to restore it anyway."
                )


def _restore_library(package, root, restore_items):
    """Safety-copy + replace library.json; returns (restored_state, library_file)."""
    if "library" not in restore_items or "library.json" not in package.namelist():
        return None, None
    library_file = root / "library.json"
    if library_file.is_file():
        _reject_symlink_components(library_file)
        with library_file.open("rb") as source:
            atomic_copy_stream(
                source,
                library_file.with_name("library.before-restore.json"),
                mode=0o600,
                max_bytes=MAX_BACKUP_MEMBER_BYTES,
            )
    restored_state = default_state()
    try:
        archived_state = json.loads(_read_zip_limited(package, "library.json", MAX_BACKUP_STATE_BYTES))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("Backup library is invalid.") from error
    if not isinstance(archived_state, dict):
        raise ValueError("Backup library is invalid.")
    restored_state.update(archived_state)
    if not isinstance(restored_state.get("games"), list):
        raise ValueError("Backup library is invalid.")
    return restored_state, library_file


def _restore_settings_from_package(package, root, used):
    target = root / "settings.json"
    with package.open("settings.json") as source:
        atomic_copy_stream(source, target, mode=0o600, max_bytes=_restore_budget(used))
    _account_restored(used, target)


def _restore_media_tree(package, root, restore_items, redacted_secrets=False, used=None):
    used = used if used is not None else {"bytes": 0}
    for key in ("media", "plugins", "themes", "extension_data"):
        if key not in restore_items:
            continue
        prefix = f"{BACKUP_ITEMS[key]}/"
        members = [name for name in package.namelist() if name.startswith(prefix) and not name.endswith("/")]
        raw_root = root / BACKUP_ITEMS[key]
        _reject_symlink_components(raw_root)
        target_root = raw_root.resolve()
        target_root.mkdir(parents=True, exist_ok=True)
        _reject_symlink_components(raw_root)
        for member in members:
            relative = member[len(prefix) :]
            # Walk the path as spelled: resolve() dereferences symlinks, so a
            # link inside target_root redirected the write and the resolved
            # check could never see it.
            target = _restore_target(target_root, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            # Re-walk after mkdir: a link planted in between would survive it.
            target = _restore_target(target_root, relative)
            try:
                target.resolve().relative_to(target_root)
            except ValueError as error:
                raise ValueError("Backup contains an unsafe path.") from error
            # Compare the normalized path: ``plugins/./plugins-state.json`` is
            # the same file but used to skip the merge and the JSON check below.
            if key == "plugins" and _archive_relative(target_root, target) == "plugins-state.json":
                try:
                    payload = json.loads(_read_zip_limited(package, member, MAX_BACKUP_JSON_BYTES))
                except (UnicodeDecodeError, json.JSONDecodeError) as error:
                    raise ValueError("Backup plugin state is invalid.") from error
                if not isinstance(payload, dict):
                    raise ValueError("Backup plugin state is invalid.")
                if redacted_secrets:
                    existing = {}
                    existing_file = raw_root / "plugins-state.json"
                    if existing_file.is_file():
                        try:
                            existing = json.loads(existing_file.read_text(encoding="utf-8"))
                        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                            existing = {}
                    payload = merge_preserved_plugin_settings(payload, existing, raw_root)
                atomic_write_text(
                    target,
                    json.dumps(payload, indent=2) + "\n",
                    mode=0o600,
                )
                _account_restored(used, target)
                continue
            with package.open(member) as source:
                atomic_copy_stream(source, target, mode=0o600, max_bytes=_restore_budget(used))
            _account_restored(used, target)


def _member_item(name):
    """The backup item a member belongs to: its BACKUP_ITEMS key, or ``other``."""
    for key, relative in BACKUP_ITEMS.items():
        prefix = relative.rstrip("/")
        if name == prefix or name.startswith(prefix + "/"):
            return key
    return "other"


def _restore_report(package, verified, restore_items):
    """One row per archive member: whether its hash was checked, and whether this restore writes it."""
    report = []
    for name in sorted(package.namelist()):
        if name.endswith("/"):
            continue
        item = _member_item(name)
        if name == "manifest.json":
            status = "manifest"
        elif item in restore_items:
            status = "restored"
        else:
            status = "skipped"
        report.append({
            "name": name,
            "item": item,
            "size": package.getinfo(name).file_size,
            "verified": name in verified,
            "status": status,
        })
    return report



def _existing_local_settings(root):
    """Existing runtime settings: ``library.json["settings"]`` first, legacy ``settings.json`` second."""
    settings = {}
    library_file = root / "library.json"
    if library_file.is_file():
        try:
            with library_file.open(encoding="utf-8") as handle:
                library = json.load(handle)
        except (OSError, json.JSONDecodeError):
            library = None
        if isinstance(library, dict) and isinstance(library.get("settings"), dict):
            settings.update(library["settings"])
    legacy_file = root / "settings.json"
    if legacy_file.is_file():
        try:
            with legacy_file.open(encoding="utf-8") as handle:
                legacy = json.load(handle)
        except (OSError, json.JSONDecodeError):
            legacy = None
        if isinstance(legacy, dict):
            for key, value in legacy.items():
                settings.setdefault(key, value)
    return settings


def restore_backup(archive_path, data_dir, items=None, running_map=None, force=False):
    if running_map is not None and games_running(running_map):
        raise ValueError("Close running games before restoring a backup.")
    selected = normalize_items(items) if items else None
    root = Path(data_dir)
    _reject_symlink_components(root)
    archive_path = Path(archive_path)
    _reject_symlink_components(archive_path)
    try:
        with zipfile.ZipFile(archive_path) as package:
            _validate_backup_entries(package)
            manifest = _load_backup_manifest(package)
            verified = _verify_manifest_files(package, manifest)
            restore_items = _resolve_restore_items(manifest, selected)
            _check_restore_age(manifest, root, restore_items, force, package)
            restored_state, library_file = _restore_library(package, root, restore_items)
            archived_settings = None
            if "settings" in restore_items and "settings.json" in package.namelist():
                try:
                    archived_settings = json.loads(
                        _read_zip_limited(package, "settings.json", MAX_BACKUP_JSON_BYTES)
                    )
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
                    raise ValueError("Backup settings are invalid.") from error
                if not isinstance(archived_settings, dict):
                    raise ValueError("Backup settings are invalid.")
            
            # Credentials live in library.json["settings"]; settings.json is legacy and usually
            # absent, so reading only settings.json silently wiped every secret on restore.
            existing_settings = _existing_local_settings(root) if manifest.get("redacted_secrets") else {}
            # One central redacted-secrets handling for Days 0-14, Task 4: preserve local credentials when archive omits them.
            if manifest.get("redacted_secrets"):
                if archived_settings is not None:
                    archived_settings = merge_preserved_credentials(archived_settings, existing_settings)
                if restored_state is not None:
                    state_settings = restored_state.get("settings", {})
                    if isinstance(state_settings, dict):
                        restored_state["settings"] = merge_preserved_credentials(state_settings, existing_settings)
            # Merge archived settings into restored library when both are present.
            if archived_settings is not None and restored_state is not None:
                settings = restored_state.setdefault("settings", {})
                if not isinstance(settings, dict):
                    settings = {}
                    restored_state["settings"] = settings
                settings.update(archived_settings)
            # A settings-only restore must update library.json, the file OpenBox reads at runtime.
            if (
                archived_settings is not None
                and restored_state is None
                and "settings" in restore_items
            ):
                target_library = root / "library.json"
                if target_library.is_file():
                    try:
                        with target_library.open(encoding="utf-8") as handle:
                            current_state = json.load(handle)
                    except (OSError, json.JSONDecodeError):
                        current_state = None
                    if isinstance(current_state, dict):
                        current_settings = current_state.get("settings")
                        if not isinstance(current_settings, dict):
                            current_settings = {}
                            current_state["settings"] = current_settings
                        current_settings.update(archived_settings)
                        atomic_write_text(
                            target_library,
                            json.dumps(current_state, indent=2),
                            mode=0o600,
                        )
            import io
            # Format-1 archives carry no per-member manifest, so header sizes
            # are untrusted: charge every extracted file against one cumulative
            # budget (RC-14).
            used = {"bytes": 0}
            if restored_state is not None:
                # Always write the *merged* state. Copying the raw member for a
                # non-redacted archive discarded both the archived-settings merge
                # above and every default_state() key, so a restore could leave
                # behind a library missing the settings it had just merged.
                data = json.dumps(restored_state, indent=2).encode("utf-8")
                atomic_copy_stream(io.BytesIO(data), library_file, mode=0o600, max_bytes=MAX_BACKUP_MEMBER_BYTES)
                _account_restored(used, library_file)
            if archived_settings is not None:
                if manifest.get("redacted_secrets"):
                    data = json.dumps(archived_settings, indent=2).encode("utf-8")
                    atomic_copy_stream(io.BytesIO(data), root / "settings.json", mode=0o600, max_bytes=MAX_BACKUP_MEMBER_BYTES)
                else:
                    _restore_settings_from_package(package, root, used)
            _restore_media_tree(
                package,
                root,
                restore_items,
                bool(manifest.get("redacted_secrets")),
                used,
            )
            files = _restore_report(package, verified, restore_items)
    except zipfile.BadZipFile as error:
        raise ValueError("Backup archive is invalid.") from error
    return {"items": restore_items, "files": files}


# ---------------------------------------------------------------------------
# Backup diff (1.7.2)
# ---------------------------------------------------------------------------


def _library_index(state):
    """`game_id -> game` plus the settings mapping, from one state document."""
    games = {}
    settings = {}
    if not isinstance(state, dict):
        return games, settings
    rows = state.get("games")
    for game in rows if isinstance(rows, list) else []:
        if isinstance(game, dict):
            gid = str(game.get("game_id") or "").strip()
            if gid:
                games[gid] = game
    raw = state.get("settings")
    if isinstance(raw, dict):
        settings = raw
    return games, settings


def _display_name(game, fallback):
    """The most human label a game record offers, for a diff row."""
    if isinstance(game, dict):
        for field in ("name", "title"):
            value = str(game.get(field) or "").strip()
            if value:
                return value
    return fallback


# The fields a restore would overwrite. Kept as a tuple so the diff and the
# detail rows cannot disagree about what "changed" means.
DIFF_FIELDS = (
    "name", "title", "platform", "genre", "rating", "progress",
    "favorite", "hidden", "play_count", "playtime_seconds",
    "price_paid_cents", "price_currency",
)
# A diff row per game is fine; a diff row per *changed field* on a 20,000-game
# library is not. The lists are capped and the untruncated counts are reported
# separately, because a capped list that does not announce itself is worse than
# no list at all.
DIFF_PREVIEW_LIMIT = 200


def diff_manifests(current_state, archive_path, limit=DIFF_PREVIEW_LIMIT):
    """Compare the current library state against a backup archive (ADR 0019).

    Two vocabularies come out of this, and conflating them is the trap. The
    1.7.2 keys are *set* names relative to the current library: ``added`` is
    what the current library has that the backup lacks -- which is precisely
    what a restore would **delete**. The ``restore`` block is the same three
    sets named for what the user is about to lose, and it is the only one the
    UI reads; the set names stay for the documented 1.7.2 contract.

    Returns a dict with:
      - added / removed / changed: game_id lists, capped at ``limit``
      - restore: {will_remove, will_add, will_change}, each
        ``{total, truncated, rows}`` with display names, and per-field
        ``{from, to}`` detail on the changed rows
      - settings: whether a restore would move settings at all, whether the
        archive actually carries them, and whether they differ
      - truncated: which of the three lists lost rows
      - summary: {added, removed, changed, total} -- always the true counts

    Raises ValueError if the archive is invalid.
    """
    cap = max(0, int(limit))
    current_games, current_settings = _library_index(current_state)
    try:
        with zipfile.ZipFile(str(archive_path), "r") as package:
            # The diff parses the same members a restore does, so it needs the
            # same entry limits before it reads anything.
            _validate_backup_entries(package)
            manifest = _load_backup_manifest(package)
            names = set(package.namelist())
            backup_games, backup_settings = ({}, {})
            # Whether the archive carries settings *at all*. A media-only backup
            # carries none, and comparing against an empty block would report
            # every live key as a change.
            backup_carries_settings = False
            if "library.json" in names:
                try:
                    backup_state = json.loads(
                        _read_zip_limited(package, "library.json", MAX_BACKUP_STATE_BYTES)
                    )
                except (UnicodeDecodeError, json.JSONDecodeError):
                    backup_state = None
                if isinstance(backup_state, dict) and isinstance(backup_state.get("settings"), dict):
                    backup_carries_settings = True
                backup_games, backup_settings = _library_index(backup_state)
            # A settings-only backup has no library.json settings block: its
            # payload is settings.json, which restore_backup() lays over the
            # library's settings. Reading only library.json reported "no
            # settings change" for exactly the backup that changes settings.
            if "settings.json" in names:
                try:
                    archived_settings = json.loads(
                        _read_zip_limited(package, "settings.json", MAX_BACKUP_JSON_BYTES)
                    )
                except (UnicodeDecodeError, json.JSONDecodeError):
                    archived_settings = None
                if isinstance(archived_settings, dict):
                    backup_settings = archived_settings
                    backup_carries_settings = True
    except zipfile.BadZipFile as error:
        raise ValueError("Backup archive is invalid.") from error

    current_ids = set(current_games)
    backup_ids = set(backup_games)

    # Current-only: a restore deletes these.
    removed_by_restore = sorted(current_ids - backup_ids)
    # Backup-only: a restore brings these back.
    added_by_restore = sorted(backup_ids - current_ids)

    changed_rows = []
    for gid in sorted(current_ids & backup_ids):
        cur = current_games.get(gid) or {}
        bak = backup_games.get(gid) or {}
        # `from` is what the user has now, `to` is what the restore leaves
        # behind; the preview renders them as `current -> backup`. Emitting
        # `bak -> cur` showed the inverse of what the restore would do.
        fields = {
            field: {"from": cur.get(field), "to": bak.get(field)}
            for field in DIFF_FIELDS
            if cur.get(field) != bak.get(field)
        }
        if fields:
            changed_rows.append({
                "game_id": gid,
                "name": _display_name(cur, gid) or _display_name(bak, gid),
                "fields": fields,
            })

    # A redacted archive stores settings with the credential keys removed and
    # every webhook secret rewritten to ``secret_set``, so comparing the live
    # settings against it directly always reports a change and names the
    # credential keys. Redact the live copy the same way first.
    if manifest.get("redacted_secrets"):
        current_settings = redact_settings(current_settings)
    # No `bool(...)` guard on either side: a settings block that is empty on one
    # side is a real difference (that is how a restore deletes, or adds, every
    # key), and the guard used to hide it.
    settings_changed = backup_carries_settings and current_settings != backup_settings
    settings_keys = []
    if backup_carries_settings:
        settings_keys = sorted(
            key for key in set(current_settings) | set(backup_settings)
            if current_settings.get(key) != backup_settings.get(key)
        )
    # A legacy archive may carry no `items` list; restore_backup() then defaults
    # to library+settings, so the preview has to describe the same restore.
    manifest_items = _resolve_restore_items(manifest, None)
    # `library.json` is a whole-state export, so it carries a settings block even
    # for a library-only backup. Comparing it is legitimate -- that is what
    # `differs` means -- but it says nothing about what a *restore* would write,
    # which is `restored`, and those two must not be conflated. `present` is the
    # third term: a half-written archive whose manifest lists settings it does
    # not carry would otherwise warn about a payload that cannot be written.
    settings_restored = "settings" in manifest_items
    settings_present = "settings.json" in names

    def section(gids, rows=None):
        return {
            "total": len(gids),
            "truncated": len(gids) > cap,
            "rows": (rows if rows is not None else [
                {"game_id": gid, "name": _display_name(current_games.get(gid), gid)}
                for gid in gids[:cap]
            ]),
        }

    return {
        "added": removed_by_restore[:cap],
        "removed": added_by_restore[:cap],
        "changed": [row["game_id"] for row in changed_rows[:cap]],
        "restore": {
            "will_remove": section(removed_by_restore),
            "will_add": section(
                added_by_restore,
                [{"game_id": gid, "name": _display_name(backup_games.get(gid), gid)} for gid in added_by_restore[:cap]],
            ),
            "will_change": section(
                [row["game_id"] for row in changed_rows],
                changed_rows[:cap],
            ),
        },
        "settings": {
            # `restored` is what restore_backup() would act on; `present` is what
            # the archive physically holds. They disagree on a truncated write.
            "restored": settings_restored,
            "present": settings_present,
            # The UI's question: would a restore move my settings? Not "does the
            # archive's settings block differ", which is true for library-only
            # backups too and would warn about a restore that cannot happen.
            "would_change": bool(settings_changed and settings_restored and settings_present),
            "differs": settings_changed,
            "redacted_secrets": bool(manifest.get("redacted_secrets")),
            "keys_changed": settings_keys[:cap],
        },
        "truncated": {
            "added": len(removed_by_restore) > cap,
            "removed": len(added_by_restore) > cap,
            "changed": len(changed_rows) > cap,
            "limit": cap,
        },
        # Kept flat because ADR 0019 documents it; `settings.changed` is the same
        # fact and exists so the UI reads one object.
        "settings_changed": settings_changed,
        "summary": {
            "added": len(removed_by_restore),
            "removed": len(added_by_restore),
            "changed": len(changed_rows),
            "total": len(current_ids),
        },
    }
