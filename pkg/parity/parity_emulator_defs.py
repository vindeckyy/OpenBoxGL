"""YAML emulator registry, launch resolution, and ROM scan helpers."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
import threading
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from pkg.parity.launch_tokens import apply_tokens, build_launch_args, path_parent  # noqa: E402
from pkg.platform_compat import (  # noqa: E402
    IS_LINUX,
    IS_MACOS,
    IS_WINDOWS,
    flatpak_app_installed,
    join_command,
    libretro_core_filename,
    libretro_system_core_dir,
    resolve_native_executable,
)

try:
    import yaml
except ImportError:
    yaml = None

# Parse failures from either yaml backend must behave like a missing file:
# the bundled definition is the always-valid fallback.
_YAML_ERRORS = (yaml.YAMLError,) if yaml is not None else ()

SCHEMA_VERSION = 2
_REGISTRY_CACHE: dict | None = None
# Guards the load-and-publish in _registry() and the clear-and-refresh in
# _reset_registry_cache(). An RLock because the refresh re-enters _registry()
# through every snapshot builder.
_REGISTRY_LOCK = threading.RLock()

#: ``flatpak info`` probes are memoized for this long; see ``_flatpak_installed``.
FLATPAK_PROBE_TTL_SECONDS = 30.0
_FLATPAK_PROBE_CACHE: dict[tuple[str, str], tuple[float, bool]] = {}
_FLATPAK_PROBE_LOCK = threading.Lock()


def _repo_root() -> Path:
    candidate = Path(__file__).resolve().parent
    if (candidate / "emulator_defs").is_dir():
        return candidate
    for parent in candidate.parents:
        if (parent / "emulator_defs").is_dir():
            return parent
    return candidate


ROOT = _repo_root()
DEFS_DIR = ROOT / "emulator_defs"


def _strip_yaml_comment(line):
    """Drop an unquoted ``#`` comment from one line, keeping quoted ``#`` literal."""
    out = []
    quote = None
    escaped = False
    for char in line:
        if quote is not None:
            out.append(char)
            if quote == '"' and not escaped and char == "\\":
                escaped = True
                continue
            if not escaped and char == quote:
                quote = None
            escaped = False
        elif char in "\"'":
            quote = char
            escaped = False
            out.append(char)
        elif char == "#":
            break
        else:
            out.append(char)
    return "".join(out)


def _unquote_yaml(raw):
    """Strip YAML quoting from a scalar, honouring ``\\"``/``\\n``/``\\t`` escapes.

    An escape a strict loader would reject (``\\c`` in a Windows path, say) keeps
    its backslash, exactly like the Rust parser, so the fallback stays tolerant of
    the spelling PyYAML refuses.
    """
    trimmed = str(raw).strip()
    if len(trimmed) >= 2 and trimmed[0] == '"' and trimmed[-1] == '"':
        inner = trimmed[1:-1]
        out = []
        index = 0
        while index < len(inner):
            char = inner[index]
            if char == "\\" and index + 1 < len(inner):
                escape = inner[index + 1]
                out.append({'\"': '"', "\\": "\\", "n": "\n", "t": "\t"}.get(escape, "\\" + escape))
                index += 2
                continue
            out.append(char)
            index += 1
        return "".join(out)
    if len(trimmed) >= 2 and trimmed[0] == "'" and trimmed[-1] == "'":
        return trimmed[1:-1].replace("''", "'")
    return trimmed


def _split_unquoted_once(text, delimiter):
    """Split on the first *delimiter* outside quotes, or return ``None``."""
    quote = None
    escaped = False
    for index, char in enumerate(text):
        if quote is not None:
            if quote == '"' and not escaped and char == "\\":
                escaped = True
                continue
            if not escaped and char == quote:
                quote = None
            escaped = False
        elif char in "\"'":
            quote = char
            escaped = False
        elif char == delimiter:
            # A Windows drive prefix (`C:\` or `C:/`) is part of the key, never
            # a YAML mapping separator.
            if (
                delimiter == ":"
                and index == 1
                and text[0].isascii()
                and text[0].isalpha()
                and text[2:3] in ("\\", "/")
            ):
                continue
            return text[:index], text[index + 1:]
    return None


def _split_unquoted_commas(inner):
    """Split an inline collection's body on commas outside quotes."""
    parts = []
    current = []
    quote = None
    escaped = False
    for char in inner:
        if quote is not None:
            current.append(char)
            if quote == '"' and not escaped and char == "\\":
                escaped = True
                continue
            if not escaped and char == quote:
                quote = None
            escaped = False
        elif char in "\"'":
            quote = char
            escaped = False
            current.append(char)
        elif char == ",":
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


def _parse_inline_list(raw):
    """``[a, b]`` -> ``["a", "b"]``; ``None`` when *raw* is not a flow sequence."""
    trimmed = str(raw).strip()
    if not (trimmed.startswith("[") and trimmed.endswith("]")):
        return None
    inner = trimmed[1:-1].strip()
    if not inner:
        return []
    items = []
    for part in _split_unquoted_commas(inner):
        item = _unquote_yaml(part)
        if item:
            items.append(item)
    return items


def _parse_inline_map(raw):
    """``{a: b}`` -> ``{"a": "b"}``; ``None`` when *raw* is not a flow mapping."""
    trimmed = str(raw).strip()
    if not (trimmed.startswith("{") and trimmed.endswith("}")):
        return None
    inner = trimmed[1:-1].strip()
    out = {}
    if not inner:
        return out
    for part in _split_unquoted_commas(inner):
        split = _split_unquoted_once(part, ":")
        if split is None:
            continue
        key = _unquote_yaml(split[0].strip())
        if key:
            out[key] = _parse_yaml_scalar(split[1])
    return out


def _parse_yaml_scalar(raw):
    """A YAML scalar, inline list, or inline map — the value shapes the defs use."""
    trimmed = str(raw).strip()
    if not trimmed or trimmed in ("null", "~"):
        return None
    if trimmed == "true":
        return True
    if trimmed == "false":
        return False
    inline_list = _parse_inline_list(trimmed)
    if inline_list is not None:
        return inline_list
    inline_map = _parse_inline_map(trimmed)
    if inline_map is not None:
        return inline_map
    if not trimmed.startswith(('"', "'")):
        try:
            return int(trimmed)
        except ValueError:
            pass
    return _unquote_yaml(trimmed)


def _split_yaml_block_mapping(text):
    """``key: value`` -> ``(key, value)``, or ``None`` when *text* is a scalar.

    A YAML block mapping needs whitespace (or end of line) after the colon, so
    ``C:\\games\\ps3`` stays one scalar while ``path: /games/ps3`` splits. That
    is the rule PyYAML follows, and the fallback has to agree with it or a
    ``- path: /games/ps3`` list item in ``config.yml`` comes back as the string
    ``"path: /games/ps3"`` instead of a mapping and every consumer drops it.
    """
    quote = None
    escaped = False
    for index, char in enumerate(text):
        if quote is not None:
            if quote == '"' and not escaped and char == "\\":
                escaped = True
                continue
            if not escaped and char == quote:
                quote = None
            escaped = False
        elif char in "\"'":
            quote = char
            escaped = False
        elif char == ":" and (index + 1 == len(text) or text[index + 1] in " \t"):
            key = _unquote_yaml(text[:index].strip())
            if not key:
                return None
            return key, text[index + 1:].strip()
    return None


def _parse_yaml_list_item(raw):
    """One ``- ...`` list item: a ``key: value`` mapping, or a plain scalar."""
    split = _split_yaml_block_mapping(raw)
    if split is not None:
        return {split[0]: _parse_yaml_scalar(split[1])}
    return _parse_yaml_scalar(raw)


def _parse_yaml(text):
    """Parse an emulator definition: PyYAML when present, otherwise this subset.

    The fallback is the parser the AppImage and Windows zip actually run (the
    runtime ships no PyYAML), so it mirrors ``crates/openbox-emulators/src/defs.rs``
    ``parse_yaml_def``: unquoted ``#`` comments are stripped, ``[]``/``{}`` flow
    collections, ``- item`` lists (including one-line ``- key: value`` mappings)
    are read, and one level of nested mapping (including lists under a nested
    key, e.g. ``state.template``) is supported.
    """
    if yaml is not None:
        return yaml.safe_load(text)
    data = {}
    current = None
    current_sub = None
    for raw_line in str(text).splitlines():
        line = _strip_yaml_comment(raw_line)
        trimmed = line.strip()
        if not trimmed:
            continue
        indent = len(line) - len(line.lstrip(" \t"))
        if indent == 0:
            current_sub = None
            if trimmed.endswith(":"):
                key = _unquote_yaml(trimmed[:-1].strip())
                data[key] = None
                current = key
                continue
            split = _split_unquoted_once(trimmed, ":")
            if split is not None:
                data[_unquote_yaml(split[0].strip())] = _parse_yaml_scalar(split[1])
                current = None
            continue
        if current is None:
            continue
        if trimmed.startswith("- "):
            item = _parse_yaml_list_item(trimmed[2:])
            holder = data.get(current) if current_sub is None else None
            if current_sub is not None and isinstance(data.get(current), dict):
                holder = data[current].get(current_sub)
                if isinstance(holder, list):
                    holder.append(item)
                else:
                    data[current][current_sub] = [item]
                continue
            if current_sub is not None:
                # A subkey list under a top-level scalar: nothing to append to.
                continue
            if isinstance(holder, list):
                holder.append(item)
            else:
                data[current] = [item]
            continue
        split = _split_unquoted_once(trimmed, ":")
        if split is None:
            continue
        subkey = _unquote_yaml(split[0].strip())
        if not isinstance(data.get(current), dict):
            data[current] = {}
        if split[1].strip():
            data[current][subkey] = _parse_yaml_scalar(split[1])
            current_sub = None
        else:
            data[current][subkey] = None
            current_sub = subkey
    return data


def _as_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _compile_startup_args(raw):
    if isinstance(raw.get("startup_args"), list):
        return [str(item) for item in raw["startup_args"]]
    startup = str(raw.get("startup", "") or "").strip()
    if not startup:
        return ["{path}"]
    try:
        return shlex.split(startup)
    except ValueError:
        return startup.split()


# Quick Resume (T1) state-schema kinds, per the M0a capability matrix.
STATE_KINDS = frozenset({"retroarch", "adapter-cli", "config-override", "none"})
_EMPTY_STATE = {"kind": "none", "template": [], "capture": [], "glob": []}


def _split_state_args(value):
    """state: sub-values accept a scalar string (shlex-split) or a YAML list."""
    if value in (None, ""):
        return []
    if isinstance(value, list):
        return [str(item) for item in value]
    text = str(value).strip()
    if not text:
        return []
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _normalize_state(raw_state, adapter_id):
    if raw_state in (None, ""):
        return dict(_EMPTY_STATE)
    if not isinstance(raw_state, dict):
        raise ValueError(f"Adapter {adapter_id} state block must be a mapping.")
    kind = str(raw_state.get("kind") or "none").strip()
    if kind not in STATE_KINDS:
        raise ValueError(
            f"Adapter {adapter_id} state.kind must be one of {sorted(STATE_KINDS)}."
        )
    template = _split_state_args(raw_state.get("template"))
    capture = _split_state_args(raw_state.get("capture"))
    glob = raw_state.get("glob")
    if isinstance(glob, str):
        glob = [item for item in glob.replace(",", " ").split() if item]
    glob = [str(item) for item in (glob or [])]
    if kind == "none" and (template or capture):
        raise ValueError(
            f"Adapter {adapter_id} kind 'none' must not declare state args."
        )
    try:
        from pkg.parity.launch_tokens import validate_startup_args

        invalid = validate_startup_args(template + capture)
        if invalid:
            raise ValueError(
                f"Adapter {adapter_id} state args contain unknown tokens: {', '.join(invalid)}"
            )
    except ValueError:
        raise
    except Exception:
        pass
    return {"kind": kind, "template": template, "capture": capture, "glob": glob}


RETROARCH_CORE_CHOICE_KEY = "retroarch_core"
# A definition names its core once, in ``retroarch_core``, and puts this token where the
# core's path goes. The builder fills in the path for the install mode (system or Flatpak).
RETROARCH_CORE_TOKEN = "{retroarch_core}"
_CORE_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]*_libretro\.(?:so|dylib|dll)")


def valid_core_name(name) -> bool:
    """A RetroArch core file name such as snes9x_libretro.so: no folder part, nothing to traverse.

    Windows RetroArch cores are ``.dll`` (``snes9x_libretro.dll``), so the suffix
    set matches Rust ``defs.rs`` rather than POSIX alone.
    """
    return bool(_CORE_FILE.fullmatch(str(name or "")))


def _core_choice(value) -> str:
    text = str(value or "").strip()
    return text if valid_core_name(text) else ""


RETROARCH_SYSTEM_CORE_DIR = libretro_system_core_dir()
RETROARCH_FLATPAK_APP_ID = "org.libretro.RetroArch"


def retroarch_core_dirs(home=None) -> list:
    """Every directory RetroArch may keep its libretro cores in on this host.

    The system core directory is not the same everywhere: Fedora and the other
    64-bit RPM distributions use ``/usr/lib64/libretro``, NixOS keeps cores in
    the store, and a Flatpak or per-user RetroArch keeps them under the user's
    config. Checking only the Debian/Arch path reported a healthy core as
    missing (IN-25).
    """
    try:
        folder = Path(home) if home is not None else Path.home()
    except (RuntimeError, OSError):  # pragma: no cover - no resolvable home
        folder = None
    dirs = []
    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA")
        if appdata:
            dirs.append(Path(appdata) / "RetroArch" / "cores")
        program_files = os.environ.get("PROGRAMFILES")
        if program_files:
            dirs.append(Path(program_files) / "RetroArch" / "cores")
    elif IS_MACOS:  # pragma: no cover - macOS branch exercised on the macOS CI job
        if folder is not None:
            dirs.append(folder / "Library" / "Application Support" / "RetroArch" / "cores")
        dirs.append(Path("/Applications/RetroArch.app/Contents/Resources/cores"))
    else:
        dirs.extend(
            [
                Path("/usr/lib/libretro"),
                Path("/usr/lib64/libretro"),
                Path("/usr/local/lib/libretro"),
                Path("/usr/local/lib64/libretro"),
            ]
        )
        if folder is not None:
            dirs.append(folder / ".config" / "retroarch" / "cores")
            dirs.extend(
                [
                    folder
                    / ".var"
                    / "app"
                    / RETROARCH_FLATPAK_APP_ID
                    / "config"
                    / "retroarch"
                    / "cores"
                ]
            )
    return dirs


def retroarch_core_file(adapter, home=None):
    """The core file this adapter loads, or None when it declares no core.

    A definition's ``core_path`` names the location for the platform that
    generated it. When that exact file is absent the same core name is looked
    for in the platform's RetroArch core directories, so one Linux literal in a
    definition no longer hides a core that is actually installed elsewhere.
    """
    if not isinstance(adapter, dict):
        return None
    declared = str(adapter.get("core_path") or "").strip()
    if declared and Path(declared).is_file():
        return Path(declared)
    name = Path(declared).name if declared else ""
    if not name:
        choice = _core_choice(adapter.get("retroarch_core"))
        name = libretro_core_filename(choice) if choice else ""
    if name:
        for folder in retroarch_core_dirs(home):
            candidate = folder / name
            try:
                if candidate.is_file():
                    return candidate
            except OSError:
                continue
    return Path(declared) if declared else None


def resolved_startup_args(adapter) -> list:
    """The startup arguments with the definition's core path in place of {retroarch_core}."""
    startup = list(adapter.get("startup_args") or [])
    core = _core_choice(adapter.get("retroarch_core"))
    if core and RETROARCH_CORE_TOKEN in startup:
        startup = [RETROARCH_SYSTEM_CORE_DIR + libretro_core_filename(core) if str(arg) == RETROARCH_CORE_TOKEN else arg for arg in startup]
    return startup


def core_path_from_startup_args(startup_args, retroarch_core=None):
    """The core a definition's ``-L`` argument loads, or None when it loads none.

    Definitions name their core once, in ``retroarch_core``, and put
    ``{retroarch_core}`` where the path goes, so a definition that uses the token
    still has a concrete core path once the token is expanded. Without this the
    health check saw no core at all and reported every RetroArch adapter green.
    """
    args = [str(arg) for arg in (startup_args or [])]
    for index, arg in enumerate(args):
        if arg != "-L" or index + 1 >= len(args):
            continue
        candidate = args[index + 1]
        if candidate == RETROARCH_CORE_TOKEN:
            core = _core_choice(retroarch_core)
            if not core:
                continue
            return RETROARCH_SYSTEM_CORE_DIR + libretro_core_filename(core)
        if candidate.startswith("/") or candidate.startswith("{EmulatorDir}"):
            return candidate
    return None


def _normalize_adapter(raw):
    if not isinstance(raw, dict):
        raise ValueError("Adapter definition must be a mapping.")
    adapter_id = str(raw.get("adapter_id") or raw.get("id") or "").strip()
    emulator_id = str(raw.get("emulator_id") or raw.get("flatpak") or "").strip()
    platform = str(raw.get("platform") or "").strip()
    if not adapter_id or not emulator_id or not platform:
        raise ValueError("Adapter requires adapter_id, emulator_id, and platform.")
    extensions = raw.get("extensions") or []
    if isinstance(extensions, str):
        extensions = [extensions]
    native_exe = raw.get("native_exe", raw.get("native"))
    native_exe_windows = raw.get("native_exe_windows", raw.get("native_windows"))
    native_exe_macos = raw.get("native_exe_macos", raw.get("native_macos"))
    macos_exe_declared = "native_exe_macos" in raw or "native_macos" in raw
    # Flatpak is a Linux install path, so a definition's Flatpak id is dropped
    # on every other platform (ADR 0086).
    flatpak_app_id = raw.get("flatpak_app_id", raw.get("flatpak")) if IS_LINUX else None
    startup_args = _compile_startup_args(raw)
    if IS_WINDOWS and raw.get("startup_args_windows"):
        # Windows builds live in different places than the POSIX ones (RetroArch
        # cores beside the executable, for example), so defs may override them.
        startup_args = [str(item) for item in raw["startup_args_windows"]]
    # Validate startup_args tokens against canonical launch_tokens table
    try:
        from pkg.parity.launch_tokens import validate_startup_args

        invalid = validate_startup_args(startup_args)
        if invalid:
            raise ValueError(f"Adapter {adapter_id} startup_args contains unknown tokens: {', '.join(invalid)}")
    except ValueError:
        raise
    except Exception:
        pass
    if RETROARCH_CORE_TOKEN in startup_args and not _core_choice(raw.get("retroarch_core")):
        raise ValueError(f"Adapter {adapter_id} uses {RETROARCH_CORE_TOKEN} without a valid retroarch_core.")
    # Optional BIOS / firmware / core metadata for health checks
    bios_path = raw.get("bios_path") or raw.get("bios") or None
    bios_sha1 = raw.get("bios_sha1") or None
    firmware_path = raw.get("firmware_path") or None
    firmware_sha1 = raw.get("firmware_sha1") or None
    retroarch_core = _core_choice(raw.get("retroarch_core"))
    core_path = raw.get("core_path") or None
    if core_path is None:
        core_path = core_path_from_startup_args(startup_args, retroarch_core)
    return {
        "adapter_id": adapter_id,
        "emulator_id": emulator_id,
        "label": str(raw.get("label") or raw.get("name") or adapter_id),
        "platform": platform,
        "extensions": [ext.lower().lstrip(".") for ext in extensions],
        "native_exe": str(native_exe).strip() if native_exe else None,
        "native_exe_windows": str(native_exe_windows).strip() if native_exe_windows else None,
        # An explicitly empty value means "no verified macOS build" (ADR 0085),
        # which is not the same as a definition that predates the key.
        "native_exe_macos": (str(native_exe_macos).strip() if native_exe_macos else "") if macos_exe_declared else None,
        "flatpak_app_id": str(flatpak_app_id).strip() if flatpak_app_id else None,
        "startup_args": startup_args,
        "recommended": _as_bool(raw.get("recommended"), default=True),
        "priority": _as_int(raw.get("priority"), default=100),
        "executable_patterns": [str(item) for item in (raw.get("executable_patterns") or [])],
        "schema_version": _as_int(raw.get("schema_version"), default=SCHEMA_VERSION),
        "retroarch_core": retroarch_core,
        "bios_path": str(bios_path).strip() if bios_path else None,
        "bios_sha1": str(bios_sha1).strip().lower() if bios_sha1 else None,
        "firmware_path": str(firmware_path).strip() if firmware_path else None,
        "firmware_sha1": str(firmware_sha1).strip().lower() if firmware_sha1 else None,
        "core_path": str(core_path).strip() if core_path else None,
        "state": _normalize_state(raw.get("state"), adapter_id),
    }


def _definition_search_path(defs_dir=None):
    """Return the folders to read, highest precedence first.

    The per-user data directory shadows the bundled set so an installed
    definition pack (ADR 0060) and a user's hand-edited definition both take
    effect without ever rewriting the shipped files. Bundled definitions stay
    the always-valid fallback: nothing is deleted, and removing the installed
    pack returns the library to the shipped set.
    """
    if defs_dir is not None:
        return [Path(defs_dir)]
    folders = []
    try:
        from pkg.parity.parity_emulator_defs_update import local_defs_dir

        user_dir = local_defs_dir()
    except Exception:  # pragma: no cover - defensive: the channel is optional
        user_dir = None
    if user_dir is not None:
        folders.append(Path(user_dir))
    folders.append(Path(DEFS_DIR))
    return folders


def _load_raw_adapters(defs_dir=None):
    """Load adapters from every definition folder, earlier folders winning.

    Two things shadow: a filename present in a higher-precedence folder replaces
    the same filename below it, and an ``adapter_id`` already claimed by a
    higher-precedence folder wins regardless of filename. Without the second
    rule a local definition saved under a new name (``pcsx2-custom.yaml``)
    loaded but was then silently ignored by ``find_adapter``, while the
    platform and emulator lists ranked it first -- so which definition won
    depended on which lookup path the caller used.
    """
    adapters = []
    seen = set()
    claimed: set[str] = set()
    for folder in _definition_search_path(defs_dir):
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.yaml")):
            if path.name in seen:
                continue
            try:
                payload = _parse_yaml(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, *_YAML_ERRORS):
                continue
            if not isinstance(payload, dict):
                continue
            try:
                adapter = _normalize_adapter(payload)
            except ValueError:
                continue
            # Only a successful load shadows the bundled definition, so a
            # corrupt local file falls back instead of silently removing the
            # adapter.
            seen.add(path.name)
            adapter_id = str(adapter.get("adapter_id") or "")
            if adapter_id in claimed:
                continue
            claimed.add(adapter_id)
            adapters.append(adapter)
    return adapters


def load_adapters(defs_dir=None):
    return list(_load_raw_adapters(defs_dir))


def _file_sha1(path):
    import hashlib

    try:
        h = hashlib.sha1()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                h.update(chunk)
        return h.hexdigest().lower()
    except OSError:
        return None


def _path_matches_expected_sha1(path, expected):
    """Does a declared BIOS/firmware path satisfy its pinned SHA-1?

    A declaration may point at a directory (RPCS3's ``dev_flash`` is unpacked
    firmware hundreds of files deep) or at a single file. Hashing a directory
    raises IsADirectoryError, so the directory case used to return False for
    every real installation and the pinned SHA-1 could never be satisfied. The
    order is therefore: a directory must exist and be non-empty, and only a
    regular file is hashed.
    """
    if path.is_dir():
        try:
            return any(path.iterdir())
        except OSError:
            return False
    if expected:
        actual = _file_sha1(path)
        return actual == expected.lower() if actual else False
    return True


def _bios_ok_for_adapter(adapter, home=None):
    # Use parity_import detect_dependencies for BIOS hints, plus YAML bios_path if present
    from pathlib import Path as _Path

    # If YAML specifies bios_path, check that path (and SHA if provided)
    bios_path = adapter.get("bios_path")
    if bios_path:
        p = _Path(bios_path).expanduser()
        if not p.exists():
            return False
        return _path_matches_expected_sha1(p, adapter.get("bios_sha1"))
    # Fallback to parity_import BIOS_HINTS via detect_dependencies
    try:
        from pkg.parity.parity_import import detect_dependencies

        label = adapter.get("label", "").split(" (")[0]
        deps = detect_dependencies(label, home=home)
        # If no hints for this emulator, bios_ok is True (no BIOS required)
        if not deps.get("required"):
            return True
        # Filter bios items (exclude firmware?)
        bios_missing = [m for m in deps.get("missing", []) if "firmware" not in m.get("name", "").lower()]
        # If there are no bios-specific missing but there were required bios entries, still check
        # Actually if missing empty -> bios ok
        if not bios_missing:
            # If all missing are firmware, bios is ok
            # Check if any bios required at all? We consider bios ok if no bios missing
            return True
        return False
    except Exception:
        return True


def _firmware_ok_for_adapter(adapter, home=None):
    from pathlib import Path as _Path

    fw_path = adapter.get("firmware_path")
    if fw_path:
        p = _Path(fw_path).expanduser()
        if not p.exists():
            return False
        return _path_matches_expected_sha1(p, adapter.get("firmware_sha1"))
    try:
        from pkg.parity.parity_import import detect_dependencies

        label = adapter.get("label", "").split(" (")[0]
        deps = detect_dependencies(label, home=home)
        if not deps.get("required"):
            return True
        fw_missing = [m for m in deps.get("missing", []) if "firmware" in m.get("name", "").lower()]
        # If no firmware missing -> ok. If there are firmware hints and none missing -> ok.
        # If there are no firmware hints at all, also ok.
        # Determine if firmware is required for this adapter
        fw_required = [r for r in deps.get("required", []) if "firmware" in r.get("name", "").lower()]
        if not fw_required:
            return True
        return len(fw_missing) == 0
    except Exception:
        return True


def _core_ok_for_adapter(adapter, which=None, home=None):
    which = which or shutil.which
    core = str(adapter.get("core_path") or "").strip()
    if not core:
        # No declared core path, so there is nothing to verify here: dolphin
        # and pcsx2 load no core, and the Windows definitions point -L at
        # {EmulatorDir}\cores. Reporting those as broken would be a false
        # negative, so they stay green.
        return True
    # Core drift is separate from whether RetroArch itself is installed, and a
    # definition's literal path is only one of the places the core may live.
    found = retroarch_core_file(adapter, home=home)
    try:
        return bool(found is not None and found.is_file())
    except OSError:
        return False


def adapter_health(adapter, which=None, home=None):
    return {
        "bios_ok": _bios_ok_for_adapter(adapter, home=home),
        "firmware_ok": _firmware_ok_for_adapter(adapter, home=home),
        "core_ok": _core_ok_for_adapter(adapter, which=which, home=home),
    }


def load_registry(defs_dir=None, health=False, which=None, home=None):
    adapters = load_adapters(defs_dir)
    schema_version = adapters[0]["schema_version"] if adapters else SCHEMA_VERSION
    out_adapters = []
    for item in adapters:
        entry = {
            "adapter_id": item["adapter_id"],
            "emulator_id": item["emulator_id"],
            "label": item["label"],
            "platform": item["platform"],
            "extensions": list(item["extensions"]),
            "native_exe": item["native_exe"],
            "flatpak_app_id": item["flatpak_app_id"],
            # Resolved, so a consumer sees the core path the launch uses, never the token.
            "startup_args": resolved_startup_args(item),
            "recommended": item["recommended"],
            "priority": item["priority"],
            "state": dict(item["state"]),
        }
        if health:
            h = adapter_health(item, which=which, home=home)
            entry.update(h)
            # also include SHA1 drift info if bios_path present
            if item.get("bios_path"):
                entry["bios_sha1"] = item.get("bios_sha1")
                entry["bios_path"] = item.get("bios_path")
            if item.get("firmware_path"):
                entry["firmware_sha1"] = item.get("firmware_sha1")
                entry["firmware_path"] = item.get("firmware_path")
            if item.get("core_path"):
                entry["core_path"] = item.get("core_path")
        out_adapters.append(entry)
    return {
        "schema_version": schema_version,
        "adapters": out_adapters,
    }


def _registry():
    """The memoized adapter registry, built once and published complete.

    Three things this must not do:

    * Publish before it is filled. It used to assign ``_REGISTRY_CACHE`` with
      only ``adapters`` populated and then fill ``by_adapter_id`` and friends
      in place, so a second thread entering between the assignment and the
      index loop found a non-``None`` cache with four empty maps -- and
      ``find_adapter`` answered "no such adapter" for every game.
    * Build twice. ``_registry`` was a bare check-then-set on a module global,
      so two threads could both load every YAML file and one result was thrown
      away.
    * Rebuild while a reset is in flight. ``_reset_registry_cache`` sets the
      global to ``None`` and then refreshes the import-time snapshots, each of
      which calls straight back into ``_registry``.

    So: build into a local, take the lock for the load-and-index, and assign
    the finished dict in one statement.
    """
    global _REGISTRY_CACHE
    cached = _REGISTRY_CACHE
    if cached is not None:
        return cached
    with _REGISTRY_LOCK:
        # Another thread may have finished while this one waited.
        if _REGISTRY_CACHE is not None:
            return _REGISTRY_CACHE
        fresh = {
            "adapters": load_adapters(),
            "by_adapter_id": {},
            "by_emulator_id": {},
            "by_platform": {},
            "by_extension": {},
        }
        for adapter in fresh["adapters"]:
            fresh["by_adapter_id"][adapter["adapter_id"]] = adapter
            fresh["by_emulator_id"].setdefault(adapter["emulator_id"], []).append(adapter)
            fresh["by_platform"].setdefault(adapter["platform"], []).append(adapter)
            for extension in adapter["extensions"]:
                fresh["by_extension"].setdefault(extension, []).append(adapter)
        for key in ("by_emulator_id", "by_platform", "by_extension"):
            for value in fresh[key].values():
                value.sort(key=lambda item: (not item["recommended"], item["priority"], item["adapter_id"]))
        _REGISTRY_CACHE = fresh
        return fresh


def _replace_in_place(target, fresh) -> None:
    """Swap a collection's contents without replacing the object itself.

    Works for dicts and sets alike: a module that registered a dict has its
    keys replaced, one that registered a set has its members replaced.
    """
    target.clear()
    target.update(fresh)


def _refresh_import_snapshots() -> None:
    for module_name, attribute, builder in _IMPORT_TIME_SNAPSHOTS:
        module = sys.modules.get(module_name)
        if module is None:
            continue  # not imported yet: it will be built from current data
        _replace_in_place(getattr(module, attribute), builder())


def _reset_registry_cache():
    """Drop the memoized registry and refresh every import-time snapshot.

    ``EMULATORS``, ``PLATFORM_EMULATORS`` and ``openbox.PLATFORM_BY_EXTENSION``
    are built once at import, and ``emulators.py``, ``parity_import.py``,
    ``pkg.state.imports`` and ``pkg.parity.parity_setup_preview`` import them by
    value. Clearing only the cache therefore left a running server
    half-updated: ``find_adapter`` saw a freshly installed definition while
    every emulator list -- and folder import, which could not recognize a new
    extension -- still answered from the pre-install snapshot, so the update
    appeared not to apply until restart. Contents are swapped in place rather
    than rebound, because a rebind would not reach modules already holding the
    old object.

    The whole sequence runs under ``_REGISTRY_LOCK``. ``_refresh_import_snapshots``
    calls back into ``_registry`` through every snapshot builder, and that takes
    the same lock -- an ``RLock``, so the re-entry is the point rather than a
    deadlock. Holding it keeps a concurrent reader from arriving in the window
    where the cache is ``None`` and rebuilding a registry from a half-updated
    directory.
    """
    with _REGISTRY_LOCK:
        global _REGISTRY_CACHE
        _REGISTRY_CACHE = None
        _refresh_import_snapshots()


def adapter_executable(adapter):
    """Binary name for an adapter on this host.

    Windows defs ship a separate binary name (``retroarch.exe``) and macOS
    defs ship an app bundle name (``RetroArch.app``); the POSIX name is
    only a fallback when the platform key is absent. An explicitly empty
    macOS value means no verified build (ADR 0085), so it stays empty
    instead of resolving to the Linux binary.
    """
    native = adapter.get("native_exe") or ""
    if IS_WINDOWS and adapter.get("native_exe_windows"):
        return adapter["native_exe_windows"]
    if IS_MACOS:
        macos = adapter.get("native_exe_macos")
        if macos is not None:
            return macos
    return native


def load_definitions(defs_dir=None):
    if defs_dir is not None:
        adapters = load_adapters(defs_dir)
    else:
        adapters = _registry()["adapters"]
    definitions = []
    for adapter in adapters:
        definitions.append({
            "id": adapter["adapter_id"],
            "name": adapter["label"],
            "extensions": list(adapter["extensions"]),
            "platforms": [adapter["platform"]],
            "startup": join_command(resolved_startup_args(adapter)),
            "startup_args": resolved_startup_args(adapter),
            "executable_patterns": list(adapter["executable_patterns"]),
            "flatpak": adapter["flatpak_app_id"] or "",
            "native": adapter_executable(adapter) or "",
            "emulator_id": adapter["emulator_id"],
            "emulator_def": adapter["adapter_id"],
            "state": dict(adapter["state"]),
        })
    return definitions


def build_emulators_dict(adapters=None):
    adapters = adapters or _registry()["adapters"]
    emulators = {}
    for adapter in adapters:
        app_id = adapter["emulator_id"]
        entry = emulators.setdefault(app_id, {
            "name": adapter["label"].split(" (")[0],
            "native": adapter_executable(adapter) or "",
            "profiles": {},
        })
        if not entry["native"]:
            entry["native"] = adapter_executable(adapter) or ""
        entry["profiles"][adapter["platform"]] = join_command(resolved_startup_args(adapter))
    return emulators


def build_platform_emulators(adapters=None):
    adapters = adapters or _registry()["adapters"]
    grouped = {}
    for adapter in adapters:
        grouped.setdefault(adapter["platform"], []).append(
            (adapter["emulator_id"], adapter["label"].split(" (")[0])
        )
    result = {}
    for platform, items in grouped.items():
        seen = set()
        ordered = []
        for app_id, name in items:
            if app_id in seen:
                continue
            seen.add(app_id)
            ordered.append((app_id, name))
        result[platform] = ordered
    return result


def file_suffixes(name):
    """Every dotted suffix of a file name, longest first: "a.p8.png" -> .p8.png, .png.

    A definition may declare a compound extension ("p8.png" for an exported
    PICO-8 cartridge), and `Path.suffix` only ever returns the last component.
    Matching on the whole name, longest suffix first, keeps ".p8.png" from also
    matching every plain ".png" cover image.
    """
    text = str(name).casefold()
    suffixes = []
    index = text.find(".")
    while index != -1:
        suffixes.append(text[index:])
        index = text.find(".", index + 1)
    return suffixes


def match_extension(name, extensions):
    """The declared extension a file name ends with, or None.

    ``extensions`` is any iterable of extensions with or without a leading dot.
    The longest match wins, so a declared "p8.png" beats a declared "png".
    """
    normalized = {
        (ext if str(ext).startswith(".") else f".{ext}").casefold()
        for ext in extensions
    }
    for suffix in file_suffixes(name):
        if suffix in normalized:
            return suffix
    return None


def stem_for_extension(name, extension=None):
    """Strip the matched (possibly compound) extension from ``name``."""
    text = str(name)
    if extension:
        ext = str(extension)
        dotted = ext if ext.startswith(".") else f".{ext}"
        if len(text) > len(dotted) and text.casefold().endswith(dotted.casefold()):
            return text[: -len(dotted)]
    return Path(text).stem


def _adapter_rank(adapter):
    """Registry order: recommended first, then the lowest ``priority``, then id."""
    return (
        not _as_bool(adapter.get("recommended"), default=True),
        _as_int(adapter.get("priority"), default=100),
        str(adapter.get("adapter_id") or ""),
    )


def build_platform_by_extension(adapters=None):
    """Extension -> platform, the highest-ranked adapter claiming it winning.

    Filename order used to decide (``dolphin-iso.yaml`` sorted first and
    claimed every ``.iso`` for GameCube despite ``priority: 30``).
    """
    adapters = adapters or _registry()["adapters"]
    mapping = {}
    for adapter in sorted(adapters, key=_adapter_rank):
        for extension in adapter["extensions"]:
            dotted = f".{extension}"
            if dotted not in mapping:
                mapping[dotted] = adapter["platform"]
    return mapping


EMULATORS = build_emulators_dict()
PLATFORM_EMULATORS = build_platform_emulators()


# Import-time snapshots of registry-derived data, so they can be refreshed when
# the definitions on disk change. Each entry is (module_name, attribute,
# builder) and is resolved through sys.modules at refresh time: the target may
# live in a module that has not been imported yet, and it must be refreshed in
# place because other modules import these objects by value.
_IMPORT_TIME_SNAPSHOTS = [
    (__name__, "EMULATORS", build_emulators_dict),
    (__name__, "PLATFORM_EMULATORS", build_platform_emulators),
]


def register_import_snapshot(module_name: str, attribute: str, builder) -> None:
    """Register an import-time snapshot owned by another module.

    A module that derives a dict or set from this registry at import time
    should register it here, or a definition update will leave that surface
    stale until the process restarts. The case that motivated this is
    folder import: it consults two separate objects, the extension scan
    whitelist and the extension-to-platform map, so refreshing one without
    the other leaves an installed definition either unrecognised or
    undiscoverable -- the map naming an extension the scan filter rejects is
    no better than not knowing it at all.
    """
    _IMPORT_TIME_SNAPSHOTS.append((module_name, attribute, builder))


def find_adapter(adapter_id="", emulator_id=""):
    registry = _registry()
    adapter_id = str(adapter_id or "").strip()
    emulator_id = str(emulator_id or "").strip()
    if adapter_id:
        found = registry["by_adapter_id"].get(adapter_id)
        if found:
            return found
    if emulator_id:
        matches = registry["by_emulator_id"].get(emulator_id, [])
        if len(matches) == 1:
            return matches[0]
    return None


def _flatpak_installed(app_id, flatpak, *, run=None) -> bool:
    """Whether ``flatpak info <app_id>`` succeeds, memoized for a short window.

    The probe costs one process spawn (~50 ms) and ``detect_adapter_prefix``
    runs per adapter per launch resolution, so the answer is cached for
    :data:`FLATPAK_PROBE_TTL_SECONDS`. A Flatpak the user installs while the
    server runs is seen once that window elapses.
    """
    key = (str(flatpak), str(app_id))
    now = time.monotonic()
    with _FLATPAK_PROBE_LOCK:
        cached = _FLATPAK_PROBE_CACHE.get(key)
    if cached is not None and now - cached[0] < FLATPAK_PROBE_TTL_SECONDS:
        return cached[1]
    installed = flatpak_app_installed(app_id, run=run, flatpak=str(flatpak))
    with _FLATPAK_PROBE_LOCK:
        _FLATPAK_PROBE_CACHE[key] = (now, installed)
    return installed


def reset_flatpak_probe_cache():
    """Forget memoized Flatpak install probes (tests, and after an install)."""
    with _FLATPAK_PROBE_LOCK:
        _FLATPAK_PROBE_CACHE.clear()


def detect_adapter_prefix(adapter, which=None):
    which = which or shutil.which
    if IS_MACOS and adapter.get("native_exe_macos") == "":
        # ADR 0085: no verified macOS build. A same-named Linux tool or a
        # matching executable pattern must not make it look installable.
        return []
    native = adapter_executable(adapter)
    if native:
        resolved = resolve_native_executable(native, which=which)
        if resolved:
            return [resolved]
    flatpak = adapter.get("flatpak_app_id") or ""
    if IS_LINUX and flatpak:
        flatpak_bin = which("flatpak")
        # `which("flatpak")` only proves the tool is installed, not the app:
        # returning `flatpak run <app>` for an app that is not installed let
        # `detect_adapter_for_platform` pick it over a later, working adapter
        # (PP-234).
        if flatpak_bin and _flatpak_installed(flatpak, flatpak_bin):
            return ["flatpak", "run", flatpak]
    patterns = list(adapter.get("executable_patterns", []))
    if IS_WINDOWS and adapter.get("native_exe_windows"):
        patterns.insert(0, adapter["native_exe_windows"])
    for pattern in patterns:
        found = which(pattern)
        if found:
            return [found]
    return []


def detect_emulator(definition):
    return detect_adapter_prefix(definition)


def detect_adapter_for_platform(platform, which=None):
    which = which or shutil.which
    for adapter in _registry()["by_platform"].get(platform, []):
        if detect_adapter_prefix(adapter, which=which):
            return adapter
    return None


# RetroArch's Flatpak has no cores of its own and cannot see the host's
# /usr/lib/libretro (verified: "Frontend is built for dynamic libretro cores,
# but path is not set"). Its cores live in the user's app config directory,
# which the sandbox sees at the same path.


def retroarch_flatpak_core_dir(home=None) -> str:
    base = Path(home) if home else Path.home()
    return str(base / ".var" / "app" / RETROARCH_FLATPAK_APP_ID / "config" / "retroarch" / "cores")


def flatpak_core_path(core, prefix, home=None):
    """Return the core path a Flatpak RetroArch launch must use.

    Only a host system-core path under a Flatpak prefix is rewritten; a native
    launch and any other value pass through unchanged.
    """
    text = str(core)
    if prefix and prefix[0] == "flatpak" and text.startswith(RETROARCH_SYSTEM_CORE_DIR):
        return str(Path(retroarch_flatpak_core_dir(home)) / Path(text).name)
    return text


def apply_core_override(adapter, game):
    """The adapter with its RetroArch core replaced by the one this game chose, if it chose one.

    A definition that uses the core token takes the choice directly. A literal ``-L`` pointing
    at the system folder, or at a Windows ``cores\\<core>.dll``, is replaced in place. Other
    arguments and other emulators come back unchanged.
    """
    choice = str((game or {}).get(RETROARCH_CORE_CHOICE_KEY) or "").strip()
    if not valid_core_name(choice):
        return adapter
    startup = list(adapter.get("startup_args") or [])
    if RETROARCH_CORE_TOKEN in startup:
        updated = {**adapter, "retroarch_core": choice}
        if adapter.get("core_path"):
            updated["core_path"] = str(
                Path(str(adapter["core_path"])).with_name(libretro_core_filename(choice))
            )
        return updated
    replaced = False
    for index in range(len(startup) - 1):
        if str(startup[index]) != "-L":
            continue
        path = str(startup[index + 1])
        if path.startswith(RETROARCH_SYSTEM_CORE_DIR):
            startup[index + 1] = RETROARCH_SYSTEM_CORE_DIR + libretro_core_filename(choice)
        elif path.endswith(".dll") and "\\cores\\" in path:
            # Windows builds keep the same core names with a .dll suffix, beside the executable.
            startup[index + 1] = path.rsplit("\\", 1)[0] + "\\" + Path(choice).stem + ".dll"
        else:
            continue
        replaced = True
    if not replaced:
        return adapter
    updated = {**adapter, "startup_args": startup}
    if adapter.get("core_path"):
        updated["core_path"] = str(
            Path(str(adapter["core_path"])).with_name(libretro_core_filename(choice))
        )
    return updated


def installed_retroarch_cores(home=None) -> list[dict]:
    """RetroArch cores present in the system folder or the Flatpak app's cores folder."""
    found: dict[str, str] = {}
    for location, folder in (("system", RETROARCH_SYSTEM_CORE_DIR), ("flatpak", retroarch_flatpak_core_dir(home))):
        try:
            names = [entry.name for entry in os.scandir(folder) if valid_core_name(entry.name)]
        except OSError:
            continue
        for name in names:
            found.setdefault(name, location)
    return [{"name": name, "location": found[name]} for name in sorted(found)]


def build_adapter_argv(adapter, game, rom_path, prefix=None, data_dir="", which=None):
    adapter = apply_core_override(adapter, game)
    which = which or shutil.which
    prefix = prefix or detect_adapter_prefix(adapter, which=which)
    if not prefix:
        raise FileNotFoundError(f"No emulator found for {adapter.get('label', adapter.get('adapter_id'))}.")
    args = list(prefix)
    emu_dir = path_parent(prefix[0]) if prefix else ""
    startup = resolved_startup_args(adapter)
    for index, value in enumerate(startup):
        text = apply_tokens(str(value), game, path=str(rom_path), emulator_dir=emu_dir, data_dir=data_dir)
        if index and str(startup[index - 1]) == "-L":
            text = flatpak_core_path(text, prefix)
        args.append(text)
    if _mame_rom_argument(adapter, args):
        rom = Path(args[-1])
        args[-1:] = ["-rompath", str(rom.parent), rom.stem]
    return args


def _mame_rom_argument(adapter, args) -> bool:
    """MAME treats a non-option argument as a driver name, not a zip path."""
    if len(args) < 2:
        return False
    identity = f"{adapter.get('adapter_id', '')} {adapter.get('emulator_id', '')} {args[0]}".casefold()
    if "mame" not in identity:
        return False
    return Path(str(args[-1])).suffix.casefold() in {".zip", ".7z"}


def build_launch_command(definition, rom_path, prefix=None):
    prefix = prefix or detect_emulator(definition)
    if not prefix:
        raise FileNotFoundError(f"No emulator found for {definition.get('name', definition.get('id'))}.")
    adapter = {
        "adapter_id": definition.get("id", ""),
        "label": definition.get("name", definition.get("id", "")),
        "startup_args": definition.get("startup_args") or _compile_startup_args(definition),
        "retroarch_core": definition.get("retroarch_core", ""),
    }
    return build_adapter_argv(adapter, definition, rom_path, prefix=prefix)


def candidates_for_extension(extension, definitions=None):
    extension = str(extension).lower().lstrip(".")
    if definitions is not None:
        matches = []
        for definition in definitions:
            if extension in definition.get("extensions", []):
                matches.append(definition)
        return matches
    return list(_registry()["by_extension"].get(extension, []))


# Disc and image extensions several systems share. Guessing one imported a PlayStation
# image as a Sega CD game, so these ask the user instead (ADR 0061 addendum).
AMBIGUOUS_DISC_EXTENSIONS = (".bin", ".cue", ".iso", ".chd", ".ciso", ".pbp", ".wad")


def platform_options_for_extension(extension, adapters=None) -> list:
    """The systems that share an ambiguous disc extension, sorted; empty for any other extension."""
    dotted = "." + str(extension or "").lower().lstrip(".")
    if dotted not in AMBIGUOUS_DISC_EXTENSIONS:
        return []
    adapters = adapters or _registry()["adapters"]
    bare = dotted.lstrip(".")
    platforms = sorted({str(a["platform"]) for a in adapters if bare in a["extensions"] and a.get("platform")})
    return platforms if len(platforms) > 1 else []


def platform_for_extension(extension, definitions=None):
    matches = candidates_for_extension(extension, definitions=definitions)
    if not matches:
        return "", None
    first = matches[0]
    if definitions is not None:
        platform = first.get("platforms", ["ROM"])[0]
        return platform, first
    return first.get("platform", ""), {
        "id": first["adapter_id"],
        "name": first["label"],
        "extensions": list(first["extensions"]),
        "platforms": [first["platform"]],
        "startup": join_command(resolved_startup_args(first)),
        "startup_args": resolved_startup_args(first),
        "executable_patterns": list(first["executable_patterns"]),
        "flatpak": first["flatpak_app_id"] or "",
        "native": first["native_exe"] or "",
        "emulator_id": first["emulator_id"],
        "emulator_def": first["adapter_id"],
    }


def _launch_emulator_id(game, args, emulator_id=""):
    """Resolve the settings schema key for a launch command.

    Explicit ids win; otherwise the adapter id, then the first executable on
    the command line. Unknown emulators simply have no managed settings.
    """
    from pkg.parity.parity_emulator_settings import canonical_emulator_id

    for candidate in (emulator_id, game.get("emulator_id"), game.get("emulator_adapter_id")):
        try:
            return canonical_emulator_id(candidate)
        except ValueError:
            continue
    # ``flatpak run org.libretro.RetroArch ...`` launches an emulator too: naming it from
    # the Flatpak app id is what keeps managed emulator settings from being skipped.
    app_id = flatpak_app_id_from_argv(args)
    if app_id:
        try:
            return canonical_emulator_id(app_id)
        except ValueError:
            pass
    executable = Path(str(args[0] if args else "")).name.casefold()
    if executable == "mame" or executable.startswith("mame"):
        return "mame"
    if "retroarch" in executable:
        return "retroarch"
    return ""


def flatpak_app_id_from_argv(args):
    """The Flatpak application id a ``flatpak run <app-id> ...`` wrapper launches.

    ``flatpak run`` accepts its own options (``--arch``, ``--command``, ...) before the app
    id, so the first non-option argument after ``run`` is the app id.
    """
    parts = [str(part) for part in (args or [])]
    if not parts:
        return ""
    executable = Path(parts[0].replace("\\", "/")).name.casefold()
    if executable.endswith(".exe"):
        executable = executable[:-4]
    if executable != "flatpak":
        return ""
    try:
        run_index = parts.index("run", 1)
    except ValueError:
        return ""
    for arg in parts[run_index + 1:]:
        if not arg.startswith("-"):
            return arg
    return ""


_TARGET_TOKENS = ("{path}", "{imagepath}", "{app_id}", "{lutris_id}", "{heroic_app_id}")


def _command_includes_target(command: str) -> bool:
    """True when the command already names the game, so the path must not be appended.

    ``{Path}`` and storefront tokens (``{app_id}``, ``{lutris_id}``,
    ``{heroic_app_id}``) are the target. Appending ``path`` again makes
    ``open`` launch the opener binary and passes the ROM twice.
    """
    folded = str(command or "").casefold()
    return any(token in folded for token in _TARGET_TOKENS)


def effective_core_for_adapter(adapter, prefix=None):
    """Return the effective libretro core path or filename for *adapter*."""
    if not isinstance(adapter, dict):
        return ""
    prefix = list(prefix or [])
    explicit = str(adapter.get("core_path") or "").strip()
    if explicit:
        return flatpak_core_path(explicit, prefix)
    startup = resolved_startup_args(adapter)
    emu_dir = path_parent(prefix[0]) if prefix else ""
    try:
        idx = list(startup).index("-L")
        cand = str(startup[idx + 1] or "").replace("{EmulatorDir}", emu_dir).strip()
        if cand:
            return flatpak_core_path(cand, prefix)
    except (ValueError, IndexError, TypeError):
        pass
    return str(adapter.get("retroarch_core") or "").strip()


def resolve_launch(game, profiles, *, which=None, data_dir="", state=None, emulator_id=""):
    which = which or shutil.which
    path = str(game.get("path", "") or "")
    if not path:
        raise ValueError(f"{game.get('name', 'This game')} has no launch path.")
    if not Path(path).exists():
        raise FileNotFoundError(f"The configured path no longer exists:\n{path}")
    launch_path = path
    game_command = str(game.get("launch", "") or "").strip()
    platform = str(game.get("platform", "") or "")
    precedence = "direct_exe"
    args = None
    resolved_adapter = None
    effective_core = ""

    if game_command:
        args = build_launch_args(game_command, game, path=launch_path, data_dir=data_dir)
        if not _command_includes_target(game_command):
            args.append(launch_path)
        precedence = "game_launch"
    else:
        adapter = find_adapter(game.get("emulator_adapter_id", ""), game.get("emulator_id", ""))
        if adapter:
            effective = apply_core_override(adapter, game)
            prefix = detect_adapter_prefix(effective, which=which)
            if prefix:
                try:
                    args = build_adapter_argv(
                        effective, game, launch_path, prefix=prefix, data_dir=data_dir, which=which
                    )
                    resolved_adapter = effective
                    effective_core = effective_core_for_adapter(effective, prefix)
                    precedence = "game_adapter"
                except FileNotFoundError:
                    args = None
        if args is None:
            profile_command = str(profiles.get(platform, "") or "").strip()
            if profile_command:
                args = build_launch_args(profile_command, game, path=launch_path, data_dir=data_dir)
                if not _command_includes_target(profile_command):
                    args.append(launch_path)
                precedence = "platform_profile"
        if args is None:
            detected = detect_adapter_for_platform(platform, which=which)
            if detected:
                effective = apply_core_override(detected, game)
                prefix = detect_adapter_prefix(effective, which=which)
                if prefix:
                    try:
                        args = build_adapter_argv(
                            effective, game, launch_path, prefix=prefix, data_dir=data_dir, which=which
                        )
                        resolved_adapter = effective
                        effective_core = effective_core_for_adapter(effective, prefix)
                        precedence = "registry_adapter"
                    except FileNotFoundError:
                        args = None
    if args is None:
        if Path(launch_path).suffix.lower() == ".sh":
            # Probe for an interpreter but record the plain name: a host-specific
            # path (/usr/bin/bash) would be replayed on hosts with another layout.
            if which("bash"):
                shell = "bash"
            elif which("sh"):
                shell = "sh"
            elif IS_WINDOWS:
                raise FileNotFoundError("Shell scripts require bash or sh on PATH.")
            else:
                shell = "bash"
            args = [shell, launch_path]
        else:
            args = [launch_path]
        precedence = "direct_exe"

    warnings = []
    if state is not None:
        try:
            from pkg.parity.parity_emulator_settings import apply_to_command, is_managed

            canonical = _launch_emulator_id(game, args, emulator_id)
            if canonical and is_managed(state, canonical):
                args, _env, meta = apply_to_command(canonical, platform, args, state, data_dir)
                warnings.extend(str(item) for item in meta.get("warnings") or [])
        except (OSError, ValueError) as error:
            warnings.append(f"Emulator settings were not applied: {error}")

    return {
        "args": args,
        "cwd": str(Path(launch_path).parent),
        "precedence": precedence,
        "warnings": warnings,
        "adapter": resolved_adapter,
        "effective_core": effective_core,
    }


def scan_folder(folder, definitions=None, emulator_id=None, recursive=True):
    folder = Path(folder).expanduser()
    if not folder.is_dir():
        raise ValueError("Scan folder does not exist.")
    if definitions is not None:
        adapters = []
        for definition in definitions:
            adapters.append({
                "adapter_id": definition.get("id", ""),
                "emulator_id": definition.get("emulator_id") or definition.get("flatpak") or definition.get("id", ""),
                "label": definition.get("name", definition.get("id", "")),
                "platform": (definition.get("platforms") or ["ROM"])[0],
                "extensions": list(definition.get("extensions", [])),
            })
    else:
        adapters = list(_registry()["adapters"])
    emulator_id = str(emulator_id or "").strip()
    if emulator_id:
        adapters = [
            item for item in adapters
            if item.get("emulator_id") == emulator_id or item.get("adapter_id") == emulator_id
        ]
    extension_map = {}
    for adapter in (adapters if definitions is not None else sorted(adapters, key=_adapter_rank)):
        for extension in adapter.get("extensions", []):
            extension_map.setdefault(extension, adapter)
    # Without an explicit emulator the platform of a shared disc extension or
    # an archive is detected (header, folder, filename), never guessed from
    # whichever definition claims the extension first (issue #101).
    detect = None
    if not emulator_id:
        from pkg.parity import parity_rom_detect as detect
    games = []
    iterator = folder.rglob("*") if recursive else folder.iterdir()
    for path in iterator:
        if not path.is_file():
            continue
        # Longest suffix wins, so a declared "p8.png" matches a cartridge and a
        # plain "png" does not: Path.suffix only reports the last component.
        matched = match_extension(path.name, extension_map)
        if not matched:
            continue
        adapter = extension_map.get(matched[1:])
        if not adapter:
            continue
        platform = adapter.get("platform") or "ROM"
        archive_fields = {}
        if detect is not None and (detect.is_ambiguous_suffix(path.name) or detect.is_archive_suffix(path.name)):
            found = detect.detect_rom_platform(path)
            detected = found.get("platform") or ""
            member = found.get("archive_member") or ""
            if found.get("extract_archive") and member:
                archive_fields = {"archive_member": member, "extract_archive": True}
                if not detected:
                    member_adapter = extension_map.get(detect._suffix(member).lstrip(".")) or {}
                    detected = member_adapter.get("platform") or ""
            if detected and detected != platform:
                platform = detected
                claim = (detect._suffix(member) if member else matched).lstrip(".")
                adapter = _adapter_for_platform(adapters, detected, claim) or adapter
        games.append({
            # Strip the matched suffix, so "game.p8.png" is named "game" and not
            # "game.p8" (stem only drops the last component).
            "name": path.name[: len(path.name) - len(matched)],
            "platform": platform,
            "path": str(path),
            "rom_name": path.name,
            "source": adapter.get("label", adapter.get("adapter_id", "Emulator")),
            "emulator_def": adapter.get("adapter_id"),
            "emulator_id": adapter.get("emulator_id"),
            **archive_fields,
        })
    return games


def _adapter_for_platform(adapters, platform, extension):
    """The best adapter for a detected platform, preferring one that claims *extension*."""
    ranked = sorted((item for item in adapters if item.get("platform") == platform), key=_adapter_rank)
    for adapter in ranked:
        if extension in adapter.get("extensions", []):
            return adapter
    return ranked[0] if ranked else None


def merge_profiles_from_definitions(existing_profiles, defs_dir=None):
    profiles = dict(existing_profiles or {})
    if defs_dir is not None:
        # Only the caller's own directory is read here, so the shared registry
        # cache is left alone: resetting it flushed every other reader's snapshot
        # and republished ``EMULATORS`` in place from a settings save (PP-235).
        adapters = load_adapters(defs_dir)
    else:
        adapters = _registry()["adapters"]
    for adapter in adapters:
        prefix = detect_adapter_prefix(adapter)
        if not prefix:
            continue
        command = build_adapter_argv(adapter, {"name": adapter["label"]}, "{path}", prefix=prefix)
        profiles.setdefault(adapter["platform"], join_command(command))
    return profiles


def list_scan_configs(state):
    configs = state.get("settings", {}).get("emulator_scan_configs", [])
    return configs if isinstance(configs, list) else []


def save_scan_config(state, folder, emulator_id, auto_update=False):
    folder = str(folder).strip()
    emulator_id = str(emulator_id).strip()
    if not folder or not emulator_id:
        raise ValueError("Folder and emulator id are required.")
    configs = list_scan_configs(state)
    entry = {"folder": folder, "emulator_id": emulator_id, "auto_update": bool(auto_update)}
    configs = [item for item in configs if item.get("folder") != folder]
    configs.append(entry)
    state.setdefault("settings", {})["emulator_scan_configs"] = configs
    return entry


def main():
    text = """schema_version: 1
adapter_id: demo
emulator_id: demo.emulator
label: Demo
extensions:
  - iso
  - cso
platform: Single
startup_args:
  - "{path}"
recommended: true
priority: 1
"""
    data = _parse_yaml(text)
    assert data["adapter_id"] == "demo"
    assert data["label"] == "Demo"
    assert data["extensions"] == ["iso", "cso"]
    assert data["platform"] == "Single"
    print("emulator-defs fallback parser self-test: ok")


if __name__ == "__main__":
    main()
