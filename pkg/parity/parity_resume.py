"""Quick Resume & Moments core plumbing (Work Package B, Rust parity).

Captures and replays emulator save-states for adapters that declare a safe
``state:`` block in ``emulator_defs/*.yaml``. States live under
``<data_parent>/resume_states/<stable-key>/`` with generation-first atomic
commits (write + fsync new generation file first, then atomically publish
``state.json`` referencing it) so a failed capture can never erase or relabel
an earlier valid capture.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from pkg.parity.launch_tokens import apply_tokens  # noqa: E402
from pkg.parity.parity_emulator_defs import (  # noqa: E402
    STATE_KINDS,
    apply_core_override,
    detect_adapter_for_platform,
    detect_adapter_prefix,
    effective_core_for_adapter,
    find_adapter,
)

LOGGER = logging.getLogger("openbox")

RESUME_DIRNAME = "resume_states"
STATE_META = "state.json"
RA_CONFIG_NAME = "openbox-session.cfg"
RESUME_BASENAME = "resume"
RESUME_SLOT = "openbox-resume"
CAPTURE_SLOT = "openbox-session"
RESUME_SLOT_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
ARCHIVE_DIRNAME = "archive"
MOMENTS_DIRNAME = "moments"
GENERATIONS_DIRNAME = "generations"
ARCHIVE_LIMIT = 20

MAX_STATE_FILE_BYTES = 256 * 1024 * 1024
MAX_SCAN_CANDIDATES = 256
MAX_SCAN_DEPTH = 4
_STREAM_BUF_SIZE = 64 * 1024
_STATE_SUFFIXES = (".state.auto", ".state")

_EXCLUDED_EXTENSIONS = frozenset({
    "png", "jpg", "jpeg", "webp", "gif", "bmp", "ico", "svg", "tif", "tiff",
    "cfg", "ini", "conf", "json", "yaml", "yml", "toml", "xml", "txt", "log", "md",
    "zip", "7z", "tar", "gz", "tgz", "bz2", "xz", "rar", "zst",
    "tmp", "part", "partial", "staging", "lock", "swp",
})
_RETROARCH_EXCLUDED_EXTENSIONS = frozenset({"srm", "rtc", "bsv", "lpl", "opt", "rmp"})
_RA_HARDCORE_EMULATORS = frozenset({
    "retroarch", "org.libretro.retroarch",
    "dolphin", "org.dolphinemulator.dolphin", "org.dolphinemu.dolphin-emu",
    "pcsx2", "net.pcsx2.pcsx2",
    "duckstation", "org.duckstation.duckstation",
    "ppsspp", "org.ppsspp.ppsspp",
})
_RA_SESSION_OWNED_KEYS = frozenset({
    "savestate_auto_save",
    "savestate_auto_load",
    "savestate_directory",
    "sort_savestates_enable",
    "sort_savestates_by_content_enable",
    "savestate_thumbnail_enable",
    "state_slot",
    "network_cmd_enable",
})

_ARMED_LOCK = threading.Lock()
_ARMED_LAUNCHES: dict[str, dict] = {}
_MAX_ARMED_CACHE = 64


@dataclass(frozen=True)
class CaptureLimits:
    max_state_bytes: int = MAX_STATE_FILE_BYTES
    max_candidates: int = MAX_SCAN_CANDIDATES
    max_depth: int = MAX_SCAN_DEPTH


class ResumeError(ValueError):
    """Structured refusal carrying HTTP status, stable code, and machine reason."""

    def __init__(self, status: int, code: str, reason: str, message: str):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.reason = str(reason)
        self.message = str(message)


def _record_armed_launch(launch_id: str, armed: dict) -> None:
    if not launch_id:
        return
    with _ARMED_LOCK:
        while len(_ARMED_LAUNCHES) >= _MAX_ARMED_CACHE:
            _ARMED_LAUNCHES.pop(next(iter(_ARMED_LAUNCHES)), None)
        _ARMED_LAUNCHES[launch_id] = armed


def pop_armed_launch(launch_id: str) -> dict | None:
    if not launch_id:
        return None
    with _ARMED_LOCK:
        return _ARMED_LAUNCHES.pop(launch_id, None)


def peek_armed_launch(launch_id: str) -> dict | None:
    """Read one armed-launch record without consuming it.

    The post-session capture pops the record, so the launch path must only look
    at what was actually armed (the revalidated state file a resume loaded).
    """
    if not launch_id:
        return None
    with _ARMED_LOCK:
        armed = _ARMED_LAUNCHES.get(launch_id)
        return dict(armed) if isinstance(armed, dict) else None


def validate_resume_slot(value):
    """Validate a stored ``resume_slot``; ``""`` means the default slot."""
    if value is None or str(value) == "":
        return ""
    slot = str(value)
    if not RESUME_SLOT_PATTERN.fullmatch(slot):
        raise ValueError("Resume slot must be 1-32 letters, digits, '-' or '_'.")
    return slot


def _stored_slot(game) -> str:
    """The game's stored ``resume_slot``, or ``""`` when it is not valid.

    A legacy or hand-edited slot must not take down a *read* path: the write
    paths validate it and raise a structured `ResumeError` instead
    (`arm_resume_launch`), matching Rust's `unwrap_or_default()` (PP-265).
    """
    try:
        return validate_resume_slot((game or {}).get("resume_slot"))
    except ValueError:
        return ""


def resume_slot_for(game):
    """Slot name used when capturing: ``game['resume_slot']`` or the default."""
    return validate_resume_slot((game or {}).get("resume_slot")) or CAPTURE_SLOT


def resume_state_name_for(game):
    """Slot name passed to the emulator when resuming a captured state."""
    return validate_resume_slot((game or {}).get("resume_slot")) or RESUME_SLOT


def resume_root(data_parent):
    """Return ``<data_parent>/resume_states`` (sibling of the library JSON)."""
    return Path(data_parent) / RESUME_DIRNAME


def state_key(game):
    """Stable per-game directory key: game_id sanitized, else a content hash."""
    stable = str((game or {}).get("game_id") or "").strip()
    if stable:
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", stable)
        safe = "game" if safe in {"", ".", ".."} else safe
        if safe != stable or len(safe) > 80:
            digest = hashlib.sha1(stable.encode("utf-8")).hexdigest()[:12]
            safe = f"{safe[:80 - len(digest) - 1]}-{digest}"
        return safe
    return hashlib.sha1(
        f"{(game or {}).get('name', '')}|{(game or {}).get('path', '')}".encode("utf-8")
    ).hexdigest()[:16]


def _is_symlink_or_reparse(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return stat.S_ISLNK(st.st_mode) or bool(attrs & reparse)


def state_dir_for(game, data_parent):
    root = resume_root(data_parent)
    if _is_symlink_or_reparse(root):
        raise ValueError("Resume states root must not be a symlink.")
    candidate = root / state_key(game)
    if _is_symlink_or_reparse(candidate):
        raise ValueError("Resume state directory must not be a symlink.")
    resolved_root = root.resolve()
    resolved = candidate.resolve(strict=False)
    if resolved == resolved_root or resolved_root not in resolved.parents:
        raise ValueError("Resume state directory escapes the OpenBox data root.")
    return resolved


def adapter_state(adapter):
    """Tolerant accessor for a normalized adapter's ``state`` block."""
    state = adapter.get("state") if isinstance(adapter, dict) else None
    if not isinstance(state, dict):
        return {"kind": "none", "template": [], "capture": [], "glob": []}
    kind = state.get("kind")
    return {
        "kind": kind if kind in STATE_KINDS else "none",
        "template": [str(item) for item in (state.get("template") or [])],
        "capture": [str(item) for item in (state.get("capture") or [])],
        "glob": [str(item) for item in (state.get("glob") or [])],
    }


def has_auto_capture(state: dict) -> bool:
    return state.get("kind") != "none" and bool(state.get("capture"))


def _is_retroarch_adapter(adapter: dict | None) -> bool:
    if not isinstance(adapter, dict):
        return False
    aid = str(adapter.get("adapter_id") or "").casefold()
    eid = str(adapter.get("emulator_id") or "").casefold()
    return adapter_state(adapter)["kind"] == "retroarch" or aid.startswith("retroarch-") or "retroarch" in eid


def _is_mame_adapter(adapter: dict | None) -> bool:
    if not isinstance(adapter, dict):
        return False
    combined = f"{adapter.get('adapter_id') or ''} {adapter.get('emulator_id') or ''}".casefold()
    return "mame" in combined


def detect_unsafe_state_template(adapter: dict | None) -> str | None:
    """Detect unsafe legacy RetroArch templates passing ``-s`` / ``--save`` (SRAM)."""
    if not _is_retroarch_adapter(adapter):
        return None
    state = adapter_state(adapter)
    msg = (
        "Unsafe legacy RetroArch definition: '-s' sets SRAM (battery saves), "
        "not save states. Update or roll back the local emulator definition "
        "to re-enable Quick Resume."
    )
    for items in (state["template"], state["capture"]):
        for token in items:
            trimmed = str(token).strip()
            if trimmed in ("-s", "--save") or trimmed.startswith(("-s=", "--save=")):
                return msg
    return None


def is_hardcore_restricted(game: dict | None, adapter: dict | None, settings: dict | None) -> bool:
    """True when RetroAchievements Hardcore mode disables save-state loading."""
    if not bool((settings or {}).get("ra_hardcore")):
        return False
    if str((game or {}).get("ra_game_id") or "").strip() or _is_retroarch_adapter(adapter):
        return True
    if not isinstance(adapter, dict):
        return False
    eid = str(adapter.get("emulator_id") or "").strip().casefold()
    aid = str(adapter.get("adapter_id") or "").strip().casefold()
    return any(eid == k or aid.startswith(k) for k in _RA_HARDCORE_EMULATORS)


def _safe_single_component(raw: str) -> str:
    trimmed = str(raw or "").strip()
    if not trimmed or trimmed in {".", ".."} or any(ch in trimmed for ch in ("/", "\\", "\0")):
        return ""
    return trimmed


def _rom_stem_for(game: dict | None) -> str:
    raw = str((game or {}).get("path") or "").strip()
    return _safe_single_component(Path(raw).stem) if raw else ""


def _is_manual_ra_slot_name(name: str, rom_stem: str) -> bool:
    base = f"{rom_stem}.state"
    return name == base or (name.startswith(base) and name[len(base):].isdigit())


def _iter_dir(directory: Path):
    """Sorted directory entries, or nothing when the directory is unreadable.

    A single unreadable subdirectory or a file that vanishes mid-walk must not
    take down ``resume_status``/``arm_resume_launch``; the Rust walker already
    ignores ``read_dir`` errors (PP-205).
    """
    try:
        return sorted(directory.iterdir(), key=lambda p: p.name)
    except OSError:
        return []


def _find_manual_slot_in_dir(directory: Path, rom_stem: str, max_depth: int) -> Path | None:
    if not directory.is_dir():
        return None
    for path in _iter_dir(directory):
        if _is_symlink_or_reparse(path):
            continue
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and _is_manual_ra_slot_name(path.name, rom_stem):
            return path
        if stat.S_ISDIR(st.st_mode) and max_depth > 0:
            found = _find_manual_slot_in_dir(path, rom_stem, max_depth - 1)
            if found is not None:
                return found
    return None


def _parse_ra_cfg_value(text: str, key: str) -> str | None:
    result = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        lhs, rhs = line.split("=", 1)
        if lhs.strip() == key:
            val = rhs.strip()
            result = val[1:-1].strip() if len(val) >= 2 and val.startswith('"') and val.endswith('"') else val
    return result


def _default_ra_config_paths(adapter: dict, *, which=None) -> list[Path]:
    prefix = detect_adapter_prefix(adapter, which=which or shutil.which)
    home = Path.home()
    if prefix and prefix[0] == "flatpak":
        return [home / ".var" / "app" / "org.libretro.RetroArch" / "config" / "retroarch" / "retroarch.cfg"]
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    candidates = [Path(xdg) / "retroarch" / "retroarch.cfg"] if xdg else []
    candidates.append(home / ".config" / "retroarch" / "retroarch.cfg")
    # RetroArch's own defaults off Linux.  Without them a macOS/Windows user's
    # existing manual slots were invisible, so Quick Resume isolated
    # `savestate_directory` and hid them (PP-208).
    if _is_macos():
        candidates.append(
            home / "Library" / "Application Support" / "RetroArch"
            / "config" / "retroarch.cfg"
        )
    if _is_windows():
        appdata = os.environ.get("APPDATA", "").strip()
        if not appdata:
            appdata = str(home / "AppData" / "Roaming")
        candidates.append(Path(appdata) / "RetroArch" / "retroarch.cfg")
    return candidates


def _is_macos() -> bool:
    return sys.platform == "darwin"


def _is_windows() -> bool:
    return os.name == "nt"


def detect_retroarch_manual_slots_with_configs(
    game: dict, state_dir: Path, config_paths: list[Path]
) -> Path | None:
    """Return an existing manual RetroArch slot path if isolating ``state_dir`` would hide it."""
    rom_path_str = str((game or {}).get("path") or "").strip()
    rom_stem = _rom_stem_for(game)
    if not rom_path_str or not rom_stem:
        return None
    resolved_sdir = state_dir.resolve(strict=False)

    rom_dir = Path(rom_path_str).parent
    if rom_dir.is_dir() and rom_dir.resolve(strict=False) != resolved_sdir:
        found = _find_manual_slot_in_dir(rom_dir.resolve(strict=False), rom_stem, 0)
        if found is not None:
            return found

    for cfg_path in config_paths:
        try:
            text = Path(cfg_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        raw_dir = _parse_ra_cfg_value(text, "savestate_directory") or ""
        if not raw_dir or raw_dir.casefold() == "default":
            cand_dir = Path(cfg_path).parent / "states"
        elif raw_dir.startswith("~/"):
            cand_dir = Path.home() / raw_dir[2:]
        elif raw_dir.startswith(":/"):
            cand_dir = Path(cfg_path).parent / raw_dir[2:]
        else:
            cand_dir = Path(raw_dir)
        if not cand_dir.is_dir():
            continue
        resolved_cand = cand_dir.resolve(strict=False)
        if resolved_cand == resolved_sdir or resolved_sdir in resolved_cand.parents:
            continue
        sorted_flag = (
            (_parse_ra_cfg_value(text, "sort_savestates_enable") or "").casefold() == "true"
            or (_parse_ra_cfg_value(text, "sort_savestates_by_content_enable") or "").casefold() == "true"
        )
        found = _find_manual_slot_in_dir(resolved_cand, rom_stem, 1 if sorted_flag else 0)
        if found is not None:
            return found
    return None


def detect_retroarch_manual_slots(
    game: dict, state_dir: Path, adapter: dict | None, *, config_paths=None, which=None
) -> Path | None:
    if not _is_retroarch_adapter(adapter):
        return None
    paths = [Path(p) for p in config_paths] if config_paths is not None else _default_ra_config_paths(adapter, which=which)
    return detect_retroarch_manual_slots_with_configs(game, state_dir, paths)


def adapter_for_launch(game, profiles=None, *, which=None):
    """Return ``(adapter, precedence)`` mirroring ``resolve_launch``."""
    which = which or shutil.which
    profiles = profiles or {}
    if str(game.get("launch", "") or "").strip():
        return None, "game_launch"
    adapter = find_adapter(game.get("emulator_adapter_id", ""), game.get("emulator_id", ""))
    if adapter and detect_adapter_prefix(adapter, which=which):
        return apply_core_override(adapter, game), "game_adapter"
    platform = str(game.get("platform", "") or "")
    if str(profiles.get(platform, "") or "").strip():
        return None, "platform_profile"
    detected = detect_adapter_for_platform(platform, which=which)
    if detected:
        return apply_core_override(detected, game), "registry_adapter"
    return None, "direct_exe"


def _flatpak_version(app_id):
    """Best-effort ``flatpak info --show-version`` for fingerprinting."""
    try:
        result = subprocess.run(
            ["flatpak", "info", "--show-version", str(app_id)],
            capture_output=True, text=True, timeout=3, check=False,
        )
        stdout = result.stdout
        return stdout.strip() or None if isinstance(stdout, str) else None
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        return None


def emulator_fingerprint(adapter, *, which=None):
    """Version stamp for stale detection, including the selected libretro core."""
    which = which or shutil.which
    prefix = detect_adapter_prefix(adapter, which=which) if adapter else []
    if not prefix:
        return "uninstalled"
    core = effective_core_for_adapter(adapter, prefix)

    def file_stamp(path):
        try:
            st = os.stat(path)
            return f"{path}:{st.st_mtime_ns}:{st.st_size}"
        except OSError:
            return f"{path}:unknown"

    core_stamp = f"|core:{file_stamp(core) if os.path.isabs(core) else core}" if core else ""
    if prefix[0] == "flatpak":
        app_id = prefix[-1] if len(prefix) > 1 else ""
        return f"flatpak:{app_id}:{_flatpak_version(app_id) or 'unknown'}{core_stamp}"
    return f"{file_stamp(prefix[0])}{core_stamp}"


def _safe_state_path(state_dir, path):
    """Return a state path only when it has no symlinks/reparse points and stays inside ``state_dir``."""
    state_dir, path = Path(state_dir), Path(path)
    if _is_symlink_or_reparse(state_dir):
        return None
    try:
        resolved_dir = state_dir.resolve(strict=False)
        rel = path.relative_to(state_dir)
    except (OSError, RuntimeError, ValueError):
        return None
    if not rel.parts or any(part in {"", ".", ".."} for part in rel.parts):
        return None
    cur = state_dir
    for part in rel.parts:
        cur = cur / part
        if _is_symlink_or_reparse(cur):
            return None
    resolved = cur.resolve(strict=False)
    try:
        resolved.relative_to(resolved_dir)
    except ValueError:
        return None
    return None if resolved == resolved_dir else resolved


def _safe_state_file(state_dir, relative):
    """Resolve a state filename without following links or escaping its dir."""
    if not isinstance(relative, str) or not relative.strip() or "\0" in relative:
        return None
    raw = Path(relative.strip().replace("\\", "/"))
    if raw.is_absolute():
        return None
    resolved = _safe_state_path(state_dir, Path(state_dir) / raw)
    if resolved is None:
        return None
    try:
        return resolved if stat.S_ISREG(os.lstat(resolved).st_mode) else None
    except OSError:
        return None


def _load_meta_checked(state_dir: Path) -> tuple[str, dict | None, str]:
    """Return ``('absent'|'valid'|'corrupt', meta, detail)``."""
    meta_path = state_dir / STATE_META
    try:
        st = os.lstat(meta_path)
    except FileNotFoundError:
        return "absent", None, ""
    except OSError as error:
        # A race, a dead mount, or a permission problem: report it instead of
        # letting it escape as a 500 out of resume_status (PP-205).
        return "corrupt", None, f"state.json could not be read: {error}"
    if _is_symlink_or_reparse(meta_path) or not stat.S_ISREG(st.st_mode) or st.st_size > 2 * 1024 * 1024:
        return "corrupt", None, "state.json is not a valid regular file."
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "corrupt", None, "state.json contains invalid JSON."
    if not isinstance(meta, dict):
        return "corrupt", None, "state.json must contain a JSON object."
    return "valid", meta, ""


def load_meta(game, data_parent):
    """Read ``state.json`` for a game; missing/corrupt files read as absent."""
    kind, meta, _detail = _load_meta_checked(state_dir_for(game, data_parent))
    return meta if kind == "valid" else None


def is_stale(meta, adapter, *, which=None):
    """True when the stored adapter id or emulator fingerprint drifted."""
    if not meta:
        return False
    if str(meta.get("adapter_id") or "") != str(adapter.get("adapter_id") or ""):
        return True
    return str(meta.get("emulator_version") or "") != emulator_fingerprint(adapter, which=which)


def _is_slot_changed(meta: dict, game: dict) -> bool:
    if meta.get("slot") is None:
        return False
    return str(meta.get("slot") or "") != _stored_slot(game)


# ---------------------------------------------------------------------------
# Streaming SHA-256, bounded atomic writes & fsync helpers (B3)
# ---------------------------------------------------------------------------

def _fsync_dir(directory: Path) -> None:
    if os.name != "nt":
        try:
            fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass


def _stream_file_bounded(
    src: Path, *, max_bytes: int = MAX_STATE_FILE_BYTES, dst_fd: int | None = None
) -> tuple[str, int, int]:
    if _is_symlink_or_reparse(src):
        raise ValueError("not-regular-file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        rfd = os.open(src, flags)
    except OSError as exc:
        raise ValueError(f"io-error:{exc}") from exc
    try:
        before = os.fstat(rfd)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("not-regular-file")
        if before.st_size == 0:
            raise ValueError("empty")
        if before.st_size > max_bytes:
            raise ValueError("size-limit-exceeded")
        hasher = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(rfd, _STREAM_BUF_SIZE)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("size-limit-exceeded")
            hasher.update(chunk)
            if dst_fd is not None:
                view = memoryview(chunk)
                while view:
                    view = view[os.write(dst_fd, view):]
        after = os.fstat(rfd)
        if total == 0 or after.st_size != total or total != before.st_size or after.st_mtime_ns != before.st_mtime_ns:
            raise ValueError("incomplete-file")
        return hasher.hexdigest(), total, after.st_mtime_ns
    finally:
        os.close(rfd)


def streaming_sha256_bounded(path: Path, max_bytes: int = MAX_STATE_FILE_BYTES) -> tuple[str, int, int]:
    """Stream a regular file computing SHA-256 while enforcing nonempty, size cap, and stability."""
    return _stream_file_bounded(path, max_bytes=max_bytes)


def _atomic_copy_state_file(src: Path, dst: Path, max_bytes: int = MAX_STATE_FILE_BYTES) -> tuple[str, int, int]:
    """Stream-copy ``src`` to temp file in ``dst.parent``, fsync, chmod 0600, atomic replace."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if _is_symlink_or_reparse(dst.parent) or _is_symlink_or_reparse(dst):
        raise ValueError("not-regular-file")
    tmp_path = dst.parent / f".stage-{secrets.token_hex(8)}.tmp"
    wflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    wfd = os.open(tmp_path, wflags, 0o600)
    try:
        digest, total, _src_mtime = _stream_file_bounded(src, max_bytes=max_bytes, dst_fd=wfd)
        os.fsync(wfd)
        os.close(wfd)
        wfd = None
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, dst)
        _fsync_dir(dst.parent)
        return digest, total, os.stat(dst).st_mtime_ns
    except BaseException:
        if wfd is not None:
            os.close(wfd)
        tmp_path.unlink(missing_ok=True)
        raise


def _write_state_text(path, text):
    """Write one state-local text file without following its final symlink."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        output = os.fdopen(descriptor, "w", encoding="utf-8")
    except BaseException:
        os.close(descriptor)
        raise
    with output:
        output.write(text)
        output.flush()
        os.fsync(output.fileno())


def _atomic_write_state_text(path: Path, text: str) -> None:
    """Atomically write ``text`` to ``path`` via sibling temp + fsync + replace."""
    if _is_symlink_or_reparse(path) or _is_symlink_or_reparse(path.parent):
        raise OSError("Refusing to write through a symlink.")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{secrets.token_hex(6)}.tmp"
    try:
        _write_state_text(tmp, text)
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Bounded glob matcher & recursive scanner (B2.2)
# ---------------------------------------------------------------------------

def match_segment_glob(pattern: str, text: str) -> bool:
    """Linear wildcard matcher for one path segment supporting ``*`` and ``?``."""
    pi = ti = 0
    star_pi = -1
    star_ti = 0
    plen, tlen = len(pattern), len(text)
    while ti < tlen:
        if pi < plen and (pattern[pi] == "?" or pattern[pi] == text[ti]):
            pi += 1
            ti += 1
        elif pi < plen and pattern[pi] == "*":
            star_pi, star_ti, pi = pi, ti, pi + 1
        elif star_pi != -1:
            star_ti += 1
            pi, ti = star_pi + 1, star_ti
        else:
            return False
    while pi < plen and pattern[pi] == "*":
        pi += 1
    return pi == plen


def match_rel_path_glob(pattern: str, rel_posix: str) -> bool:
    """Bounded path glob matcher supporting ``*``, ``?``, and ``**``."""
    p_segs = [s for s in str(pattern or "").strip().replace("\\", "/").split("/") if s]
    t_segs = [s for s in str(rel_posix or "").strip().replace("\\", "/").split("/") if s]
    if not p_segs or not t_segs:
        return False
    m, n = len(p_segs), len(t_segs)
    dp = [[False] * (n + 1) for _ in range(m + 1)]
    dp[0][0] = True
    for i in range(1, m + 1):
        if p_segs[i - 1] == "**":
            dp[i][0] = dp[i - 1][0]
    for i in range(1, m + 1):
        for j in range(1, n + 1):
            if p_segs[i - 1] == "**":
                dp[i][j] = dp[i - 1][j] or dp[i][j - 1]
            elif dp[i - 1][j - 1] and match_segment_glob(p_segs[i - 1], t_segs[j - 1]):
                dp[i][j] = True
    return dp[m][n]


def _is_excluded_filename(name: str, kind: str) -> bool:
    if not name or name in {STATE_META, RA_CONFIG_NAME} or name.startswith((".", "thumb.")):
        return True
    lower = name.lower()
    if "." in lower:
        ext = lower.rsplit(".", 1)[1]
        return ext in _EXCLUDED_EXTENSIONS or (kind == "retroarch" and ext in _RETROARCH_EXCLUDED_EXTENSIONS)
    return False


class _ScanBoundExceeded(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _scan_state_candidates(
    state_dir: Path, kind: str, globs: list[str], limits: CaptureLimits
) -> list[tuple[Path, str, int, int]]:
    """Bounded recursive walker returning ``(resolved_path, rel_posix, size, mtime_ns)``."""
    if not state_dir.is_dir():
        return []
    resolved_root = state_dir.resolve()
    patterns = list(globs) if globs else ["*"]
    seen: set[str] = set()
    files: list[tuple[Path, str, int, int]] = []
    visited = [0]

    def walk(directory: Path, rel_prefix: str, depth: int) -> None:
        for path in _iter_dir(directory):
            name = path.name
            if name.startswith(".") or _is_symlink_or_reparse(path):
                continue
            rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name
            try:
                st = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                if depth == 0 and name in {ARCHIVE_DIRNAME, MOMENTS_DIRNAME, GENERATIONS_DIRNAME}:
                    continue
                if depth >= limits.max_depth:
                    raise _ScanBoundExceeded("depth-limit-exceeded")
                walk(path, rel_posix, depth + 1)
                continue
            if not stat.S_ISREG(st.st_mode) or _is_excluded_filename(name, kind):
                continue
            if not any(match_rel_path_glob(pat, rel_posix) for pat in patterns):
                continue
            visited[0] += 1
            if visited[0] > limits.max_candidates:
                raise _ScanBoundExceeded("candidate-limit-exceeded")
            try:
                resolved_file = path.resolve()
            except OSError:
                continue
            if resolved_root in resolved_file.parents and rel_posix not in seen:
                seen.add(rel_posix)
                files.append((resolved_file, rel_posix, st.st_size, st.st_mtime_ns))

    walk(state_dir, "", 0)
    return files


# ---------------------------------------------------------------------------
# RetroArch appendconfig & staging (B2.1, B2.2)
# ---------------------------------------------------------------------------

def _extract_appendconfig_paths(argv: list[str]) -> list[Path]:
    out: list[Path] = []
    idx = 0
    while idx < len(argv):
        arg = str(argv[idx])
        raw_val = None
        if arg == "--appendconfig":
            idx += 1
            raw_val = str(argv[idx]) if idx < len(argv) else ""
        elif arg.startswith("--appendconfig="):
            raw_val = arg.split("=", 1)[1]
        if raw_val:
            out.extend(Path(p.strip()) for p in re.split(r"[|,]", raw_val) if p.strip())
        idx += 1
    return out


def _collect_merged_ra_lines(argv: list[str], state: dict | None, platform: str) -> tuple[list[str], list[Path]]:
    """Concatenate the ``--appendconfig`` files RetroArch will load.

    RetroArch applies ``.cfg`` lines in order and the **last** write for a key
    wins, so a later file (a plugin or user ``extra_args`` override) must
    replace an earlier one instead of being discarded (PP-206).
    """
    merged: list[str] = []
    unreadable: list[Path] = []
    key_line: dict[str, int] = {}

    def push_line(line: str) -> None:
        trimmed = line.strip()
        if not trimmed or trimmed.startswith("#") or "=" not in trimmed:
            return
        key = trimmed.split("=", 1)[0].strip().lower()
        if key in _RA_SESSION_OWNED_KEYS:
            return
        if key in key_line:
            merged[key_line[key]] = trimmed
            return
        key_line[key] = len(merged)
        merged.append(trimmed)

    for cfg_path in _extract_appendconfig_paths(argv):
        try:
            for line in cfg_path.read_text(encoding="utf-8").splitlines():
                push_line(line)
        except OSError:
            unreadable.append(cfg_path)

    if isinstance(state, dict):
        from pkg.parity.parity_emulator_settings import _retroarch_settings, effective_values, is_managed

        if is_managed(state, "retroarch"):
            vals = effective_values(state, "retroarch", platform)
            for k, v in _retroarch_settings(vals, []).items():
                push_line(f'{k} = "{v}"')
    return merged, unreadable


def _write_ra_session_config(state_dir, *, auto_save: bool = True, auto_load: bool = False, base_lines=()):
    """Write the merged per-session RetroArch appendconfig inside ``state_dir``."""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    path = _safe_state_path(state_dir, state_dir / RA_CONFIG_NAME)
    if path is None:
        raise OSError("Refusing to write a resume config outside the state directory.")
    lines = [
        "# Auto-generated by OpenBox Quick Resume. Do not edit; rewritten per launch.",
        *[str(line) for line in base_lines],
        f'savestate_auto_save = "{"true" if auto_save else "false"}"',
        f'savestate_auto_load = "{"true" if auto_load else "false"}"',
        f'savestate_directory = "{state_dir}"',
        'savestate_thumbnail_enable = "true"',
        'sort_savestates_enable = "false"',
        'sort_savestates_by_content_enable = "false"',
        'state_slot = "0"',
        "",
    ]
    _atomic_write_state_text(path, "\n".join(lines))
    return path


def _set_single_appendconfig(argv: list[str], config_value: str) -> list[str]:
    updated: list[str] = []
    replaced = False
    idx = 0
    while idx < len(argv):
        arg = str(argv[idx])
        if arg == "--appendconfig" or arg.startswith("--appendconfig="):
            if not replaced:
                updated.extend(["--appendconfig", config_value])
                replaced = True
            idx += 2 if (arg == "--appendconfig" and idx + 1 < len(argv)) else 1
            continue
        updated.append(arg)
        idx += 1
    if replaced:
        return updated
    insert_at = len(updated) if (len(updated) < 2 or updated[-1].startswith("-")) else len(updated) - 1
    return updated[:insert_at] + ["--appendconfig", config_value] + updated[insert_at:]


def _render_state_args(game, raw_args, state_dir, *, state_path="", state_name="", state_config=""):
    return [
        apply_tokens(
            str(raw), game,
            path=str(game.get("path", "") or ""),
            state_path=str(state_path),
            state_dir=str(state_dir),
            state_config=str(state_config),
            state_name=str(state_name),
        )
        for raw in raw_args
    ]


def _needs_config(raw_args):
    return any("{state_config}" in str(raw) for raw in raw_args)


def _apply_rendered_state_args(base_argv, rendered, *, is_retroarch: bool, session_cfg: Path | None, unreadable_cfgs: list[Path]):
    if is_retroarch and session_cfg is not None:
        extra: list[str] = []
        idx = 0
        while idx < len(rendered):
            if rendered[idx] == "--appendconfig" or rendered[idx].startswith("--appendconfig="):
                idx += 2 if (rendered[idx] == "--appendconfig" and idx + 1 < len(rendered)) else 1
                continue
            extra.append(rendered[idx])
            idx += 1
        cfg_val = "|".join([*(str(p) for p in unreadable_cfgs), str(session_cfg)]) if unreadable_cfgs else str(session_cfg)
        return _set_single_appendconfig(list(base_argv), cfg_val) + extra
    return list(base_argv) + list(rendered)


def _remove_unreferenced_scratch(state_dir: Path, rel: str, active_file: str | None) -> None:
    norm = rel.replace("\\", "/")
    if (active_file and active_file.replace("\\", "/") == norm) or norm.startswith(("moments/", "generations/")):
        return
    target = _safe_state_file(state_dir, norm)
    if target is not None:
        target.unlink(missing_ok=True)


def _mame_machine_for(game: dict, meta_machine: str | None = None, target_rel: str | None = None) -> str:
    if meta_machine and _safe_single_component(meta_machine):
        return _safe_single_component(meta_machine)
    if target_rel and "/" in target_rel.replace("\\", "/"):
        first = target_rel.replace("\\", "/").split("/", 1)[0]
        if first not in {ARCHIVE_DIRNAME, MOMENTS_DIRNAME, GENERATIONS_DIRNAME} and _safe_single_component(first):
            return _safe_single_component(first)
    return _rom_stem_for(game)


def _snapshot_pre_launch(state_dir: Path, kind: str, globs: list[str], limits: CaptureLimits) -> list[dict]:
    try:
        cands = _scan_state_candidates(state_dir, kind, globs, limits)
    except _ScanBoundExceeded:
        return []
    out: list[dict] = []
    for path, rel_posix, _size, _mtime in cands:
        try:
            sha, size, mtime_ns = streaming_sha256_bounded(path, limits.max_state_bytes)
            out.append({"rel_path": rel_posix, "size": size, "mtime_ns": mtime_ns, "sha256": sha})
        except ValueError:
            continue
    return out


# ---------------------------------------------------------------------------
# Double validation (B4): shared eligibility + rolling state & Moment snapshot
# ---------------------------------------------------------------------------

def _require_resume_eligible(game: dict, adapter: dict, settings: dict) -> None:
    if not settings.get("quick_resume_enabled", True):
        raise ResumeError(400, "QUICK_RESUME_DISABLED", "disabled", "Quick Resume is disabled in Settings.")
    path_str = str(game.get("path") or "").strip()
    if game.get("shelf") or game.get("manual_entry") or not path_str or not Path(path_str).exists():
        raise ResumeError(400, "RESUME_PATH_MISSING", "missing-path", "The game file or drive is currently unavailable.")
    unsafe_msg = detect_unsafe_state_template(adapter)
    if unsafe_msg:
        raise ResumeError(400, "RESUME_UNSAFE_TEMPLATE", "unsafe-legacy-template", unsafe_msg)
    if adapter_state(adapter)["kind"] == "none":
        raise ResumeError(400, "RESUME_UNSUPPORTED", "unsupported-adapter", "This launch path cannot resume from a saved state.")
    if is_hardcore_restricted(game, adapter, settings):
        raise ResumeError(
            409,
            "RESUME_HARDCORE_RESTRICTED",
            "ra-hardcore-restricted",
            "Quick Resume is unavailable while RetroAchievements Hardcore mode is enabled.",
        )


def _normalized_rel(value) -> str:
    return str(value or "").strip().replace("\\", "/")


def _generation_meta(meta: dict, rel: str) -> dict | None:
    """Metadata entry describing ``rel``.

    Returns ``meta`` itself when ``rel`` is the current checkpoint, the matching
    ``generations`` entry when it is a retained older generation, and ``None``
    when the file is not described by this manifest (its hash is unknown).
    """
    if not isinstance(meta, dict):
        return None
    current = _normalized_rel(meta.get("file"))
    target = _normalized_rel(rel)
    if not target:
        return None
    if target == current:
        return meta
    for entry in meta.get("generations") or []:
        if not isinstance(entry, dict):
            continue
        if _normalized_rel(entry.get("file")) == target:
            return entry
    return None


def validate_resume_action(
    game: dict,
    adapter: dict,
    settings: dict | None,
    *,
    data_parent,
    relative_override: str = "",
    expected_capture_id: str = "",
    allow_stale: bool = False,
    limits: CaptureLimits = CaptureLimits(),
    which=None,
) -> dict:
    """Validate an explicit Resume request on disk (size, SHA-256, capture_id, slot, core, Hardcore)."""
    _require_resume_eligible(game, adapter, settings or {})
    sdir = state_dir_for(game, data_parent)
    meta_status, meta, detail = _load_meta_checked(sdir)
    if meta_status == "absent":
        raise FileNotFoundError("No captured state exists for this game.")
    if meta_status == "corrupt" or meta is None:
        raise ResumeError(409, "RESUME_STATE_CORRUPT", "corrupt-state", f"Stored Quick Resume metadata is corrupt: {detail}")

    game_id = str(game.get("game_id") or "").strip()
    meta_gid = str(meta.get("game_id") or "").strip()
    if meta_gid and game_id and meta_gid != game_id:
        raise ResumeError(409, "RESUME_STATE_CORRUPT", "game-id-mismatch", "The stored state metadata belongs to a different game.")

    current_cid = str(meta.get("capture_id") or "").strip()
    expected_cid = str(expected_capture_id or "").strip()
    if expected_cid and expected_cid != current_cid:
        raise ResumeError(
            409,
            "RESUME_CAPTURE_CHANGED",
            "capture-changed",
            f"The stored checkpoint changed before launch (expected {expected_cid}, current {current_cid or 'none'}).",
        )

    rel = (
        str(relative_override).strip()
        if isinstance(relative_override, str) and relative_override.strip() not in ("", "latest")
        else str(meta.get("file") or "").strip()
    )
    if not rel:
        raise ResumeError(409, "RESUME_STATE_CORRUPT", "corrupt-state", "Stored Quick Resume metadata has no file reference.")
    candidate = _safe_state_file(sdir, rel)
    if candidate is None:
        raise FileNotFoundError("The captured state file is missing.")

    try:
        actual_sha, actual_size, _ = streaming_sha256_bounded(candidate, limits.max_state_bytes)
    except ValueError as err:
        raise ResumeError(409, "RESUME_STATE_CORRUPT", "corrupt-state", f"The captured state file failed validation ({err}).") from err

    # The top-level size/sha256 describe `meta["file"]` only.  A caller asking
    # for an older generation (`ResumeRequest::File` / a stale file name) must
    # be checked against that generation's own hash, or every such request
    # failed with a bogus 409 RESUME_STATE_CORRUPT (PP-203).
    expected = _generation_meta(meta, rel)
    expected_size = (expected or {}).get("size")
    if isinstance(expected_size, int) and expected_size > 0 and actual_size != expected_size:
        raise ResumeError(409, "RESUME_STATE_CORRUPT", "corrupt-state", "The captured state file size no longer matches metadata.")
    expected_sha = str((expected or {}).get("sha256") or "").strip()
    if expected_sha and actual_sha.lower() != expected_sha.lower():
        raise ResumeError(409, "RESUME_STATE_CORRUPT", "corrupt-state", "The captured state file failed integrity verification (checksum mismatch).")

    slot_changed = _is_slot_changed(meta, game)
    stale = is_stale(meta, adapter, which=which) or slot_changed
    if stale and not allow_stale:
        msg = (
            "The stored state belongs to a different resume slot. Start clean, or switch back to that slot."
            if slot_changed
            else "The captured state was written by a different adapter, core, or emulator build."
        )
        raise ResumeError(409, "RESUME_STATE_STALE", "slot-changed" if slot_changed else "stale-state", msg)

    return {
        "state_dir": sdir,
        "relative_path": rel.replace("\\", "/"),
        "resolved_path": candidate,
        "capture_id": current_cid,
        "sha256": actual_sha,
        "size": actual_size,
        "meta": meta,
        "stale": stale,
        "slot_changed": slot_changed,
    }


def validate_moment_resume_target(
    game: dict,
    adapter: dict,
    settings: dict | None,
    resume_state: dict | None,
    *,
    data_parent,
    limits: CaptureLimits = CaptureLimits(),
    which=None,
) -> dict:
    """Validate an immutable Moment snapshot independently of rolling ``state.json``."""
    _require_resume_eligible(game, adapter, settings or {})
    if not isinstance(resume_state, dict) or resume_state.get("immutable") is not True:
        raise ResumeError(404, "MOMENT_RESUME_MISSING", "missing-moment-snapshot", "This moment has no immutable resume snapshot.")
    rel = str(resume_state.get("file") or "").strip().replace("\\", "/")
    if not rel.startswith("moments/"):
        raise ResumeError(400, "MOMENT_RESUME_INVALID", "invalid-moment-snapshot", "Moment resume reference is invalid.")
    if str(resume_state.get("adapter_id") or "") != str(adapter.get("adapter_id") or ""):
        raise ResumeError(409, "MOMENT_RESUME_STALE", "stale-moment", "The moment was captured by a different adapter.")
    if str(resume_state.get("emulator_version") or "") != emulator_fingerprint(adapter, which=which):
        raise ResumeError(409, "MOMENT_RESUME_STALE", "stale-moment", "The moment was captured by a different emulator build or core.")
    sdir = state_dir_for(game, data_parent)
    resolved = _safe_state_file(sdir, rel)
    if resolved is None:
        raise ResumeError(404, "MOMENT_RESUME_MISSING", "missing-moment-snapshot", "This moment's resume snapshot is missing.")
    try:
        actual_sha, actual_size, _ = streaming_sha256_bounded(resolved, limits.max_state_bytes)
    except ValueError as err:
        raise ResumeError(400, "MOMENT_RESUME_INVALID", "corrupt-moment-snapshot", f"Moment snapshot failed integrity check ({err}).") from err
    expected_size = resume_state.get("size")
    if isinstance(expected_size, int) and expected_size > 0 and actual_size != expected_size:
        raise ResumeError(400, "MOMENT_RESUME_INVALID", "corrupt-moment-snapshot", "Moment resume snapshot size failed its integrity check.")
    expected_sha = str(resume_state.get("sha256") or "").strip()
    if expected_sha and actual_sha.lower() != expected_sha.lower():
        raise ResumeError(400, "MOMENT_RESUME_INVALID", "corrupt-moment-snapshot", "Moment resume snapshot failed its integrity check.")
    return {
        "state_dir": sdir,
        "relative_path": rel,
        "resolved_path": resolved,
        "sha256": actual_sha,
        "size": actual_size,
        "machine": _safe_single_component(str(resume_state.get("machine") or "")),
    }


# ---------------------------------------------------------------------------
# Primary launch arming API (B1, B2, B4)
# ---------------------------------------------------------------------------

def _noop_arm(args: list[str], warnings: list[str] | None = None) -> dict:
    return {
        "args": args,
        "armed": None,
        "warnings": list(warnings or []),
        "resumed_from_state": False,
        "state_file": "",
        "capture_id": "",
    }


def arm_resume_launch(
    game,
    args,
    *,
    adapter=None,
    precedence="",
    profiles=None,
    settings=None,
    state_root=None,
    resume=False,
    data_parent,
    allow_stale=False,
    expected_capture_id="",
    launch_id="",
    which=None,
    config_paths=None,
    limits: CaptureLimits = CaptureLimits(),
) -> dict:
    """Arm capture (Clean Play) or explicit Resume from the resolved launch plan."""
    args = [str(part) for part in args]
    settings = settings or {}
    is_explicit = bool(resume)
    if not settings.get("quick_resume_enabled", True):
        if is_explicit:
            raise ResumeError(400, "QUICK_RESUME_DISABLED", "disabled", "Quick Resume is disabled in Settings.")
        return _noop_arm(args)

    try:
        raw_slot = validate_resume_slot(game.get("resume_slot"))
    except ValueError as error:
        raise ResumeError(400, "RESUME_SLOT_INVALID", "invalid-slot", str(error)) from error

    if adapter is None and not precedence:
        # Same precedence as `resume_status`; otherwise a platform override or
        # `launch_profile` is silently ignored here (PP-207).
        game, profiles = _effective_launch_inputs(game, profiles, settings)
        adapter, precedence = adapter_for_launch(game, profiles, which=which)
    state_cfg = adapter_state(adapter)
    if adapter is None or state_cfg["kind"] == "none":
        if is_explicit:
            reason = "custom-launch" if precedence in ("game_launch", "platform_profile") else "unsupported-adapter"
            raise ResumeError(400, "RESUME_UNSUPPORTED", reason, "No state-capable adapter is configured for this game.")
        return _noop_arm(args)

    unsafe_msg = detect_unsafe_state_template(adapter)
    if unsafe_msg:
        if is_explicit:
            raise ResumeError(400, "RESUME_UNSAFE_TEMPLATE", "unsafe-legacy-template", unsafe_msg)
        return _noop_arm(args, [unsafe_msg])

    if is_hardcore_restricted(game, adapter, settings):
        if is_explicit:
            raise ResumeError(
                409,
                "RESUME_HARDCORE_RESTRICTED",
                "ra-hardcore-restricted",
                "Quick Resume is unavailable while RetroAchievements Hardcore mode is enabled.",
            )
        return _noop_arm(args, ["Quick Resume capture is paused while RetroAchievements Hardcore mode is enabled."])

    sdir = state_dir_for(game, data_parent)
    existing_meta = load_meta(game, data_parent)
    previous_file = str(existing_meta.get("file") or "") if existing_meta else ""
    previous_cid = str(existing_meta.get("capture_id") or "") if existing_meta else ""
    ra_adapter = _is_retroarch_adapter(adapter)
    mame_adapter = _is_mame_adapter(adapter)
    platform = str(game.get("platform") or "")
    prefix = detect_adapter_prefix(adapter, which=which or shutil.which)
    effective_core = effective_core_for_adapter(adapter, prefix)
    rom_stem = _rom_stem_for(game)
    warnings: list[str] = []

    if not is_explicit:
        if not has_auto_capture(state_cfg):
            return _noop_arm(args)
        if ra_adapter:
            manual_slot = detect_retroarch_manual_slots(game, sdir, adapter, config_paths=config_paths, which=which)
            if manual_slot is not None:
                return _noop_arm(
                    args,
                    [f"Quick Resume automatic capture was left off because existing RetroArch manual save slots were found at {manual_slot}."],
                )

        expected_output_rel = ""
        if ra_adapter and rom_stem:
            expected_output_rel = f"{rom_stem}.state.auto"
            _remove_unreferenced_scratch(sdir, expected_output_rel, previous_file)
        elif mame_adapter:
            machine = _mame_machine_for(game)
            if machine:
                expected_output_rel = f"{machine}/auto.sta"
                _remove_unreferenced_scratch(sdir, expected_output_rel, previous_file)
                if _safe_state_file(sdir, expected_output_rel) is not None:
                    return _noop_arm(
                        args,
                        [
                            "Quick Resume capture was left off on Clean Play because an active MAME auto.sta is still present and -autosave would auto-load it."
                        ],
                    )

        needs_cfg = _needs_config(state_cfg["capture"])
        base_lines, unreadable_cfgs = (
            _collect_merged_ra_lines(args, state_root, platform) if (ra_adapter and needs_cfg) else ([], [])
        )
        session_cfg: Path | None = None
        if needs_cfg:
            try:
                session_cfg = _write_ra_session_config(sdir, auto_save=True, auto_load=False, base_lines=base_lines)
            except OSError as exc:
                LOGGER.warning("Could not arm resume-state capture for %s: %s", game.get("name", "game"), exc)
                return _noop_arm(args, [f"Could not arm resume-state capture: {exc}"])

        rendered = _render_state_args(
            game, state_cfg["capture"], sdir,
            state_name=raw_slot or CAPTURE_SLOT, state_config=str(session_cfg or ""),
        )
        final_args = _apply_rendered_state_args(
            args, rendered, is_retroarch=ra_adapter, session_cfg=session_cfg, unreadable_cfgs=unreadable_cfgs
        )
        armed = {
            "game_id": str(game.get("game_id") or ""),
            "launch_id": str(launch_id or ""),
            "adapter_id": str(adapter.get("adapter_id") or ""),
            "emulator_version": emulator_fingerprint(adapter, which=which),
            "effective_core": effective_core,
            "kind": state_cfg["kind"],
            "slot": raw_slot,
            "precedence": precedence,
            "state_dir": str(sdir),
            "expected_output_rel": expected_output_rel,
            "expected_globs": list(state_cfg["glob"]),
            "template": list(state_cfg["template"]),
            "capture": list(state_cfg["capture"]),
            "capture_armed": True,
            "is_explicit_resume": False,
            "resumed_file": "",
            "resumed_capture_id": "",
            "started_at_ns": time.time_ns(),
            "pre_launch_snapshot_taken": True,
            "pre_launch_files": _snapshot_pre_launch(sdir, state_cfg["kind"], state_cfg["glob"], limits),
            "staged_files": [],
            "previous_capture_id": previous_cid,
            "previous_file": previous_file,
            "rom_stem": rom_stem,
            "warnings": warnings,
        }
        _record_armed_launch(str(launch_id or ""), armed)
        return {"args": final_args, "armed": armed, "warnings": warnings, "resumed_from_state": False, "state_file": "", "capture_id": ""}

    # Explicit Resume (Moment dict, independent moments/... path, or rolling checkpoint).
    if isinstance(resume, dict):
        validated = validate_moment_resume_target(
            game, adapter, settings, resume, data_parent=data_parent, limits=limits, which=which
        )
        rel, target, resumed_cid, meta_machine = validated["relative_path"], validated["resolved_path"], "", validated["machine"]
    elif isinstance(resume, str) and resume.replace("\\", "/").startswith("moments/"):
        rel = resume.replace("\\", "/")
        target = _safe_state_file(sdir, rel)
        if target is None:
            raise FileNotFoundError("The requested Moment state file is missing.")
        streaming_sha256_bounded(target, limits.max_state_bytes)
        resumed_cid, meta_machine = "", ""
    else:
        validated = validate_resume_action(
            game, adapter, settings,
            data_parent=data_parent,
            relative_override=resume if isinstance(resume, str) else "",
            expected_capture_id=expected_capture_id,
            allow_stale=allow_stale,
            limits=limits,
            which=which,
        )
        rel, target, resumed_cid = validated["relative_path"], validated["resolved_path"], validated["capture_id"]
        meta_machine = str(validated["meta"].get("machine") or "")

    state_name = raw_slot or RESUME_SLOT
    staged_files: list[str] = []
    expected_output_rel = ""
    capture_rearm = has_auto_capture(state_cfg)

    if ra_adapter:
        auto_rel = f"{rom_stem}.state.auto"
        auto_dest = _safe_state_path(sdir, sdir / auto_rel)
        if auto_dest is None:
            raise ResumeError(400, "RESUME_STATE_INVALID", "invalid-state-path", "Invalid RetroArch staging path.")
        if auto_dest.resolve(strict=False) != target.resolve(strict=False):
            _atomic_copy_state_file(target, auto_dest, limits.max_state_bytes)
        staged_files.append(auto_rel)
        expected_output_rel = auto_rel
        manual_slot = detect_retroarch_manual_slots(game, sdir, adapter, config_paths=config_paths, which=which)
        if manual_slot is not None:
            capture_rearm = False
            warnings.append(f"Auto-save on exit left off because manual slots exist at {manual_slot}.")
    elif mame_adapter:
        machine = _mame_machine_for(game, meta_machine, rel)
        stage_rel = f"{machine}/{state_name}.sta"
        stage_dest = _safe_state_path(sdir, sdir / stage_rel)
        if stage_dest is None:
            raise ResumeError(400, "RESUME_STATE_INVALID", "invalid-state-path", "Invalid MAME staging path.")
        if stage_dest.resolve(strict=False) != target.resolve(strict=False):
            _atomic_copy_state_file(target, stage_dest, limits.max_state_bytes)
        staged_files.append(stage_rel)
        expected_output_rel = f"{machine}/auto.sta"
        _remove_unreferenced_scratch(sdir, expected_output_rel, previous_file)

    needs_cfg = _needs_config(state_cfg["template"])
    base_lines, unreadable_cfgs = (
        _collect_merged_ra_lines(args, state_root, platform) if (ra_adapter and needs_cfg) else ([], [])
    )
    session_cfg = (
        _write_ra_session_config(sdir, auto_save=capture_rearm, auto_load=True, base_lines=base_lines)
        if needs_cfg
        else None
    )
    rendered = _render_state_args(
        game, state_cfg["template"], sdir,
        state_path=str(target), state_name=state_name, state_config=str(session_cfg or ""),
    )
    final_args = _apply_rendered_state_args(
        args, rendered, is_retroarch=ra_adapter, session_cfg=session_cfg, unreadable_cfgs=unreadable_cfgs
    )
    armed = {
        "game_id": str(game.get("game_id") or ""),
        "launch_id": str(launch_id or ""),
        "adapter_id": str(adapter.get("adapter_id") or ""),
        "emulator_version": emulator_fingerprint(adapter, which=which),
        "effective_core": effective_core,
        "kind": state_cfg["kind"],
        "slot": raw_slot,
        "precedence": precedence,
        "state_dir": str(sdir),
        "expected_output_rel": expected_output_rel,
        "expected_globs": list(state_cfg["glob"]),
        "template": list(state_cfg["template"]),
        "capture": list(state_cfg["capture"]),
        "capture_armed": capture_rearm,
        "is_explicit_resume": True,
        "resumed_file": rel,
        "resumed_capture_id": resumed_cid,
        "started_at_ns": time.time_ns(),
        "pre_launch_snapshot_taken": True,
        "pre_launch_files": _snapshot_pre_launch(sdir, state_cfg["kind"], state_cfg["glob"], limits),
        "staged_files": staged_files,
        "previous_capture_id": previous_cid,
        "previous_file": previous_file,
        "rom_stem": rom_stem,
        "warnings": warnings,
    }
    _record_armed_launch(str(launch_id or ""), armed)
    return {
        "args": final_args,
        "armed": armed,
        "warnings": warnings,
        "resumed_from_state": True,
        "state_file": rel,
        "capture_id": resumed_cid,
    }


def inject_resume_args(
    game,
    args,
    *,
    profiles=None,
    settings=None,
    resume=False,
    data_parent,
    allow_stale=False,
    expected_capture_id="",
    launch_id="",
    resolved_adapter=None,
    resolved_precedence="",
    state_root=None,
    which=None,
    config_paths=None,
):
    """Append capture args on clean starts or state args on explicit resume."""
    return arm_resume_launch(
        game, args,
        adapter=resolved_adapter, precedence=resolved_precedence,
        profiles=profiles, settings=settings, state_root=state_root,
        resume=resume, data_parent=data_parent, allow_stale=allow_stale,
        expected_capture_id=expected_capture_id, launch_id=launch_id,
        which=which, config_paths=config_paths,
    )["args"]


# ---------------------------------------------------------------------------
# Post-session generation-first capture & retention (B2.2, B3)
# ---------------------------------------------------------------------------

def _state_suffix(picked: Path) -> str:
    name = picked.name
    for compound in _STATE_SUFFIXES:
        if name.endswith(compound):
            return ".state" if compound == ".state.auto" else compound
    return picked.suffix or ".state"


_THUMBNAIL_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif"})


def _state_stem(name: str) -> str:
    """`Super.Mario.World.state.auto` -> `Super.Mario.World`.

    Only the known capture suffixes are stripped. Trimming the last dotted
    segment instead turned `Super.Mario.World.state.auto` into `Super.Mario`,
    so the screenshot the emulator wrote was never found (PP-267).
    """
    for suffix in (".state.auto", ".state"):
        if name.casefold().endswith(suffix):
            return name[: -len(suffix)]
    return Path(name).stem


def _thumbnail_candidate_names(picked: Path) -> list[str]:
    """State-relative PNG names a capture may have left, most specific first.

    RetroArch writes `<rom>.state.auto.png` / `<rom>.png` in the state root;
    MAME writes the thumbnail beside its per-machine `auto.sta`
    (`pacman/auto.sta.png`), so the capture's own subdirectory is searched too
    (PP-267).
    """
    stem = _state_stem(picked.name)
    names = [f"{picked.name}.png"]
    if stem and stem != picked.name:
        names.append(f"{stem}.png")
    parent = picked.parent.name
    if parent:
        names.append(f"{parent}/{picked.name}.png")
        if stem and stem != picked.name:
            names.append(f"{parent}/{stem}.png")
    return list(dict.fromkeys(names))


def _approved_thumbnail_source(media, data_parent) -> Path | None:
    """An image path the library may copy into a resume thumbnail.

    The fallback used to read *any* absolute path a game record carried, so an
    imported library JSON could point `cover` at `/etc/hosts` and have it copied
    into the resume state directory. Only a regular image file inside the
    library's data tree (or an approved media root) qualifies (PP-267).
    """
    raw = str(media or "").strip()
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = Path(data_parent) / candidate
    if candidate.suffix.casefold() not in _THUMBNAIL_SUFFIXES:
        return None
    if _is_symlink_or_reparse(candidate):
        return None
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not resolved.is_file():
        return None
    try:
        from pkg.state.media_probe import approved_media_path

        approved_media_path(str(resolved), must_exist=True)
        return resolved
    except Exception:  # noqa: BLE001 - fall through to the library-root check
        pass
    for root in (Path(data_parent), Path(data_parent) / "media"):
        try:
            root = root.resolve(strict=False)
        except (OSError, RuntimeError):
            continue
        if resolved != root and root in resolved.parents:
            return resolved
    return None


def _select_thumbnail(state_dir: Path, game: dict, data_parent, picked: Path) -> str:
    for cand_name in _thumbnail_candidate_names(picked):
        found = _safe_state_file(state_dir, cand_name)
        if found is not None:
            return cand_name
    for key in ("screenshot", "cover", "background", "thumbnail"):
        source = _approved_thumbnail_source(game.get(key), data_parent)
        if source is None:
            continue
        ext = source.suffix if (source.suffix and source.suffix[1:].isalnum()) else ".png"
        target = _safe_state_path(state_dir, state_dir / f"thumb{ext}")
        if target is not None:
            try:
                _atomic_copy_state_file(source, target, 32 * 1024 * 1024)
                return target.name
            except (OSError, ValueError):
                return ""
    return ""


def _uses_in_place_slot_storage(armed: dict) -> bool:
    if armed.get("kind") == "retroarch":
        return False
    tpl = " ".join(armed.get("template") or [])
    return "{state_path}" not in tpl and "{state_name}" not in tpl


def _enforce_generation_retention(state_dir: Path, retained_files: set[str], retention: int) -> None:
    gen_dir = state_dir / GENERATIONS_DIRNAME
    if not _is_symlink_or_reparse(gen_dir) and gen_dir.is_dir():
        for path in gen_dir.iterdir():
            if not _is_symlink_or_reparse(path) and path.is_file() and f"{GENERATIONS_DIRNAME}/{path.name}" not in retained_files:
                path.unlink(missing_ok=True)
    archive = _safe_state_path(state_dir, state_dir / ARCHIVE_DIRNAME)
    if archive is not None and archive.is_dir():
        files = sorted(
            (p for p in archive.iterdir() if _safe_state_path(state_dir, p) is not None and p.is_file()),
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        )
        for stale_path in files[max(0, retention - 1):]:
            stale_path.unlink(missing_ok=True)


def collect_resume_capture(
    armed: dict,
    settings: dict | None,
    game: dict,
    *,
    data_parent,
    session_confirmed: bool = True,
    limits: CaptureLimits = CaptureLimits(),
) -> dict:
    """Adopt a fresh, complete, bounded state file using generation-first atomic promotion."""
    def skip(reason: str) -> dict:
        return {"captured": False, "reason": reason, "meta": None, "preserved_previous": True}

    if not session_confirmed:
        return skip("unconfirmed-session")
    settings = settings or {}
    if not settings.get("quick_resume_enabled", True):
        return skip("disabled")
    if not armed.get("capture_armed") or armed.get("kind") == "none" or not armed.get("capture"):
        return skip("capture-unsupported")

    sdir = Path(armed["state_dir"])
    if sdir.resolve(strict=False) != state_dir_for(game, data_parent).resolve(strict=False):
        return skip("state-dir-mismatch")
    if _is_symlink_or_reparse(sdir):
        return skip("symlink-escape")

    try:
        scanned = _scan_state_candidates(sdir, str(armed["kind"]), list(armed.get("expected_globs") or []), limits)
    except _ScanBoundExceeded as exc:
        return skip(exc.reason)
    if not scanned:
        return skip("no-new-state")

    pre_map = {item["rel_path"]: item for item in (armed.get("pre_launch_files") or [])}
    staged_set = set(armed.get("staged_files") or [])
    meta_status, existing_meta, _ = _load_meta_checked(sdir)
    existing_meta = existing_meta if meta_status == "valid" else None
    existing_file_rel = str(existing_meta.get("file") or "") if existing_meta else ""
    existing_sha = str(existing_meta.get("sha256") or "") if existing_meta else ""
    started_at_ns = int(armed.get("started_at_ns") or 0)
    expected_out = str(armed.get("expected_output_rel") or "")

    fresh_list: list[dict] = []
    saw_oversize = False

    for path, rel_posix, size, _mtime in scanned:
        if size == 0:
            continue
        if size > limits.max_state_bytes:
            saw_oversize = True
            continue
        try:
            sha256, actual_size, mtime_ns = streaming_sha256_bounded(path, limits.max_state_bytes)
        except ValueError as err:
            if str(err) == "size-limit-exceeded":
                saw_oversize = True
            continue

        pre = pre_map.get(rel_posix)
        if pre is not None:
            content_changed = pre["sha256"] != sha256 or pre["size"] != actual_size
            time_advanced = mtime_ns > pre["mtime_ns"]
            if (not content_changed and not time_advanced) or (rel_posix in staged_set and not content_changed and rel_posix != expected_out):
                continue
        elif not armed.get("pre_launch_snapshot_taken") and started_at_ns > 0:
            same_as_committed = bool(existing_file_rel) and rel_posix == existing_file_rel and existing_sha.lower() == sha256.lower()
            if same_as_committed or mtime_ns <= started_at_ns:
                continue

        fresh_list.append({
            "path": path,
            "rel_posix": rel_posix,
            "sha256": sha256,
            "size": actual_size,
            "mtime_ns": mtime_ns,
            "matches_expected": bool(expected_out and rel_posix == expected_out),
        })

    if not fresh_list:
        return skip("size-limit-exceeded" if saw_oversize else "no-new-state")

    expected_matches = [item for item in fresh_list if item["matches_expected"]]
    if expected_matches:
        picked = expected_matches[0]
    else:
        fresh_list.sort(key=lambda item: item["mtime_ns"], reverse=True)
        if len(fresh_list) > 1 and fresh_list[0]["mtime_ns"] == fresh_list[1]["mtime_ns"] and fresh_list[0]["sha256"] != fresh_list[1]["sha256"]:
            return skip("ambiguous-state")
        picked = fresh_list[0]

    capture_id = f"capture-{secrets.token_hex(12)}"
    in_place = _uses_in_place_slot_storage(armed)

    if in_place:
        committed_rel, committed_abs, committed_sha, committed_size = picked["rel_posix"], picked["path"], picked["sha256"], picked["size"]
    else:
        gen_rel = f"{GENERATIONS_DIRNAME}/{capture_id}{_state_suffix(picked['path'])}"
        gen_dest = _safe_state_path(sdir, sdir / gen_rel)
        if gen_dest is None:
            return skip("symlink-escape")
        try:
            committed_sha, committed_size, _ = _atomic_copy_state_file(picked["path"], gen_dest, limits.max_state_bytes)
        except (OSError, ValueError):
            return skip("io-error")
        committed_rel, committed_abs = gen_rel, gen_dest

    try:
        retention = max(1, min(ARCHIVE_LIMIT, int(settings.get("state_retention", 1) or 1)))
    except (TypeError, ValueError):
        retention = 1

    # Explicit UTC: a naive local stamp was re-read as local time by JavaScript
    # (`Date.parse("YYYY-MM-DDTHH:MM:SS")` is local), shifting shelf dates and
    # the "bookmark is older" comparison by the whole UTC offset (PP-204).
    captured_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    generations = [{
        "capture_id": capture_id,
        "file": committed_rel,
        "sha256": committed_sha,
        "size": committed_size,
        "captured_at": captured_at,
        "launch_id": str(armed.get("launch_id") or ""),
    }]
    retained_files = {committed_rel}
    if existing_meta:
        prev_entries = existing_meta.get("generations")
        if not isinstance(prev_entries, list) and existing_meta.get("file"):
            prev_entries = [{
                "capture_id": str(existing_meta.get("capture_id") or ""),
                "file": str(existing_meta["file"]),
                "sha256": str(existing_meta.get("sha256") or ""),
                "size": int(existing_meta.get("size") or 0),
                "captured_at": str(existing_meta.get("captured_at") or ""),
                "launch_id": str(existing_meta.get("launch_id") or ""),
            }]
        for entry in prev_entries or []:
            if len(generations) >= retention:
                break
            if isinstance(entry, dict) and entry.get("file") and entry["file"] not in retained_files:
                retained_files.add(str(entry["file"]))
                generations.append(entry)

    machine = _safe_single_component(picked["rel_posix"].split("/", 1)[0]) if "/" in picked["rel_posix"] else ""
    meta = {
        "schema_version": 2,
        "game_id": str(armed.get("game_id") or ""),
        "adapter_id": str(armed.get("adapter_id") or ""),
        "emulator_version": str(armed.get("emulator_version") or ""),
        "effective_core": str(armed.get("effective_core") or ""),
        "kind": str(armed.get("kind") or ""),
        "slot": str(armed.get("slot") or ""),
        "capture_id": capture_id,
        "file": committed_rel,
        "sha256": committed_sha,
        "size": committed_size,
        "captured_at": captured_at,
        "thumbnail": _select_thumbnail(sdir, game, data_parent, picked["path"]),
        "launch_id": str(armed.get("launch_id") or ""),
        "generations": generations,
    }
    if machine:
        meta["machine"] = machine

    meta_path = _safe_state_path(sdir, sdir / STATE_META)
    if meta_path is None:
        if not in_place:
            committed_abs.unlink(missing_ok=True)
        return skip("symlink-escape")

    try:
        _atomic_write_state_text(meta_path, json.dumps(meta, indent=2))
    except OSError:
        if not in_place:
            committed_abs.unlink(missing_ok=True)
        return skip("commit-failed")

    if not in_place:
        _remove_unreferenced_scratch(sdir, picked["rel_posix"], committed_rel)
        for staged in armed.get("staged_files") or []:
            _remove_unreferenced_scratch(sdir, staged, committed_rel)
    _enforce_generation_retention(sdir, retained_files, retention)
    return {"captured": True, "reason": "ok", "meta": meta, "preserved_previous": False}


def cleanup_aborted_staging(launch_id):
    """Drop an armed launch and its staged scratch files after a failed start.

    Mirrors Rust ``cleanup_aborted_staging``: a launch that never reached the
    emulator must not leave ``<rom>.state.auto``/``<machine>/auto.sta`` behind,
    and must not keep an armed entry that a later session could consume.
    """
    armed = pop_armed_launch(str(launch_id or ""))
    if not armed:
        return
    state_dir = Path(str(armed.get("state_dir") or ""))
    if not state_dir:
        return
    previous = str(armed.get("previous_file") or "") or None
    for staged in armed.get("staged_files") or []:
        _remove_unreferenced_scratch(state_dir, str(staged), previous)


def collect_resume_state(
    game,
    settings=None,
    *,
    profiles=None,
    data_parent,
    launch_id="",
    started_at=None,
    which=None,
    limits: CaptureLimits = CaptureLimits(),
    session_confirmed: bool = True,
):
    """Adopt the newest state file after a session ends; returns meta dict or None."""
    settings = settings or {}
    if not settings.get("quick_resume_enabled", True):
        return None
    armed = pop_armed_launch(str(launch_id or ""))
    if armed is not None:
        return collect_resume_capture(
            armed,
            settings,
            game,
            data_parent=data_parent,
            session_confirmed=bool(session_confirmed),
            limits=limits,
        )["meta"]

    # Match `resume_status`/`launch.py`: the fallback path (server restart plus
    # `reattach_session`) must resolve the same adapter the launch used, or it
    # records a fingerprint that immediately marks the new state stale (PP-207).
    game, profiles = _effective_launch_inputs(game, profiles, settings)
    adapter, precedence = adapter_for_launch(game, profiles, which=which)
    if adapter is None or detect_unsafe_state_template(adapter) is not None or is_hardcore_restricted(game, adapter, settings):
        return None
    state = adapter_state(adapter)
    if not has_auto_capture(state):
        return None
    sdir = state_dir_for(game, data_parent)
    prefix = detect_adapter_prefix(adapter, which=which or shutil.which)
    started_ns = 0
    if started_at is not None:
        ts = started_at.timestamp() if hasattr(started_at, "timestamp") else float(started_at)
        started_ns = int(max(0.0, ts) * 1e9)
    rom_stem = _rom_stem_for(game)
    expected_out = f"{rom_stem}.state.auto" if (_is_retroarch_adapter(adapter) and rom_stem) else (
        f"{_mame_machine_for(game)}/auto.sta" if (_is_mame_adapter(adapter) and _mame_machine_for(game)) else ""
    )

    fallback_armed = {
        "game_id": str(game.get("game_id") or ""),
        "launch_id": str(launch_id or ""),
        "adapter_id": str(adapter.get("adapter_id") or ""),
        "emulator_version": emulator_fingerprint(adapter, which=which),
        "effective_core": effective_core_for_adapter(adapter, prefix),
        "kind": state["kind"],
        "slot": _stored_slot(game),
        "precedence": precedence,
        "state_dir": str(sdir),
        "expected_output_rel": expected_out,
        "expected_globs": list(state["glob"]),
        "template": list(state["template"]),
        "capture": list(state["capture"]),
        "capture_armed": True,
        "is_explicit_resume": False,
        "started_at_ns": started_ns,
        "pre_launch_snapshot_taken": False,
        "pre_launch_files": [],
        "staged_files": [],
        "rom_stem": rom_stem,
    }
    return collect_resume_capture(fallback_armed, settings, game, data_parent=data_parent, session_confirmed=bool(session_confirmed), limits=limits)["meta"]


# ---------------------------------------------------------------------------
# Status & Discard (B2, B4)
# ---------------------------------------------------------------------------

def _effective_launch_inputs(game, profiles, settings):
    """Apply ``emulator_platform_settings`` and ``launch_profile`` matching ``launch.py``."""
    eff_game = dict(game or {})
    eff_profiles = dict(profiles or {})
    platform = str(eff_game.get("platform") or "")
    platform_settings = (settings or {}).get("emulator_platform_settings")
    if isinstance(platform_settings, dict):
        override = platform_settings.get(platform)
        if isinstance(override, dict):
            if override.get("adapter_id") and not (eff_game.get("emulator_adapter_id") or eff_game.get("emulator_id")):
                eff_game["emulator_adapter_id"] = override["adapter_id"]
            if override.get("retroarch_core") and not eff_game.get("retroarch_core"):
                eff_game["retroarch_core"] = override["retroarch_core"]
    selected_profile = str(eff_game.get("launch_profile") or "").strip()
    if selected_profile and selected_profile in eff_profiles:
        eff_profiles = {platform: eff_profiles[selected_profile]}
    return eff_game, eff_profiles


def resume_status(
    game,
    settings=None,
    *,
    profiles=None,
    data_parent,
    which=None,
    config_paths=None,
    limits: CaptureLimits = CaptureLimits(),
):
    """Snapshot of resume capability and validated stored state for one game."""
    settings = settings or {}
    game, profiles = _effective_launch_inputs(game, profiles, settings)
    adapter, precedence = adapter_for_launch(game, profiles, which=which)
    state = adapter_state(adapter)
    prefix = detect_adapter_prefix(adapter, which=which or shutil.which) if adapter else []
    effective_core = effective_core_for_adapter(adapter, prefix) if adapter else ""
    unsafe_msg = detect_unsafe_state_template(adapter)
    hardcore = is_hardcore_restricted(game, adapter, settings)

    status = {
        "game_id": str(game.get("game_id") or ""),
        "enabled": bool(settings.get("quick_resume_enabled", True)),
        "capable": False,
        "kind": state["kind"],
        "capture": False,
        "adapter_id": str(adapter.get("adapter_id") or "") if adapter else "",
        "effective_core": effective_core,
        "precedence": precedence,
        "available": False,
        "stale": False,
        "adapter_changed": False,
        "slot_changed": False,
        "corrupt": False,
        "hardcore_restricted": hardcore,
        "unsafe_template": unsafe_msg is not None,
        "manual_slots_detected": False,
        "state": None,
        "reason": "ok",
        "reason_detail": "",
        "capture_blocked_reason": "",
    }
    path = str(game.get("path") or "").strip()
    if game.get("shelf") or game.get("manual_entry") or not path or not Path(path).exists():
        status["reason"] = "missing-path"
        status["reason_detail"] = "The game file or drive is currently unavailable."
        return status
    if adapter is None or state["kind"] == "none":
        status["reason"] = "custom-launch" if (adapter is None and precedence in ("game_launch", "platform_profile")) else "unsupported-adapter"
        return status
    if unsafe_msg:
        status["reason"] = "unsafe-legacy-template"
        status["reason_detail"] = status["capture_blocked_reason"] = unsafe_msg
        return status

    sdir = state_dir_for(game, data_parent)
    manual_slot = detect_retroarch_manual_slots(game, sdir, adapter, config_paths=config_paths, which=which)
    manual_detected = manual_slot is not None
    status["manual_slots_detected"] = manual_detected
    status["capture"] = has_auto_capture(state) and not hardcore and not manual_detected
    if manual_detected:
        status["capture_blocked_reason"] = (
            f"Existing RetroArch manual save slots were detected at {manual_slot}; "
            "automatic capture is disabled to avoid hiding them."
        )
    if hardcore:
        status["capable"] = True
        status["reason"] = "ra-hardcore-restricted"
        status["reason_detail"] = "Quick Resume is unavailable while RetroAchievements Hardcore mode is enabled."
        status["capture_blocked_reason"] = "RetroAchievements Hardcore mode disables save-state capture and loading."
        return status

    status["capable"] = True
    meta_status, meta, detail = _load_meta_checked(sdir)
    if meta_status == "absent":
        if manual_detected:
            status["reason"] = "manual-slots-isolated"
            status["reason_detail"] = status["capture_blocked_reason"]
        return status
    if meta_status == "corrupt" or meta is None:
        status["corrupt"] = True
        status["reason"] = "corrupt-state"
        status["reason_detail"] = detail
        return status

    game_id, meta_gid = str(game.get("game_id") or "").strip(), str(meta.get("game_id") or "").strip()
    if meta_gid and game_id and meta_gid != game_id:
        status["corrupt"] = True
        status["reason"] = "game-id-mismatch"
        status["reason_detail"] = "Stored state metadata belongs to a different game."
        return status

    file_rel = str(meta.get("file") or "")
    target = _safe_state_file(sdir, file_rel)
    if target is None:
        return status
    try:
        actual_sha, actual_size, _ = streaming_sha256_bounded(target, limits.max_state_bytes)
    except ValueError:
        status["corrupt"] = True
        status["reason"] = "corrupt-state"
        status["reason_detail"] = "Stored state file is empty, oversized, or unreadable."
        return status
    expected_size = meta.get("size")
    expected_sha = str(meta.get("sha256") or "").strip()
    if (isinstance(expected_size, int) and expected_size > 0 and actual_size != expected_size) or (
        expected_sha and actual_sha.lower() != expected_sha.lower()
    ):
        status["corrupt"] = True
        status["reason"] = "corrupt-state"
        status["reason_detail"] = "Stored state file failed integrity verification."
        return status

    slot_changed = _is_slot_changed(meta, game)
    stale = is_stale(meta, adapter, which=which) or slot_changed
    status["available"] = True
    status["adapter_changed"] = str(meta.get("adapter_id") or "") != str(adapter.get("adapter_id") or "")
    status["slot_changed"] = slot_changed
    status["stale"] = stale
    if slot_changed:
        status["reason"] = "slot-changed"
        status["reason_detail"] = "Game resume slot changed since this state was captured."
    elif stale:
        status["reason"] = "stale-state"
        status["reason_detail"] = "Stored state was captured by a different adapter, core, or emulator build."
    status["state"] = {
        "file": file_rel,
        "capture_id": str(meta.get("capture_id") or ""),
        "captured_at": str(meta.get("captured_at") or ""),
        "emulator_version": str(meta.get("emulator_version") or ""),
        "adapter_id": str(meta.get("adapter_id") or ""),
        "effective_core": str(meta.get("effective_core") or ""),
        "slot": str(meta.get("slot") or ""),
        "sha256": str(meta.get("sha256") or actual_sha),
        "thumbnail": str(meta.get("thumbnail") or ""),
        "size": actual_size,
        "launch_id": str(meta.get("launch_id") or ""),
    }
    return status


def discard_resume_state(game, data_parent):
    """Delete stored rolling state + generations + meta; never touches ``moments/``."""
    sdir = state_dir_for(game, data_parent)
    removed = False
    meta = load_meta(game, data_parent)
    if meta:
        rels = [str(meta.get("file") or "")] + [
            str(g["file"]) for g in (meta.get("generations") or []) if isinstance(g, dict) and g.get("file")
        ]
        for rel in rels:
            if rel and not rel.replace("\\", "/").startswith("moments/"):
                candidate = _safe_state_file(sdir, rel)
                if candidate is not None:
                    candidate.unlink(missing_ok=True)
                    removed = True
    meta_path = sdir / STATE_META
    if not _is_symlink_or_reparse(meta_path) and meta_path.is_file():
        meta_path.unlink(missing_ok=True)
        removed = True
    # A corrupt/truncated state.json leaves `load_meta()` empty, so the loop
    # above knows nothing about the captured files: sweep the generation
    # directory itself instead of orphaning up to 256 MiB per capture. `moments/`
    # is never touched (PP-266).
    gen_dir = sdir / GENERATIONS_DIRNAME
    if not _is_symlink_or_reparse(gen_dir) and gen_dir.is_dir():
        for path in gen_dir.iterdir():
            if _is_symlink_or_reparse(path) or not path.is_file():
                continue
            if _safe_state_path(sdir, path) is None:
                continue
            path.unlink(missing_ok=True)
            removed = True
    return removed
