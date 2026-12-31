"""Local OpenBox plugin packages and hooks.

The plugin surface is frozen as API v1 (see docs/plugin-api.md): manifest
hooks, palette commands, a bounded library read, and a notification post.
Everything else is internal and may change.
"""

import contextlib
import hashlib
import json
import logging
import math
import re
import shutil
import subprocess
import sys
import threading
import tempfile
import time
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from archives import safe_zip_extract
from backend_io import atomic_write_text
from pkg.platform_compat import file_lock, resolved_data_dir, user_symlink_component


# Capability declarations are additive on top of the frozen v1 hook set
# (ADR 0077). Each capability name maps to the hook a plugin must declare;
# the host refuses a capability whose hook is missing.
CAPABILITY_HOOKS = {
    "storefront": "storefront",
    "metadata": "metadata",
    "media": "media",
    "stats": "stats",
    "emulator_settings": "emulator",
    "discovery": "discovery",
}
CAPABILITY_HOOK_NAMES = frozenset(CAPABILITY_HOOKS.values())
# Hooks that receive the data bag, capability settings, and credentials.
PRIVILEGED_HOOK_NAMES = frozenset(CAPABILITY_HOOK_NAMES)
HOOKS = (
    {"before_launch", "after_session", "library", "command", "library_source", "events"}
    | set(PRIVILEGED_HOOK_NAMES)
)
# Per-hook wall-clock budgets. Legacy hooks keep the historical 5 s.
HOOK_TIMEOUTS = {
    "storefront": 30,
    "metadata": 15,
    "media": 15,
    "stats": 15,
    "emulator": 10,
    "discovery": 10,
    "default": 5,
}
# Declared-permission whitelist for 1.14.0. A plugin that wants anything else
# is refused at manifest read time; grants never exceed declarations.
PERMISSIONS = frozenset({"network"})
PLUGIN_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
# These names are OpenBox store directories and files, not packages. An install
# with one of them replaces the credential store or plugins-state.json.
RESERVED_PLUGIN_IDS = frozenset({"data", "credentials", "plugins-state.json"})
COMMAND_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
# The only plugin API this build runs (ADR 0108). A missing api_version and an
# explicit 1 are the same refusal: the v1 runner is gone.
PLUGIN_API_VERSIONS = (2,)
PLUGIN_API_VERSION = PLUGIN_API_VERSIONS[-1]
PLUGIN_API_VERSION_SUPPORTED = PLUGIN_API_VERSION
PLUGIN_API_RETIRED = "PLUGIN_API_RETIRED"
PLUGIN_API_RETIRED_MESSAGE = (
    "Plugin api_version is required and must be 2. OpenBox 3.0 removed the v1 runner."
)
RUNNER_V2 = Path(__file__).with_name("plugin_runner_v2.py")


class PluginApiRetired(ValueError):
    """A manifest omits api_version or still asks for the v1 runner."""

    code = PLUGIN_API_RETIRED
# Events a v2 plugin may subscribe to. A manifest naming anything else is refused.
SUBSCRIPTIONS = frozenset({
    "library.changed",
    "library.progress",
    "session.started",
    "session.ended",
    "game.launched",
})
LOGGER = logging.getLogger("openbox.plugins")
MAX_PLUGIN_PAYLOAD = 2 * 1024 * 1024
# A v2 plugin may return more than a v1 plugin, but the output is still capped (ADR 0092).
MAX_PLUGIN_OUTPUT_V2 = 4 * 1024 * 1024
MAX_COMMANDS = 32
MAX_LIBRARY_ENTRIES = 500
MAX_PLUGIN_DATA = 1024 * 1024
MAX_PLUGIN_DATA_KEY = 128
MAX_PLUGIN_DATA_DEPTH = 4
MAX_CREDENTIAL_KEYS = 128
MAX_CREDENTIAL_VALUE = 4096
MAX_CAPABILITY_NAME = 80
MAX_CAPABILITY_PLATFORM = 40
MAX_CAPABILITY_MEDIA_KINDS = 20
MAX_EMULATOR_CAPABILITIES = 8
MAX_MESSAGE_KEYS = 64
MAX_MESSAGE_TEXT = 500
MESSAGE_LOCALES = ("en", "es", "de", "fr", "pt")
NOTIFICATION_LEVELS = frozenset({"info", "success", "warning", "error"})
CAPABILITY_ID = PLUGIN_ID
EMULATOR_CAPABILITY_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MESSAGE_KEY = re.compile(r"^[a-z0-9._-]{1,64}$")
UNSANDBOXED_PLUGINS_ENV = "OPENBOX_ALLOW_UNSANDBOXED_PLUGINS"


def _capability_media_kinds():
    """Media kinds a metadata/media capability may declare.

    Imported lazily: plugins.py is imported very early by web_app, and the
    media field tables pull in state modules that must not import plugins.
    """
    try:
        from pkg.state.media_probe import MEDIA_PATH_FIELDS, MEDIA_TYPES_ALL
        return frozenset(MEDIA_PATH_FIELDS) | frozenset(MEDIA_TYPES_ALL) | {"screenshots"}
    except Exception:  # an unavailable media module must not block manifests
        return frozenset({
            "cover", "background", "screenshots", "clear_logo", "fanart",
            "banner", "icon", "box_back", "box_spine", "box_3d",
            "title_screen", "cart_front", "cart_back", "disc", "advertisement",
            "manual", "video", "music", "video_snap", "video_theme",
            "video_trailer",
        })


def sandbox_status():
    """Report the sandbox mode the host will use for plugin execution."""
    if os.environ.get(UNSANDBOXED_PLUGINS_ENV) == "1":
        return "disabled"
    if not shutil.which("bwrap"):
        return "unavailable"
    try:
        return "ready" if _sandbox_available() else "unavailable"
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        # A mocked or broken subprocess layer must fail toward "unavailable"
        # (skip the plugin) rather than break session bookkeeping.
        return "unavailable"


def _clean_commands(raw, plugin_id):
    if raw in (None, []):
        return []
    if not isinstance(raw, list) or len(raw) > MAX_COMMANDS:
        raise ValueError("Plugin commands must be a bounded list.")
    commands = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("Plugin commands must be objects with id and label.")
        command_id = str(item.get("id") or "").strip()
        label = str(item.get("label") or "").strip()
        if not COMMAND_ID.fullmatch(command_id) or not label:
            raise ValueError("Plugin commands need a valid id and a label.")
        if command_id in seen:
            raise ValueError("Plugin command ids must be unique.")
        seen.add(command_id)
        commands.append({
            "id": command_id,
            "label": label[:80],
            "description": str(item.get("description") or "")[:280],
            "plugin_id": plugin_id,
            "source": "manifest",
        })
    return commands


#: Top-level directories the sandbox already masks. The data directory is
#: usually under /home and therefore covered by accident rather than by
#: design; see _sandboxed_command.
SANDBOX_MASKED_PREFIXES = ("/home", "/tmp", "/run", "/mnt", "/media")


def _needs_data_dir_mask(data_posix: str) -> bool:
    """True when the data directory is not already hidden by a --tmpfs.

    Kept as a pure function of a POSIX path string so the prefix rule can be
    tested on any platform. ``Path.resolve()`` on Windows prepends a drive
    letter, so a test that fed it "/srv/data" would be asserting about a path
    that cannot exist on the host running the test.
    """
    return not any(
        data_posix == prefix or data_posix.startswith(prefix + "/")
        for prefix in SANDBOX_MASKED_PREFIXES
    )


def _require_api_version(api_version):
    """api_version 2 is the only legal value. 1 raises PluginApiRetired."""
    if api_version == 2:
        return
    if api_version == 1:
        raise PluginApiRetired(PLUGIN_API_RETIRED_MESSAGE)
    raise ValueError(f"Plugin requires API v{api_version}; this build supports v2.")


def _sandboxed_command(package_root, entry, hook, *, share_net=False, api_version=2):
    """Build a bubblewrap command with no user-home or network access.

    ``share_net`` re-shares the host network namespace and is only passed for
    plugins the user explicitly granted the ``network`` permission. It must
    come after ``--unshare-all``: bubblewrap applies namespace flags in
    order, so a later ``--share-net`` clears the net bit ``--unshare-all``
    set without touching the other namespaces.
    """
    _require_api_version(api_version)
    runner_name = "plugin_runner_v2.py"
    bubblewrap = shutil.which("bwrap")
    if not bubblewrap:
        return None
    relative_entry = entry.relative_to(package_root)
    command = [
        bubblewrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
    ]
    if share_net:
        command.append("--share-net")
    # Mask the data directory explicitly.
    #
    # The five --tmpfs entries below only protect the data directory *by
    # accident*: it normally lives under $HOME, and /home is masked. But
    # OPENBOX_DATA_DIR is a documented, supported override, and
    # default_data_dir() falls back to the process cwd when the home directory
    # cannot be determined. Either way, a data directory outside those five
    # paths stays readable through the --ro-bind of the whole filesystem --
    # library.json, settings.json (which holds provider credentials) and the
    # plugin state.
    #
    # Masking it by resolved path is free, because the plugin contract already
    # gives a plugin everything it is entitled to on stdin: plugin_runner_v2.py
    # reads JSON Lines from sys.stdin and plugins.py documents per-plugin settings as
    # travelling in that payload. No legitimate plugin reads the data directory
    # from disk, and this makes the documented guarantee true.
    data_dir = resolved_data_dir().resolve()
    command.extend(["--ro-bind", "/", "/"])
    # A missing mount point cannot be created on the read-only root inside the
    # sandbox (`bwrap: Can't create file /media: Read-only file system`), so
    # mask only directories that exist on this host.
    for masked in ("/home", "/tmp", "/run", "/mnt", "/media"):
        if Path(masked).is_dir():
            command.extend(["--tmpfs", masked])
    command.extend(["--proc", "/proc", "--dev", "/dev"])
    # Only add the mask when the directory is not already covered by one of the
    # tmpfs entries above; a redundant --tmpfs would needlessly hide it twice.
    if _needs_data_dir_mask(data_dir.as_posix()) and data_dir.is_dir():
        command.extend(["--tmpfs", data_dir.as_posix()])
    # A Python interpreter below a masked path (pyenv under /home, a venv in
    # /tmp) disappears inside the sandbox: every bind after the tmpfs mounts it
    # again. Bind both the resolved executable directory and sys.prefix /
    # sys.base_prefix when under a masked prefix, and execute the resolved path
    # so a venv symlink under /home still launches cleanly (PC-62 / NEW-PC-06).
    resolved_executable = Path(sys.executable).resolve()
    interpreter_binds: list[Path] = []
    for candidate in (resolved_executable.parent, Path(sys.base_prefix).resolve(), Path(sys.prefix).resolve()):
        if not candidate.is_dir():
            continue
        posix = candidate.as_posix()
        if not _needs_data_dir_mask(posix) and posix != data_dir.as_posix() and data_dir not in candidate.parents:
            if candidate not in interpreter_binds:
                interpreter_binds.append(candidate)
    for bind_dir in interpreter_binds:
        command.extend(["--ro-bind", bind_dir.as_posix(), bind_dir.as_posix()])
    command.extend([
        "--dir", "/opt/openbox",
        "--dir", "/opt/openbox/plugin",
        "--dir", "/opt/openbox/runner",
        "--ro-bind", str(package_root), "/opt/openbox/plugin",
        "--ro-bind", str(RUNNER_V2.parent), "/opt/openbox/runner",
    ])
    # A data directory inside the application tree is re-exposed by the runner
    # bind above. Hide that subtree after the bind. If the data directory is
    # the tree itself, bind the runner file back so the process can start
    # without seeing library.json or settings.json.
    runner_parent = RUNNER_V2.parent.resolve()
    try:
        data_relative = data_dir.relative_to(runner_parent)
    except ValueError:
        data_relative = None
    if data_relative is not None:
        command.extend(["--tmpfs", str(Path("/opt/openbox/runner") / data_relative)])
        try:
            RUNNER_V2.resolve().relative_to(data_dir)
        except ValueError:
            pass
        else:
            command.extend([
                "--ro-bind",
                str(RUNNER_V2),
                f"/opt/openbox/runner/{runner_name}",
            ])
    command.extend([
        "--chdir", "/tmp",
        resolved_executable.as_posix(),
        "-B",
        f"/opt/openbox/runner/{runner_name}",
        f"/opt/openbox/plugin/{relative_entry}",
    ])
    return command


def _sandbox_available():
    """Check whether this host can create the namespaces bubblewrap needs."""
    command = shutil.which("bwrap")
    if not command:
        return False
    # Mirror the real mount masks and resolved interpreter binds so the probe
    # matches what `_sandboxed_command` actually executes (NEW-PC-06).
    data_dir = resolved_data_dir().resolve()
    resolved_executable = Path(sys.executable).resolve()
    probe_cmd = [command, "--die-with-parent", "--new-session", "--unshare-all", "--ro-bind", "/", "/"]
    for masked in ("/home", "/tmp", "/run", "/mnt", "/media"):
        if Path(masked).is_dir():
            probe_cmd.extend(["--tmpfs", masked])
    if _needs_data_dir_mask(data_dir.as_posix()) and data_dir.is_dir():
        probe_cmd.extend(["--tmpfs", data_dir.as_posix()])
    seen: set[Path] = set()
    for candidate in (resolved_executable.parent, Path(sys.base_prefix).resolve(), Path(sys.prefix).resolve()):
        if not candidate.is_dir() or candidate in seen:
            continue
        posix = candidate.as_posix()
        if not _needs_data_dir_mask(posix) and posix != data_dir.as_posix() and data_dir not in candidate.parents:
            seen.add(candidate)
            probe_cmd.extend(["--ro-bind", posix, posix])
    probe_cmd.extend([resolved_executable.as_posix(), "-c", ""])
    probe = subprocess.run(
        probe_cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
        check=False,
    )
    return probe.returncode == 0


def _plugin_command(package_root, entry, hook, *, trusted=False, share_net=False, api_version=2):
    _require_api_version(api_version)
    runner = RUNNER_V2
    tail = [str(entry)]
    if os.environ.get(UNSANDBOXED_PLUGINS_ENV) == "1":
        LOGGER.warning(
            "Running plugin %s without an OS sandbox because %s=1",
            package_root.name,
            UNSANDBOXED_PLUGINS_ENV,
        )
        return [sys.executable, "-B", str(runner), *tail]
    command = _sandboxed_command(package_root, entry, hook, share_net=share_net, api_version=api_version)
    if command and _sandbox_available():
        return command
    if trusted:
        # Sandbox unavailable (e.g. Windows) but the user explicitly trusted
        # this exact package checksum: run unsandboxed, loudly.
        LOGGER.warning(
            "Running plugin %s without an OS sandbox: user-trusted package",
            package_root.name,
        )
        return [sys.executable, "-B", str(runner), *tail]
    LOGGER.warning(
        "Skipping plugin %s because bubblewrap is unavailable; trust it in the Plugins manager to run it unsandboxed",
        package_root.name,
    )
    return None


def state_file(directory):
    return Path(directory) / "plugins-state.json"


# Every plugin-state mutation is a read-modify-write of one JSON document, so a
# concurrent writer (another request thread, or a second OpenBox process) made
# one of the two changes disappear. The lock file is separate from the state
# file so the atomic replace below never invalidates the held lock.
_PLUGIN_STATE_LOCK = threading.RLock()


@contextlib.contextmanager
def _plugin_state_lock(directory):
    """Serialise a plugin-state read-modify-write across threads and processes."""
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    with _PLUGIN_STATE_LOCK:
        with file_lock(root / ".plugins-state.lock"):
            yield


def load_plugin_state(directory):
    try:
        data = json.loads(state_file(directory).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_plugin_state(directory, state):
    path = state_file(directory)
    atomic_write_text(path, json.dumps(state, indent=2) + "\n")


# ---------------------------------------------------------------------------
# Plugins 2.0: trust (F1a), permissions (F1b), settings (F1c)
# ---------------------------------------------------------------------------

def _clean_permissions(raw):
    """Validate the manifest ``permissions`` declaration (whitelist)."""
    if raw in (None, []):
        return []
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError("Plugin permissions must be a list of strings.")
    unknown = [item for item in raw if item not in PERMISSIONS]
    if unknown:
        raise ValueError(f"Plugin requests unknown permissions: {', '.join(sorted(unknown))}.")
    return sorted(set(raw))


SETTING_TYPES = ("string", "number", "integer", "boolean")


def _clean_settings_schema(raw):
    """Validate the manifest ``settings`` JSON-Schema subset (structural)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("Plugin settings must be a JSON Schema object.")
    if raw.get("type", "object") != "object":
        raise ValueError("Plugin settings schema must be an object schema.")
    properties = raw.get("properties", {})
    if not isinstance(properties, dict):
        raise ValueError("Plugin settings schema properties must be an object.")
    for name, field in properties.items():
        if not isinstance(field, dict):
            raise ValueError(f"Plugin setting {name!r} must be an object.")
        field_type = field.get("type", "string")
        if field_type not in SETTING_TYPES:
            raise ValueError(f"Plugin setting {name!r} has unsupported type {field_type!r}.")
        enum = field.get("enum")
        if enum is not None and (not isinstance(enum, list) or not enum):
            raise ValueError(f"Plugin setting {name!r} enum must be a non-empty list.")
        # Coerce the constraints once, here. ``int(field["minLength"])`` at
        # validation time raised TypeError/ValueError for a schema that spelled
        # a bound as text or an object, so a settings save crashed the caller
        # instead of reporting a bad schema.
        for key in ("minLength", "maxLength"):
            if key in field:
                field[key] = _schema_length(name, key, field[key])
        for key in ("minimum", "maximum"):
            if key in field:
                field[key] = _schema_bound(name, key, field[key])
    required = raw.get("required", [])
    if (
        not isinstance(required, list)
        or not all(isinstance(name, str) for name in required)
        or any(name not in properties for name in required)
    ):
        raise ValueError("Plugin settings schema has an invalid required list.")
    return {"type": "object", "properties": properties, "required": list(required)}


def _clean_messages(raw):
    """Validate the optional localized notification table."""
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > MAX_MESSAGE_KEYS:
        raise ValueError(f"Plugin messages must be an object with at most {MAX_MESSAGE_KEYS} keys.")
    messages = {}
    for key, translations in raw.items():
        if not isinstance(key, str) or not MESSAGE_KEY.fullmatch(key):
            raise ValueError(f"Plugin message key {key!r} is invalid.")
        if not isinstance(translations, dict):
            raise ValueError(f"Plugin message {key!r} must map locales to text.")
        clean = {}
        for locale, text in translations.items():
            if locale not in MESSAGE_LOCALES:
                # Forward compatible: a future locale is dropped, not fatal.
                continue
            if not isinstance(text, str):
                raise ValueError(f"Plugin message {key!r} has a non-text {locale!r} translation.")
            clean[locale] = text[:MAX_MESSAGE_TEXT]
        messages[key] = clean
    return messages


def _clean_optional_text(raw, label, maximum):
    if raw in (None, ""):
        return ""
    if not isinstance(raw, str):
        raise ValueError(f"Plugin {label} must be text.")
    return raw.strip()[:maximum]


def _clean_homepage(raw):
    if raw in (None, ""):
        return ""
    if not isinstance(raw, str):
        raise ValueError("Plugin homepage must be a URL.")
    value = raw.strip()
    parts = urlsplit(value)
    if len(value) > 300 or parts.scheme != "https" or not parts.netloc:
        raise ValueError("Plugin homepage must be an HTTPS URL of at most 300 characters.")
    return value


def _clean_capability_identity(name, value):
    if not isinstance(value, dict):
        raise ValueError(f"Plugin capability {name} must be an object.")
    capability_id = value.get("id")
    capability_name = value.get("name")
    if not isinstance(capability_id, str) or not CAPABILITY_ID.fullmatch(capability_id):
        raise ValueError(f"Plugin capability {name} needs a valid id.")
    if not isinstance(capability_name, str) or not capability_name.strip():
        raise ValueError(f"Plugin capability {name} needs a name.")
    return capability_id, capability_name.strip()[:MAX_CAPABILITY_NAME]


def _clean_media_kinds(raw, name):
    if raw is None:
        return ["cover", "background"]
    if not isinstance(raw, list) or len(raw) > MAX_CAPABILITY_MEDIA_KINDS:
        raise ValueError(f"Plugin capability {name} media_kinds must be a bounded list.")
    allowed = _capability_media_kinds()
    kinds = []
    for kind in raw:
        if not isinstance(kind, str) or kind not in allowed:
            raise ValueError(f"Plugin capability {name} declares an unknown media kind.")
        if kind not in kinds:
            kinds.append(kind)
    return kinds


def _clean_emulator_capabilities(raw):
    if not isinstance(raw, list) or len(raw) > MAX_EMULATOR_CAPABILITIES:
        raise ValueError("Plugin emulator_settings must be a list of at most 8 emulators.")
    emulators = []
    seen = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("Plugin emulator_settings entries must be objects.")
        emulator_id = entry.get("emulator_id")
        if not isinstance(emulator_id, str) or not EMULATOR_CAPABILITY_ID.fullmatch(emulator_id):
            raise ValueError("Plugin emulator_settings needs a valid emulator_id.")
        if emulator_id in seen:
            raise ValueError("Plugin emulator_settings ids must be unique.")
        seen.add(emulator_id)
        label = entry.get("label")
        if label in (None, ""):
            label = emulator_id
        if not isinstance(label, str):
            raise ValueError("Plugin emulator_settings label must be text.")
        schema = _clean_settings_schema(entry.get("schema"))
        if schema is None:
            raise ValueError("Plugin emulator_settings requires a settings schema.")
        scopes_raw = entry.get("scopes", ["global", "platform"])
        if (
            not isinstance(scopes_raw, list)
            or not all(isinstance(scope, str) for scope in scopes_raw)
            or not set(scopes_raw) <= {"global", "platform"}
        ):
            # The set() call raised TypeError for an unhashable entry.
            raise ValueError("Plugin emulator_settings scopes must be global and/or platform.")
        scopes = [scope for scope in ("global", "platform") if scope in scopes_raw]
        if not scopes:
            raise ValueError("Plugin emulator_settings needs at least one scope.")
        emulators.append({
            "emulator_id": emulator_id,
            "label": label.strip()[:MAX_CAPABILITY_NAME],
            "schema": schema,
            "scopes": scopes,
        })
    return emulators


def _clean_capabilities(raw, plugin_id, hooks=None):
    """Validate the additive capability declarations.

    A capability is only accepted when the plugin also declares its hook, so
    a capability can never widen what the host is willing to invoke. When
    ``hooks`` is omitted every capability hook is treated as declared (used
    by callers that validate shape only).
    """
    if raw in (None, {}):
        return {}
    if not isinstance(raw, dict):
        raise ValueError("Plugin capabilities must be an object.")
    hooks = set(CAPABILITY_HOOK_NAMES if hooks is None else hooks)
    capabilities = {}
    seen_ids = set()
    for name, hook in CAPABILITY_HOOKS.items():
        if name not in raw:
            continue
        if hook not in hooks:
            raise ValueError(f"Plugin capability {name} requires the {hook} hook.")
        value = raw[name]
        if name == "emulator_settings":
            capabilities[name] = _clean_emulator_capabilities(value)
            continue
        capability_id, capability_name = _clean_capability_identity(name, value)
        if capability_id in seen_ids:
            raise ValueError(f"Plugin capability id {capability_id!r} is duplicated in {plugin_id}.")
        seen_ids.add(capability_id)
        capability = {"id": capability_id, "name": capability_name}
        if name in ("storefront", "metadata"):
            platform = value.get("platform", "")
            if platform not in (None, "") and not isinstance(platform, str):
                raise ValueError(f"Plugin {name} platform must be text.")
            capability["platform"] = str(platform or "").strip()[:MAX_CAPABILITY_PLATFORM]
        elif name == "media":
            capability["media_kinds"] = _clean_media_kinds(value.get("media_kinds"), name)
        capabilities[name] = capability
    return capabilities


def _schema_length(name, key, raw):
    """A non-negative integer schema length, or ValueError for a bad one."""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ValueError(f"Plugin setting {name!r} {key} must be a non-negative whole number.")
    return raw


def _schema_bound(name, key, raw):
    """A finite numeric schema bound, or ValueError for a bad one."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
        raise ValueError(f"Plugin setting {name!r} {key} must be a number.")
    return raw


def _check_setting_value(name, field, value):
    """Type/range-check one setting value; return the cleaned value."""
    field_type = field.get("type", "string")
    if field_type == "string":
        if not isinstance(value, str):
            raise ValueError(f"Setting {name!r} must be a string.")
        if "minLength" in field and len(value) < _schema_length(name, "minLength", field["minLength"]):
            raise ValueError(f"Setting {name!r} is too short.")
        if "maxLength" in field and len(value) > _schema_length(name, "maxLength", field["maxLength"]):
            raise ValueError(f"Setting {name!r} is too long.")
        return value
    if field_type == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"Setting {name!r} must be true or false.")
        return value
    if field_type == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"Setting {name!r} must be a whole number.")
        number = value
    elif field_type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            # NaN/Infinity compared false against every bound, so they were
            # stored and later serialized into plugins-state.json.
            raise ValueError(f"Setting {name!r} must be a number.")
        number = value
    else:  # pragma: no cover - guarded by _clean_settings_schema
        raise ValueError(f"Setting {name!r} has unsupported type {field_type!r}.")
    if "minimum" in field and number < _schema_bound(name, "minimum", field["minimum"]):
        raise ValueError(f"Setting {name!r} is below the minimum.")
    if "maximum" in field and number > _schema_bound(name, "maximum", field["maximum"]):
        raise ValueError(f"Setting {name!r} is above the maximum.")
    return number


def validate_plugin_settings(schema, values, *, allow_missing_required=False):
    """Hand-rolled validator for the settings JSON-Schema subset.

    Applies defaults, rejects unknown keys, and returns cleaned values.
    The runtime is dependency-free, so this stays stdlib-only by design.
    """
    schema = schema or {}
    properties = schema.get("properties", {})
    if not isinstance(values, dict):
        raise ValueError("Plugin settings must be an object.")
    unknown = sorted(name for name in values if name not in properties)
    if unknown:
        raise ValueError(f"Unknown plugin settings: {', '.join(unknown)}.")
    cleaned = {}
    for name, field in properties.items():
        if name in values:
            value = values[name]
        elif "default" in field:
            value = field["default"]
        elif name in schema.get("required", []):
            if allow_missing_required:
                continue
            raise ValueError(f"Setting {name!r} is required.")
        else:
            continue
        enum = field.get("enum")
        if enum is not None and value not in enum:
            raise ValueError(f"Setting {name!r} must be one of: {', '.join(str(item) for item in enum)}.")
        cleaned[name] = _check_setting_value(name, field, value)
    return cleaned


def _package_files(root):
    return sorted(
        (path for path in root.rglob("*") if path.is_file() and not path.is_symlink()),
        key=lambda path: path.relative_to(root).as_posix(),
    )


def _contained_plugin_dir_only(directory, plugin_id):
    """Validate containment of a plugin directory without requiring a manifest.

    Used by checksum helpers so package hashing refuses traversal, symlinks,
    reserved ids, and root escapes while still supporting minimal test fixtures.
    """
    text = str(plugin_id or "").strip()
    if (
        not text
        or text in (".", "..")
        or "/" in text
        or "\\" in text
        or "\x00" in text
        or text in RESERVED_PLUGIN_IDS
    ):
        raise ValueError("Plugin id is invalid.")
    root = Path(directory)
    candidate = root / text
    if candidate.is_symlink() or not candidate.is_dir():
        raise ValueError("Plugin is not installed.")
    resolved_root = root.resolve(strict=False)
    resolved = candidate.resolve(strict=False)
    if resolved.parent != resolved_root:
        raise ValueError("Plugin directory escapes the plugins root.")
    return resolved


def _legacy_plugin_checksum(directory, plugin_id):
    """The digest grants recorded before the framing change used: raw contents, no file framing.

    Only to tell a user that an old grant must be approved again. It never grants trust,
    because it matches a package whose bytes were moved between files.
    """
    root = _contained_plugin_dir_only(directory, plugin_id)
    digest = hashlib.sha256()
    for path in _package_files(root):
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
    return digest.hexdigest()


def _plugin_dir(directory, plugin_id):
    """Validated plugin package directory + manifest.

    Enforces a safe non-reserved id, rejects symlinked or missing packages, proves the
    directory stays inside the plugins root, and requires ``plugin.json["id"]`` to match
    the directory name, so no by-id API can act on an attacker-chosen path (PC-01/RH-06).
    """
    text = str(plugin_id or "").strip()
    if not PLUGIN_ID.fullmatch(text) or text in RESERVED_PLUGIN_IDS:
        raise ValueError("Plugin id is invalid.")
    root = Path(directory)
    candidate = root / text
    if candidate.is_symlink() or not candidate.is_dir():
        raise ValueError("Plugin is not installed.")
    resolved_root = root.resolve(strict=False)
    resolved = candidate.resolve(strict=False)
    if resolved.parent != resolved_root:
        raise ValueError("Plugin directory escapes the plugins root.")
    manifest = read_manifest(resolved)
    if str(manifest.get("id") or "") != text:
        raise ValueError("Plugin manifest id does not match its directory.")
    return resolved, manifest


def plugin_checksum(directory, plugin_id):
    """sha256 over the installed package (relative paths + contents).

    Computed at trust-prompt time for manual installs; a mismatch against the
    recorded checksum re-prompts, so updates cannot inherit old trust.
    """
    root = _contained_plugin_dir_only(directory, plugin_id)
    digest = hashlib.sha256()
    for path in _package_files(root):
        # Frame each file as path NUL + sha256(content). Hashing raw content
        # back to back left the content/next-path boundary ambiguous, so a
        # package could move bytes between a file's tail and the next file
        # name (e.g. into plugin.py) and keep the trusted checksum.
        file_digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                file_digest.update(chunk)
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
        digest.update(file_digest.digest())
    return digest.hexdigest()


def plugin_trust_status(directory, plugin_id):
    """Trust record for one plugin; trusted only when the checksum matches."""
    root = Path(directory)
    try:
        _resolved, _manifest = _plugin_dir(root, plugin_id)
        checksum = plugin_checksum(root, plugin_id)
    except (OSError, ValueError):
        return {"trusted": False, "checksum": "", "checksum_matches": False, "granted_at": "", "retrust": False}
    record = load_plugin_state(root).get("trust", {}).get(str(plugin_id))
    record = record if isinstance(record, dict) else {}
    checksum_matches = record.get("checksum") == checksum
    # A grant from before the framing change is asked for again, never inherited.
    retrust = False
    if record.get("trusted") and not checksum_matches:
        try:
            retrust = record.get("checksum") == _legacy_plugin_checksum(root, plugin_id)
        except OSError:
            retrust = False
    return {
        "trusted": bool(record.get("trusted") and checksum_matches),
        "checksum": checksum,
        "checksum_matches": bool(checksum_matches),
        "granted_at": str(record.get("granted_at") or ""),
        "retrust": bool(retrust),
    }


def set_plugin_trust(directory, plugin_id, trusted):
    """Grant or revoke unsandboxed-execution trust for one plugin.

    Grants are bound to the package checksum at grant time: any update
    changes the checksum and re-prompts. There is deliberately no
    trust-everything switch (ADR 0056).
    """
    root = Path(directory)
    resolved, manifest = _plugin_dir(root, plugin_id)
    with _plugin_state_lock(root):
        state = load_plugin_state(root)
        trust = state.setdefault("trust", {})
        if trusted:
            trust[manifest["id"]] = {
                "trusted": True,
                "checksum": plugin_checksum(root, manifest["id"]),
                "granted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        else:
            trust.pop(manifest["id"], None)
        save_plugin_state(root, state)
    return bool(trusted)


def plugin_permission_grants(directory, plugin_id):
    """Permissions the user granted *and* the installed manifest still declares.

    The grant is stored by plugin id, so before this a grant recorded for an
    earlier version kept applying after the manifest dropped the permission --
    a plugin that no longer declares ``network`` still got the host network.
    """
    root = Path(directory)
    try:
        _resolved, manifest = _plugin_dir(root, plugin_id)
    except (OSError, ValueError):
        return []
    declared = set(manifest.get("permissions") or [])
    if not declared:
        return []
    state = load_plugin_state(root)
    granted = (state.get("permissions") or {}).get(str(plugin_id), [])
    if not isinstance(granted, list):
        return []
    return sorted({item for item in granted if item in PERMISSIONS and item in declared})


def set_plugin_permissions(directory, plugin_id, permissions):
    """Record a user grant; requested permissions must be declared."""
    root = Path(directory)
    _resolved, manifest = _plugin_dir(root, plugin_id)
    wanted = {str(item) for item in (permissions or [])}
    unknown = wanted - PERMISSIONS
    if unknown:
        raise ValueError(f"Unknown permissions: {', '.join(sorted(unknown))}.")
    undeclared = wanted - set(manifest.get("permissions") or [])
    if undeclared:
        raise ValueError(f"Plugin does not declare permissions: {', '.join(sorted(undeclared))}.")
    with _plugin_state_lock(root):
        state = load_plugin_state(root)
        grants = state.setdefault("permissions", {})
        grants[manifest["id"]] = sorted(wanted)
        save_plugin_state(root, state)
    return sorted(wanted)


def plugin_settings_values(directory, manifest):
    """Stored setting values merged over schema defaults (validated)."""
    schema = manifest.get("settings") or {}
    state = load_plugin_state(Path(directory))
    stored = (state.get("settings") or {}).get(manifest["id"], {})
    if not isinstance(stored, dict):
        stored = {}
    try:
        return validate_plugin_settings(schema, stored, allow_missing_required=True)
    except ValueError:
        # A schema update that invalidates stored values falls back to
        # defaults rather than breaking the plugin.
        return validate_plugin_settings(schema, {}, allow_missing_required=True)


def get_plugin_settings(directory, plugin_id):
    """Return ``{"schema", "values"}`` for the Plugins dialog form."""
    _resolved, manifest = _plugin_dir(directory, plugin_id)
    return {
        "schema": manifest.get("settings") or {"type": "object", "properties": {}},
        "values": plugin_settings_values(directory, manifest),
    }


def set_plugin_settings(directory, plugin_id, values):
    """Validate and store per-plugin settings."""
    root = Path(directory)
    _resolved, manifest = _plugin_dir(root, plugin_id)
    cleaned = validate_plugin_settings(manifest.get("settings") or {}, values)
    with _plugin_state_lock(root):
        state = load_plugin_state(root)
        settings = state.setdefault("settings", {})
        settings[manifest["id"]] = cleaned
        save_plugin_state(root, state)
    return cleaned


def _secret_setting_names(manifest):
    schema = manifest.get("settings") or {}
    properties = schema.get("properties") if isinstance(schema, dict) else {}
    if not isinstance(properties, dict):
        return set()
    return {
        str(name) for name, field in properties.items()
        if isinstance(field, dict) and field.get("format") == "password"
    }


def plugin_settings_values_public(directory, manifest):
    """Stored settings minus password-format values (safe for hook payloads)."""
    values = plugin_settings_values(directory, manifest)
    secrets = _secret_setting_names(manifest)
    return {name: value for name, value in values.items() if name not in secrets}


def get_plugin_settings_public(directory, plugin_id):
    """Schema plus redacted values for Settings > Plugins.

    Password fields are never returned; ``secret_set`` tells the form whether
    a value already exists without disclosing it.
    """
    root = Path(directory)
    _resolved, manifest = _plugin_dir(root, plugin_id)
    secrets = _secret_setting_names(manifest)
    values = plugin_settings_values(directory, manifest)
    return {
        "schema": manifest.get("settings") or {"type": "object", "properties": {}},
        "values": {name: value for name, value in values.items() if name not in secrets},
        "secret_set": {name: bool(values.get(name)) for name in sorted(secrets)},
    }


def _plugin_store_path(directory, folder, plugin_id):
    plugin_id = str(plugin_id)
    if not PLUGIN_ID.fullmatch(plugin_id):
        raise ValueError("Plugin id is invalid.")
    return Path(directory) / folder / f"{plugin_id}.json"


def _read_json_store(path, maximum):
    try:
        if path.stat().st_size > maximum:
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_store(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    atomic_write_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n", mode=0o600)


def _json_depth(value):
    """Depth of a JSON value; raises ValueError for non-JSON data."""
    if value is None or isinstance(value, (bool, int, float, str)):
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            raise ValueError("Plugin data must be finite JSON.")
        return 0
    if isinstance(value, list):
        return 1 + max((_json_depth(item) for item in value), default=0)
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or not key or len(key) > MAX_PLUGIN_DATA_KEY:
                raise ValueError("Plugin data keys must be short strings.")
            _json_depth(item)
        return 1 + max((_json_depth(item) for item in value.values()), default=0)
    raise ValueError("Plugin data must be JSON serializable.")


def plugin_data_values(directory, plugin_id):
    """The plugin's bounded data bag (``{}`` when absent or malformed)."""
    try:
        path = _plugin_store_path(directory, "data", plugin_id)
    except ValueError:
        return {}
    data = _read_json_store(path, MAX_PLUGIN_DATA)
    try:
        if data and _json_depth(data) > MAX_PLUGIN_DATA_DEPTH:
            return {}
    except ValueError:
        return {}
    return data


def set_plugin_data(directory, plugin_id, patch):
    """Shallow-merge a validated patch into the plugin data bag.

    The whole merged bag must stay under 1 MiB and four levels deep; a patch
    that breaks either bound raises ``ValueError`` and writes nothing.
    """
    if not isinstance(patch, dict):
        raise ValueError("Plugin data must be an object.")
    cleaned = {}
    for key, value in patch.items():
        if not isinstance(key, str) or not key or len(key) > MAX_PLUGIN_DATA_KEY:
            raise ValueError("Plugin data keys must be short strings.")
        _json_depth(value)
        cleaned[key] = value
    path = _plugin_store_path(directory, "data", plugin_id)
    with _plugin_state_lock(Path(directory)):
        # Read inside the lock: a concurrent merge against the same bag would
        # otherwise drop one writer's keys.
        merged = {**plugin_data_values(directory, plugin_id), **cleaned}
        if _json_depth(merged) > MAX_PLUGIN_DATA_DEPTH:
            raise ValueError("Plugin data is nested too deeply.")
        encoded = json.dumps(merged, sort_keys=True)
        if len(encoded.encode("utf-8")) > MAX_PLUGIN_DATA:
            raise ValueError("Plugin data exceeds the 1 MiB limit.")
        _write_json_store(path, merged)
    return merged


def plugin_credentials_values(directory, plugin_id):
    """Credential values for a capability hook (plain object, 0600 file)."""
    try:
        path = _plugin_store_path(directory, "credentials", plugin_id)
    except ValueError:
        return {}
    raw = _read_json_store(path, MAX_PLUGIN_DATA)
    values = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key or len(key) > MAX_PLUGIN_DATA_KEY:
            continue
        if isinstance(value, str) and len(value) <= MAX_CREDENTIAL_VALUE:
            values[key] = value
    return values


def set_plugin_credentials(directory, plugin_id, values, *, clear=None):
    """Merge credential values; an empty string or a clear entry deletes.

    Returns the stored key names (never the values).
    """
    if values is None:
        values = {}
    if not isinstance(values, dict):
        raise ValueError("Plugin credentials must be an object.")
    if clear is None:
        clear = []
    if not isinstance(clear, list) or any(not isinstance(item, str) for item in clear):
        raise ValueError("Plugin credential clear list must be a list of names.")
    path = _plugin_store_path(directory, "credentials", plugin_id)
    with _plugin_state_lock(Path(directory)):
        # The merge reads the stored bag and writes it back; doing that outside
        # a lock dropped whichever set of credentials was written second.
        return _merge_plugin_credentials(directory, plugin_id, values, clear, path)


def _merge_plugin_credentials(directory, plugin_id, values, clear, path):
    """The locked half of :func:`set_plugin_credentials`."""
    existing = plugin_credentials_values(directory, plugin_id)
    for key, value in values.items():
        if not isinstance(key, str) or not key or len(key) > MAX_PLUGIN_DATA_KEY:
            raise ValueError("Plugin credential names must be short strings.")
        if value in ("", None):
            existing.pop(key, None)
            continue
        if not isinstance(value, str) or len(value) > MAX_CREDENTIAL_VALUE:
            raise ValueError("Plugin credential values must be strings of at most 4096 characters.")
        existing[key] = value
    for key in clear:
        existing.pop(key, None)
    if len(existing) > MAX_CREDENTIAL_KEYS:
        raise ValueError("Plugins may store at most 128 credentials.")
    if existing:
        _write_json_store(path, existing)
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    return sorted(existing)


def plugin_credentials_summary(directory, plugin_id):
    """Key names and presence flags for the UI; values are never returned."""
    values = plugin_credentials_values(directory, plugin_id)
    return {"keys": sorted(values), "set": {key: True for key in sorted(values)}}


def _resolve_hook_timeout(hook, timeout):
    if timeout is not None:
        return timeout
    return HOOK_TIMEOUTS.get(hook, HOOK_TIMEOUTS["default"])


def _hook_payload(root, manifest, hook, payload):
    """Inject host data/credentials/settings into a hook payload."""
    if not isinstance(payload, dict):
        return payload
    body = dict(payload)
    body["plugin_data"] = plugin_data_values(root, manifest["id"])
    capability = hook in PRIVILEGED_HOOK_NAMES
    explicit = body.get("settings")
    if manifest.get("settings") or isinstance(explicit, dict):
        values = plugin_settings_values_public(root, manifest) if capability else plugin_settings_values(root, manifest)
        # Password-format settings are credentials; legacy hooks never see them.
        secrets = set() if capability else _secret_setting_names(manifest)
        values = {key: value for key, value in values.items() if key not in secrets}
        if isinstance(explicit, dict):
            # A caller-supplied override (the storefront `settings` argument) used
            # to be replaced by the stored defaults, so the hook never saw it.
            for key, value in explicit.items():
                if key in secrets:
                    continue
                values[key] = value
        body["settings"] = values
    if capability:
        body["credentials"] = plugin_credentials_values(root, manifest["id"])
    return body


def resolve_plugin_notification(manifest, notification, *, locale="en"):
    """Resolve a hook notification to ``{level, message}``.

    Keys are looked up in the manifest message table for the active locale,
    then English, then the key itself. Formatting failures fall back to the
    raw template rather than dropping the notification.
    """
    if isinstance(notification, str):
        notification = {"message": notification}
    if not isinstance(notification, dict):
        raise ValueError("Plugin notification must be an object.")
    level = notification.get("level", "info")
    if level not in NOTIFICATION_LEVELS:
        level = "info"
    key = notification.get("key")
    params = notification.get("params")
    if not isinstance(params, dict):
        params = {}
    message = ""
    if key not in (None, ""):
        messages = manifest.get("messages") or {}
        translations = messages.get(str(key)) if isinstance(messages, dict) else None
        if isinstance(translations, dict):
            template = translations.get(locale) or translations.get("en")
        else:
            template = None
        if template is None:
            template = str(key)[:MAX_MESSAGE_TEXT]
        safe_params = {
            str(name)[:64]: str(value)[:200]
            for name, value in list(params.items())[:32]
        }
        # Safe literal placeholder substitution only: never pass untrusted plugin
        # templates to `str.format`, which permits `{x:9999999999}` OOM and
        # `{x.__class__}` attribute traversal (PC-34).
        message = re.sub(
            r"\{([a-zA-Z0-9_]+)\}",
            lambda m: safe_params.get(m.group(1), m.group(0)),
            str(template),
        )
    if not message:
        raw_message = notification.get("message")
        message = raw_message if isinstance(raw_message, str) else ""
    return {"level": level, "message": str(message)[:2000]}


def _active_locale():
    try:
        from openbox import load_state_readonly
        state = load_state_readonly()
        locale = state.get("settings", {}).get("locale") if isinstance(state, dict) else None
        return str(locale or "en")[:5] or "en"
    except Exception:  # state is optional for notification localization
        return "en"


def _persist_plugin_notification(plugin_id, event, resolved):
    """Store one plugin notification through the shared notification store."""
    from notifications import add_notification, dedupe_window_key
    from openbox import update_state

    def mutate(state):
        add_notification(
            state,
            kind="plugin",
            level=resolved["level"],
            title=resolved["message"][:200],
            body=resolved["message"],
            source=plugin_id,
            # Bucketed, not static: a plain "plugin:<id>:<event>" key matched
            # every future occurrence for the life of the feed, so a plugin that
            # notifies once per session only ever produced one notification.
            dedupe_key=dedupe_window_key(f"plugin:{plugin_id}:{event}"),
        )

    update_state(mutate)


def _service_state():
    try:
        from openbox import load_state_readonly
        state = load_state_readonly()
        if not isinstance(state, dict):
            return {}
        # Host services must see the same hidden/plugin-filtered games the UI
        # sees, not raw persisted rows. A capability hook can run while the
        # public payload itself is being built (discovery), so never recurse.
        try:
            from pkg.state.cache import BUILDING_PUBLIC_STATE, _filter_plugin_storefront_games
            if BUILDING_PUBLIC_STATE.get():
                from openbox import DATA
                public_games = _filter_plugin_storefront_games(state.get("games", []), Path(DATA).parent)
            else:
                from webapp_state import public_state
                public_games = public_state().get("games")
        except Exception:
            public_games = None
        if isinstance(public_games, list):
            state = dict(state)
            state["games"] = public_games
        return state
    except Exception:
        LOGGER.warning("Plugin service request could not read library state", exc_info=True)
        return {}


_SERVICE_DEPTH = threading.local()


def _execute_service_requests(requests, *, network_granted=True):
    """Run at most eight allowlisted read-only host services.

    Service execution is never re-entrant: metadata/media services can invoke other
    plugins, and letting those issue services again turns into an $8^N process bomb.
    """
    from pkg.parity.parity_plugin_services import handle_service

    if getattr(_SERVICE_DEPTH, "depth", 0) > 0:
        raise ValueError("service_requests cannot run recursively.")
    if not isinstance(requests, list) or len(requests) > 8:
        raise ValueError("service_requests must be a list of at most 8 requests.")
    state = _service_state()
    results = {}
    _SERVICE_DEPTH.depth = 1
    try:
        return _service_loop(requests, state, results, handle_service, network_granted)
    finally:
        _SERVICE_DEPTH.depth = 0


def _service_loop(requests, state, results, handle_service, network_granted):
    for request in requests:
        if not isinstance(request, dict):
            raise ValueError("Every service request must be an object.")
        request_id = request.get("id")
        action = request.get("action")
        params = request.get("params", {})
        if not isinstance(request_id, str) or not request_id or len(request_id) > 64:
            raise ValueError("Service requests need a short id.")
        if request_id in results:
            raise ValueError("Service request ids must be unique.")
        if not isinstance(action, str) or not action:
            raise ValueError("Service requests need an action.")
        if not isinstance(params, dict):
            raise ValueError("Service request params must be an object.")
        try:
            results[request_id] = handle_service(
                action, params, state, network_granted=network_granted
            )
        except Exception as error:
            # A failing optional service is reported for that request; the
            # hook still gets its single second invocation.
            LOGGER.warning("Plugin service %s failed: %s", action, error)
            results[request_id] = {"error": str(error)[:500] or "Service failed."}
    return results


def _finalize_hook_result(root, manifest, candidate):
    """Merge plugin data and strip forbidden result channels."""
    if "credentials" in candidate:
        candidate.pop("credentials", None)
        LOGGER.warning(
            "Plugin %s returned credentials; hooks cannot write the credential store",
            manifest["id"],
        )
    if "data" in candidate:
        data = candidate.get("data")
        if isinstance(data, dict):
            try:
                set_plugin_data(root, manifest["id"], data)
            except (ValueError, OSError) as error:
                LOGGER.warning("Plugin %s data was rejected: %s", manifest["id"], error)
        else:
            LOGGER.warning("Plugin %s returned non-object data; ignored", manifest["id"])
    return candidate


def emit_plugin_event(directory, event, payload=None):
    """Best-effort fan-out of a lifecycle event to ``events``-hook plugins.

    Never raises: a failing event path must not break the operation that
    emitted it (imports, session bookkeeping, shutdown). Notifications
    returned by event hooks are resolved through the manifest message table
    and stored in the shared notification center.
    """
    if os.environ.get("OPENBOX_SAFE_MODE"):
        return
    try:
        body = {"event": event}
        if isinstance(payload, dict):
            body.update(payload)
        results = run_plugin_hooks(Path(directory), "events", body)
        if not results:
            return
        root = Path(directory)
        locale = _active_locale()
        manifests = {}
        for plugin_id, candidate, error in results:
            if error:
                LOGGER.warning("Plugin %s failed for event %s: %s", plugin_id, event, error)
                continue
            if not isinstance(candidate, dict):
                continue
            notification = candidate.get("notification")
            if not isinstance(notification, dict):
                continue
            manifest = manifests.get(plugin_id)
            if manifest is None:
                try:
                    manifest = read_manifest(root / plugin_id)
                except ValueError:
                    continue
                manifests[plugin_id] = manifest
            try:
                resolved = resolve_plugin_notification(manifest, notification, locale=locale)
            except ValueError as resolution_error:
                LOGGER.warning("Plugin %s notification ignored: %s", plugin_id, resolution_error)
                continue
            if not resolved["message"]:
                continue
            try:
                _persist_plugin_notification(plugin_id, event, resolved)
            except Exception as store_error:
                LOGGER.warning("Plugin %s notification could not be stored: %s", plugin_id, store_error)
    except Exception:
        LOGGER.exception("Plugin lifecycle event %s failed", event)


# Fields compared for game_updated events: ids + changed field names only,
# never full objects, so payloads stay small (the 2MB cap stands).
EVENT_TRACKED_FIELDS = ("name", "platform", "progress", "favorite", "hidden", "rating", "playtime_seconds")
MAX_EVENT_IDS = 500
MAX_EVENT_UPDATES = 100


def snapshot_library(state):
    """Snapshot game ids to tracked-field tuples for add/remove/update diffs."""
    games = state.get("games", []) if isinstance(state, dict) else []
    snapshot = {}
    for game in games:
        if not isinstance(game, dict):
            continue
        game_id = str(game.get("game_id") or "")
        if not game_id:
            continue
        snapshot[game_id] = tuple(
            game.get("playtime_seconds", 0) if field == "playtime_seconds"
            else bool(game.get(field)) if field in ("favorite", "hidden")
            else str(game.get(field) or "")
            for field in EVENT_TRACKED_FIELDS
        )
    return snapshot


def emit_library_diff(directory, before, after):
    """Diff two library snapshots and emit game_added/removed/updated."""
    if before is None or after is None:
        return
    added = [game_id for game_id in after if game_id not in before][:MAX_EVENT_IDS]
    removed = [game_id for game_id in before if game_id not in after][:MAX_EVENT_IDS]
    updated = []
    for game_id, fingerprint in after.items():
        if game_id in before and fingerprint != before[game_id]:
            changed = [
                field for field, old, new in zip(EVENT_TRACKED_FIELDS, before[game_id], fingerprint, strict=True)
                if old != new
            ]
            if changed:
                updated.append({"game_id": game_id, "changed": changed})
            if len(updated) >= MAX_EVENT_UPDATES:
                break
    if added:
        emit_plugin_event(directory, "game_added", {"game_ids": added})
    if removed:
        emit_plugin_event(directory, "game_removed", {"game_ids": removed})
    if updated:
        emit_plugin_event(directory, "game_updated", {"changes": updated})


def merge_library_source_games(games, data_parent):
    """Run ``library_source`` importer plugins and merge their games (F1d).

    Imported games get plugin-namespaced ids (``plugin:<id>:<their_id>``) and
    a ``plugin_source`` provenance field, so disabling or removing the plugin
    drops its games on the next public-state rebuild. Entries are validated
    to the canonical shape with the same cleaner the library routes use.
    """
    from handlers.library import _clean_game_fields  # lazy: handlers import webapp_state

    data_parent = Path(data_parent)
    plugins_dir = data_parent / "plugins"
    seen = {str(game.get("game_id") or "") for game in games if isinstance(game, dict)}
    merged = []
    for manifest in list_plugins(plugins_dir):
        if not manifest.get("valid") or not manifest.get("enabled"):
            continue
        if "library_source" not in manifest.get("hooks", []):
            continue
        result, error = run_plugin_hook(plugins_dir, manifest["id"], "library_source", {"api_version": PLUGIN_API_VERSION})
        if error or not isinstance(result, dict):
            if error:
                LOGGER.warning("Plugin %s library_source failed: %s", manifest["id"], error)
            continue
        entries = result.get("games")
        if not isinstance(entries, list):
            LOGGER.warning("Plugin %s library_source must return {games: [...]}.", manifest["id"])
            continue
        for entry in entries[:MAX_LIBRARY_ENTRIES]:
            if not isinstance(entry, dict):
                continue
            try:
                game = _clean_game_fields(entry)
                if game.get("launch"):
                    from pkg.parity.parity_plugin_storefront import _clean_launch
                    game["launch"] = _clean_launch(game["launch"])
            except (ValueError, TypeError, AttributeError) as validation_error:
                LOGGER.warning("Plugin %s library_source entry rejected: %s", manifest["id"], validation_error)
                continue
            their_id = str(entry.get("id") or entry.get("game_id") or game.get("name") or "")[:96]
            namespaced = f"plugin:{manifest['id']}:{their_id}"[:160]
            if not their_id or namespaced in seen:
                continue
            seen.add(namespaced)
            game["game_id"] = namespaced
            game["plugin_source"] = manifest["id"]
            game["plugin_source_name"] = manifest.get("name") or manifest["id"]
            merged.append(game)
    base = len(games)
    for offset, game in enumerate(merged):
        game["id"] = base + offset
    return games + merged


_VERSION_CORE_RE = re.compile(r"^(\d+(?:\.\d+)*)")


def _version_tuple(value):
    """Numeric core of a version, for ``min_openbox`` comparisons.

    Only the leading dotted numbers count. Reading every digit group folded the
    pre-release number into the tuple -- ``"3.2-rc1"`` became ``(3, 2, 1)``,
    which outranked the ``3.2.0`` release this build is and refused a plugin
    that only asks for the 3.2 release candidate. Semver orders ``3.2-rc1``
    below ``3.2.0``, so the suffix never contributes to the numeric core.
    """
    match = _VERSION_CORE_RE.match(str(value or "").strip())
    if match is None:
        return (0,)
    return tuple(int(part) for part in match.group(1).split(".")[:3]) or (0,)


def _clean_min_openbox(raw, api_version):
    """The oldest OpenBox that serves this plugin (ADR 0092). A v2 manifest only."""
    if raw in (None, ""):
        return ""
    if api_version < 2:
        raise ValueError("min_openbox needs plugin api_version 2.")
    text = str(raw).strip()
    if not re.fullmatch(r"\d+(\.\d+){0,2}([-+][0-9A-Za-z.-]+)?", text):
        raise ValueError("Plugin min_openbox must be a version number.")
    try:
        from updates import VERSION
    except Exception:
        return text
    if _version_tuple(text) > _version_tuple(VERSION):
        raise ValueError(f"Plugin needs OpenBox {text} or newer; this build is {VERSION}.")
    return text


def _clean_subscriptions(raw, api_version):
    """The events a v2 plugin subscribes to (ADR 0092)."""
    if raw in (None, []):
        return []
    if api_version < 2:
        raise ValueError("subscriptions need plugin api_version 2.")
    if not isinstance(raw, list) or len(raw) > 8:
        raise ValueError("Plugin subscriptions must be a list of at most 8 names.")
    names = []
    for item in raw:
        name = str(item).strip()
        if name not in SUBSCRIPTIONS:
            raise ValueError(f"Plugin subscribes to an unknown event: {name}")
        if name not in names:
            names.append(name)
    return names


def read_manifest(path):
    try:
        manifest = json.loads((path / "plugin.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError("Plugin package needs a valid plugin.json.") from error
    # A JSON array/string/null plugin.json used to reach ``manifest.get`` and
    # raise AttributeError, which list_plugins does not catch: one broken
    # package broke the whole Plugins listing.
    if not isinstance(manifest, dict):
        raise ValueError("Plugin package needs a valid plugin.json.")
    plugin_id = str(manifest.get("id", ""))
    entry = str(manifest.get("entry", "plugin.py"))
    hooks = manifest.get("hooks", [])
    if not PLUGIN_ID.fullmatch(plugin_id) or plugin_id in RESERVED_PLUGIN_IDS or not manifest.get("name") or not manifest.get("version"):
        raise ValueError("Plugin id, name, and version are required.")
    if not isinstance(hooks, list) or not all(isinstance(hook, str) for hook in hooks):
        # ``set(hooks)`` raised TypeError for an unhashable entry (a nested
        # object), escaping every caller that only expects ValueError.
        raise ValueError("Plugin declares an unsupported hook.")
    if not set(hooks) <= HOOKS:
        raise ValueError("Plugin declares an unsupported hook.")
    if "api_version" not in manifest:
        raise PluginApiRetired(PLUGIN_API_RETIRED_MESSAGE)
    api_version = manifest.get("api_version")
    if isinstance(api_version, bool) or not isinstance(api_version, int) or api_version < 1:
        raise ValueError("Plugin api_version must be a positive integer.")
    if api_version == 1:
        raise PluginApiRetired(PLUGIN_API_RETIRED_MESSAGE)
    if api_version not in PLUGIN_API_VERSIONS:
        supported = ", ".join(f"v{version}" for version in PLUGIN_API_VERSIONS)
        raise ValueError(f"Plugin requires API v{api_version}; this build supports {supported}.")
    entry_path = (path / entry).resolve()
    if path.resolve() not in entry_path.parents or not entry_path.is_file() or entry_path.suffix != ".py":
        raise ValueError("Plugin entry must be a Python file inside the package.")
    commands = _clean_commands(manifest.get("commands"), plugin_id)
    permissions = _clean_permissions(manifest.get("permissions"))
    settings = _clean_settings_schema(manifest.get("settings"))
    messages = _clean_messages(manifest.get("messages"))
    capabilities = _clean_capabilities(manifest.get("capabilities"), plugin_id, hooks)
    return {
        **manifest,
        "id": plugin_id,
        "entry": entry,
        "hooks": hooks,
        "api_version": api_version,
        "min_openbox": _clean_min_openbox(manifest.get("min_openbox"), api_version),
        "subscriptions": _clean_subscriptions(manifest.get("subscriptions"), api_version),
        "commands": commands,
        "permissions": permissions,
        "settings": settings,
        "capabilities": capabilities,
        "messages": messages,
        "description": _clean_optional_text(manifest.get("description"), "description", 500),
        "author": _clean_optional_text(manifest.get("author"), "author", 80),
        "homepage": _clean_homepage(manifest.get("homepage")),
    }


def list_plugins(directory):
    """List installed plugins, including malformed packages that fail validation.

    Malformed and unsandboxed plugins are surfaced with ``valid: False`` and a
    sandbox status instead of being hidden, so the manager can explain why a
    plugin cannot run.
    """
    root = Path(directory)
    disabled = set(load_plugin_state(root).get("disabled", []))
    candidates = []
    if root.is_dir():
        candidates = [
            path for path in sorted(root.iterdir())
            if not path.is_symlink() and path.is_dir() and not path.name.startswith(".") and path.name not in RESERVED_PLUGIN_IDS
        ]
    sandbox = sandbox_status() if candidates else "ready"
    plugins = []
    for path in candidates:
        try:
            manifest = read_manifest(path)
            if str(manifest.get("id") or "") != path.name:
                raise ValueError("Plugin manifest id does not match its directory.")
        except ValueError as error:
            invalid = {
                "id": path.name,
                "name": path.name,
                "version": "",
                "valid": False,
                "error": str(error),
                "enabled": False,
                "sandbox": sandbox,
                "commands": [],
                "hooks": [],
            }
            code = getattr(error, "code", None)
            if code:
                invalid["code"] = code
            plugins.append(invalid)
            continue
        trust = plugin_trust_status(root, manifest["id"])
        plugins.append({
            **manifest,
            "valid": True,
            "enabled": manifest["id"] not in disabled,
            "sandbox": sandbox,
            "checksum": trust["checksum"],
            "trusted": trust["trusted"],
            "retrust": trust["retrust"],
            "granted_permissions": plugin_permission_grants(root, manifest["id"]),
        })
    return plugins


def plugin_commands(directory, *, include_disabled=False):
    """Return palette commands declared by valid plugin manifests."""
    commands = []
    for manifest in list_plugins(directory):
        if not manifest.get("valid") or (not include_disabled and not manifest.get("enabled")):
            continue
        commands.extend(manifest.get("commands") or [])
    return commands


def run_plugin_hook(directory, plugin_id, hook, payload, *, timeout=None):
    """Run one plugin hook and return ``(result, error)``.

    ``error`` is a human-readable reason when the plugin was skipped (invalid
    plugin id, unsandboxed host, oversized payload, missing runner). The result
    is the parsed dict output or None.

    ``timeout`` defaults to ``HOOK_TIMEOUTS`` for the hook (5 s for legacy
    hooks, longer for capability hooks).
    """
    root = Path(directory)
    try:
        _resolved, manifest = _plugin_dir(root, plugin_id)
    except ValueError as error:
        return None, str(error)
    if hook not in manifest["hooks"]:
        return None, f"Plugin does not declare the {hook} hook."
    return _run_manifest_hook(root, manifest, hook, payload, timeout=timeout)


def _run_manifest_hook(root, manifest, hook, payload, *, timeout=None):
    """Invoke a hook, then run at most one service round-trip.

    Capability hooks may return ``service_requests``; the host executes them
    and re-invokes the same hook once with ``service_results``. Data and
    notifications from the first result are never merged.
    """
    candidate, error = _invoke_hook(root, manifest, hook, payload, timeout=timeout)
    if error or not isinstance(candidate, dict):
        return candidate, error
    if "service_requests" in candidate:
        if hook not in PRIVILEGED_HOOK_NAMES:
            return None, "service_requests are only available to capability hooks."
        try:
            network_granted = "network" in plugin_permission_grants(
                root, str(manifest.get("id") or "")
            )
            results = _execute_service_requests(
                candidate.get("service_requests"), network_granted=network_granted
            )
        except ValueError as service_error:
            return None, str(service_error)
        forwarded = dict(payload) if isinstance(payload, dict) else {}
        forwarded["service_results"] = results
        candidate, error = _invoke_hook(root, manifest, hook, forwarded, timeout=timeout)
        if error or not isinstance(candidate, dict):
            return candidate, error
        if "service_requests" in candidate:
            candidate.pop("service_requests", None)
            LOGGER.warning(
                "Plugin %s requested services more than once; the second round was ignored",
                manifest["id"],
            )
    return _finalize_hook_result(root, manifest, candidate), ""


def _invoke_hook(root, manifest, hook, payload, *, timeout=None):
    if manifest.get("api_version") != 2:
        return None, PLUGIN_API_RETIRED_MESSAGE
    return _invoke_hook_v2(root, manifest, hook, payload, timeout=timeout)


def _reject_json_constant(value):
    """Reject NaN/Infinity so plugin output cannot corrupt library.json."""
    raise ValueError(f"Plugin JSON may not contain {value}.")


def _parse_v2_response(output):
    """Read the JSON Lines response of one v2 hook call."""
    for line in output.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            message = json.loads(text, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError):
            return None, "Plugin returned invalid JSON."
        if not isinstance(message, dict):
            return None, "Plugin output must be a JSON object."
        kind = message.get("type")
        if kind == "error":
            return None, str(message.get("error") or "Plugin failed.")
        if kind == "cancelled":
            return None, "Plugin call was cancelled."
        if kind == "result":
            result = message.get("result")
            if not isinstance(result, dict):
                return None, "Plugin result must be an object."
            return result, ""
    return None, "Plugin returned no response."


def _run_plugin_process(command, request, *, timeout, env):
    """Run one plugin process with bounded output and a bounded wall clock.

    Both streams used to be plain ``TemporaryFile``s the child could fill
    without limit: a plugin printing in a loop filled the user's disk long
    before the host looked at the file, and the size cap was only checked
    afterwards. The size is now checked while the child runs, and the process is
    killed as soon as either stream passes the cap. The request goes through a
    temp file rather than a pipe, so a plugin that never reads stdin cannot
    block the host on a full pipe buffer.
    """
    deadline = time.monotonic() + timeout
    oversized = False
    timed_out = False
    stdout = b""
    stderr = ""
    with (
        tempfile.TemporaryFile() as stdin_file,
        tempfile.TemporaryFile() as stdout_file,
        tempfile.TemporaryFile() as stderr_file,
    ):
        stdin_file.write(request)
        stdin_file.seek(0)
        process = subprocess.Popen(
            command,
            stdin=stdin_file,
            stdout=stdout_file,
            stderr=stderr_file,
            env=env,
            start_new_session=True,
        )
        while process.poll() is None:
            if (
                os.fstat(stdout_file.fileno()).st_size > MAX_PLUGIN_OUTPUT_V2
                or os.fstat(stderr_file.fileno()).st_size > MAX_PLUGIN_OUTPUT_V2
            ):
                oversized = True
                break
            if time.monotonic() > deadline:
                timed_out = True
                break
            time.sleep(0.02)
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - kill is immediate
            process.kill()
            process.wait()
        # Re-check final sizes after exit so a plugin that writes >4 MiB and exits
        # before the 20 ms poll loop fires still trips the payload limit (NEW-PC-04).
        if (
            os.fstat(stdout_file.fileno()).st_size > MAX_PLUGIN_OUTPUT_V2
            or os.fstat(stderr_file.fileno()).st_size > MAX_PLUGIN_OUTPUT_V2
        ):
            oversized = True
        stdout_file.seek(0)
        stdout = stdout_file.read(MAX_PLUGIN_OUTPUT_V2 + 1)
        stderr_file.seek(0, 2)
        stderr_file.seek(max(0, stderr_file.tell() - 400))
        stderr = stderr_file.read().decode("utf-8", errors="replace")
        returncode = process.returncode
    if timed_out and not oversized:
        # Report the exhausted wall clock the way subprocess.run(timeout=) did,
        # so the caller's message and the tests that assert on it stay the same.
        raise subprocess.TimeoutExpired(command, timeout)
    return stdout, stderr, returncode, oversized


def _invoke_hook_v2(root, manifest, hook, payload, *, timeout=None):
    """Run a v2 hook through the JSON Lines runner (ADR 0092).

    The host sends one invoke request and reads the matching result. The hook's wall-clock
    budget still applies, so a hung plugin is killed, and the output is capped.
    """
    package_root = root / manifest["id"]
    entry = package_root / manifest["entry"]
    try:
        payload = _hook_payload(root, manifest, hook, payload)
    except (OSError, ValueError) as error:
        return None, str(error)
    injected_data = payload.get("plugin_data") if isinstance(payload, dict) else None
    request = json.dumps({"id": "1", "type": "invoke", "hook": hook, "payload": payload})
    if len(request.encode("utf-8")) > MAX_PLUGIN_PAYLOAD:
        return None, "Payload is too large for plugin execution."
    trust = plugin_trust_status(root, manifest["id"])["trusted"]
    share_net = "network" in plugin_permission_grants(root, manifest["id"])
    command = _plugin_command(package_root, entry, hook, trusted=trust, share_net=share_net, api_version=2)
    if command is None:
        return None, "bubblewrap is unavailable; trust this plugin in the Plugins manager to run it unsandboxed."
    try:
        plugin_env = _plugin_environment()
        stdout, stderr, returncode, oversized = _run_plugin_process(
            command,
            request.encode("utf-8"),
            timeout=_resolve_hook_timeout(hook, timeout),
            env=plugin_env,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return None, str(error)
    if oversized:
        return None, "Plugin output exceeded the payload limit."
    if returncode:
        return None, f"Plugin exited with status {returncode}: {stderr}"
    candidate, error = _parse_v2_response(stdout.decode("utf-8", errors="replace"))
    if error:
        return None, error
    if (
        hook not in PRIVILEGED_HOOK_NAMES
        and "plugin_data" in candidate
        and candidate.get("plugin_data") == injected_data
    ):
        candidate.pop("plugin_data", None)
    return candidate, ""


def _plugin_environment():
    plugin_env = os.environ.copy()
    # macOS honours ``DYLD_*`` exactly like Linux honours ``LD_*``, so both
    # families must go: leaving them in let a plugin inject code into every
    # process it spawned.
    strip_exact = {
        "PYTHONPATH", "PYTHONHOME",
        "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
        "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH", "DYLD_FRAMEWORK_PATH",
        "DYLD_FALLBACK_LIBRARY_PATH", "DYLD_FALLBACK_FRAMEWORK_PATH",
    }
    # Prefixes of loader variables to drop wholesale (``LD_*``/``DYLD_*`` have
    # many variants).
    strip_prefixes = ("LD_", "DYLD_")
    for key in list(plugin_env):
        upper = key.upper()
        if key in strip_exact or upper.startswith(strip_prefixes):
            plugin_env.pop(key, None)
    # Strip credentials and OpenBox-internal configuration so plugins
    # cannot read tokens, secrets, or host state out of the environment.
    sensitive = (
        "TOKEN", "PASSWORD", "SECRET", "API_KEY",
        "OPENBOX_", "RETROACHIEVEMENTS_", "EMUMOVIES_", "GITHUB_",
        "RA_", "IGDB_", "GAMEYFIN_", "SCREENSCRAPER_", "STEAMGRIDDB_",
        "STRIPE_",
    )
    upper_env = {key.upper(): key for key in plugin_env}
    for pattern in sensitive:
        for upper_key in list(upper_env):
            if pattern in upper_key:
                plugin_env.pop(upper_env.pop(upper_key), None)
    plugin_env["PYTHONNOUSERSITE"] = "1"
    return plugin_env


def install_plugin(source, directory):
    source, root = Path(source).expanduser(), Path(directory)
    if source.is_symlink() or user_symlink_component(source) is not None:
        # A symlinked source or ancestor is resolved by copytree/zipfile, so the
        # "no symlinks inside the package" check below never saw the link itself.
        raise ValueError("Plugin source may not be a symlink.")
    if not source.exists() or (not source.is_dir() and source.suffix.casefold() != ".zip"):
        raise ValueError("Plugin path must be a directory or ZIP package.")
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent) as temporary:
        staging = Path(temporary) / "package"
        if source.is_dir():
            if any(path.is_symlink() for path in source.rglob("*")):
                raise ValueError("Plugin directories may not contain symlinks.")
            shutil.copytree(source, staging)
        else:
            staging.mkdir()
            safe_zip_extract(source, staging)
        package = staging if (staging / "plugin.json").is_file() else next(
            (path for path in staging.iterdir() if path.is_dir() and (path / "plugin.json").is_file()),
            staging,
        )
        manifest = read_manifest(package)
        if manifest["id"] in RESERVED_PLUGIN_IDS:
            raise ValueError("Plugin id is reserved.")
        destination = root / manifest["id"]
        if destination.exists() and not destination.is_dir():
            raise ValueError("Plugin id collides with an OpenBox file.")
        updated = destination.exists()
        backup = None
        if updated:
            backup = root / ".backups" / f"{manifest['id']}-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}"
            backup.parent.mkdir(parents=True, exist_ok=True)
        # A unique staging directory: the old fixed name meant two concurrent
        # installs of the same package shared one tree, and the loser's cleanup
        # deleted the winner's files mid-replace.
        staging = Path(tempfile.mkdtemp(prefix=f".{manifest['id']}.installing-", dir=root))
        try:
            shutil.copytree(package, staging, dirs_exist_ok=True)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        with _plugin_state_lock(root):
            try:
                if updated:
                    destination.replace(backup)
                staging.replace(destination)
            except Exception:
                # A failed update must not leave the plugin uninstalled.
                if updated and backup and not destination.exists() and backup.exists():
                    backup.replace(destination)
                raise
            finally:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
                if backup and backup.exists() and destination.exists():
                    shutil.rmtree(backup, ignore_errors=True)
    return {**manifest, "updated":updated}


def set_plugin_enabled(directory, plugin_id, enabled):
    root = Path(directory)
    _resolved, manifest = _plugin_dir(root, plugin_id)
    with _plugin_state_lock(root):
        state = load_plugin_state(root)
        disabled = set(state.get("disabled", []))
        disabled.discard(manifest["id"]) if enabled else disabled.add(manifest["id"])
        state["disabled"] = sorted(disabled)
        save_plugin_state(root, state)
    return enabled


def remove_plugin(directory, plugin_id):
    root = Path(directory)
    resolved, manifest = _plugin_dir(root, plugin_id)
    trash = root / ".removed" / f"{manifest['id']}-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}"
    trash.parent.mkdir(parents=True, exist_ok=True)
    resolved.replace(trash)
    # Clear any disabled state so a reinstall comes back enabled, and drop
    # the plugin's trust, permission, and settings records: a reinstall must
    # re-prompt rather than inherit the previous install's approvals.
    with _plugin_state_lock(root):
        state = load_plugin_state(root)
        disabled = set(state.get("disabled", []))
        disabled.discard(manifest["id"])
        state["disabled"] = sorted(disabled)
        for section in ("trust", "permissions", "settings"):
            records = state.get(section)
            if isinstance(records, dict):
                records.pop(manifest["id"], None)
        save_plugin_state(root, state)
    for folder in ("data", "credentials"):
        try:
            _plugin_store_path(root, folder, manifest["id"]).unlink()
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            LOGGER.warning("Plugin %s %s store could not be removed: %s", manifest["id"], folder, error)
    try:
        (root.parent / "plugin-stats" / f"{manifest['id']}.json").unlink()
    except FileNotFoundError:
        pass
    except OSError as error:
        LOGGER.warning("Plugin %s stats cache could not be removed: %s", manifest["id"], error)
    return manifest["id"]


def run_plugin_hooks(directory, hook, payload, *, timeout=None):
    """Run one hook across enabled plugins, keeping per-plugin attribution.

    Returns ``[(plugin_id, candidate, error), ...]`` in manifest order. Unlike
    :func:`run_plugins` the results are not chained; callers decide what to
    merge.
    """
    root = Path(directory)
    results = []
    for manifest in list_plugins(root):
        if not manifest.get("valid") or not manifest["enabled"] or hook not in manifest["hooks"]:
            continue
        candidate, error = _run_manifest_hook(root, manifest, hook, payload, timeout=timeout)
        results.append((manifest["id"], candidate, error))
    return results


def run_plugins(directory, hook, payload):
    root = Path(directory)
    result = payload
    for manifest in list_plugins(root):
        if not manifest.get("valid") or not manifest["enabled"] or hook not in manifest["hooks"]:
            continue
        candidate, error = _run_manifest_hook(root, manifest, hook, result)
        if candidate is not None:
            result = candidate
        elif error:
            LOGGER.warning("Plugin %s failed for %s: %s", manifest["id"], hook, error)
    return result
