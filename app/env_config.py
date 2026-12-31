"""Load optional .env files for local credentials without extra dependencies."""

import os
import stat
from pathlib import Path

from pkg.platform_compat import env_file_roots, file_is_private


ENV_FILE_ENV = "OPENBOX_ENV_FILE"
MAX_ENV_FILE_BYTES = 1024 * 1024
ENV_KEYS = frozenset({
    "GITHUB_TOKEN", "GH_TOKEN", "OPENBOX_GITHUB_TOKEN",
    "IGDB_CLIENT_ID", "IGDB_CLIENT_SECRET",
    "RETROACHIEVEMENTS_USERNAME", "RA_USERNAME", "OPENBOX_RA_USERNAME",
    "RETROACHIEVEMENTS_API_KEY", "RA_API_KEY", "RETROACHIEVEMENTS_KEY",
    "OPENBOX_RA_API_KEY",
    "EMUMOVIES_USERNAME", "OPENBOX_EMUMOVIES_USERNAME",
    "EMUMOVIES_PASSWORD", "OPENBOX_EMUMOVIES_PASSWORD",
    "SCREENSCRAPER_USER", "OPENBOX_SCREENSCRAPER_USER",
    "SCREENSCRAPER_PASSWORD", "OPENBOX_SCREENSCRAPER_PASSWORD",
    "SCREENSCRAPER_DEV_ID", "OPENBOX_SCREENSCRAPER_DEV_ID",
    "SCREENSCRAPER_DEV_PASSWORD", "OPENBOX_SCREENSCRAPER_DEV_PASSWORD",
    "STEAMGRIDDB_API_KEY", "OPENBOX_STEAMGRIDDB_API_KEY",
    "STRIPE_SECRET_KEY",
    "OPENBOX_ALLOW_HTTP_WEBHOOKS", "OPENBOX_ALLOW_HTTP_GAMEYFIN",
})


def _secure_env_file(path):
    """Return whether *path* is an owner-only regular env file.

    Environment files can contain credentials and are read during startup.
    Keep discovery limited to files owned by this user and reject symlinks
    before opening them; ``load_dotenv`` repeats the checks on the opened FD
    to close the replacement race between discovery and read.
    """
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and file_is_private(info)
        and info.st_size <= MAX_ENV_FILE_BYTES
    )


def _closing_quote_index(value):
    """Return the index of the quote closing a quoted value, or ``-1``.

    A backslash escapes the following character inside double-quoted values, so
    ``PASSWORD="foo\\"bar"`` keeps the escaped quote in the value instead of
    ending the value at it.  Single-quoted values are taken literally.
    """
    quote = value[0]
    index = 1
    while index < len(value):
        char = value[index]
        if quote == '"' and char == "\\" and index + 1 < len(value):
            index += 2
            continue
        if char == quote:
            return index
        index += 1
    return -1


def _unescape_double_quoted(value):
    """Resolve ``\\"`` and ``\\\\`` escapes; keep every other backslash verbatim."""
    out = []
    index = 0
    while index < len(value):
        char = value[index]
        if char == "\\" and index + 1 < len(value):
            following = value[index + 1]
            if following in ('"', "\\"):
                out.append(following)
                index += 2
                continue
            out.append(char)
            out.append(following)
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _parse_env_line(line):
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        return None
    key, value = line.split("=", 1)
    key = key.strip()
    # Accept shell-style ``export KEY=value`` lines.
    if key.startswith("export") and key[6:7].isspace():
        key = key[6:].strip()
    value = value.strip()
    closing = _closing_quote_index(value) if value[:1] in ("'", '"') else -1
    if closing != -1:
        # A quoted value is taken up to its matching closing quote; anything
        # after it (such as a trailing comment) is ignored.
        raw = value[1:closing]
        value = _unescape_double_quoted(raw) if value[0] == '"' else raw
    else:
        if value[:1] in ("'", '"'):
            value = value[1:]
        # A '#' preceded by whitespace is a comment; inside an unquoted value it is preserved.
        for index, char in enumerate(value):
            if char == "#" and index > 0 and value[index - 1].isspace():
                value = value[:index]
                break
        value = value.strip()
    if not key or not key.replace("_", "a").isalnum() or key[0].isdigit() or "\x00" in value:
        return None
    return key, value


def load_dotenv(path):
    path = Path(path).expanduser()
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError:
        return {}
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or not file_is_private(info)
            or info.st_size > MAX_ENV_FILE_BYTES
        ):
            os.close(descriptor)
            return {}
        with os.fdopen(descriptor, "rb") as source:
            descriptor = -1
            contents = source.read(MAX_ENV_FILE_BYTES + 1)
        if len(contents) > MAX_ENV_FILE_BYTES:
            return {}
        lines = contents.decode("utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        # Optional .env files must never abort startup; skip anything unreadable.
        if descriptor >= 0:
            os.close(descriptor)
        return {}
    values = {}
    for line in lines:
        parsed = _parse_env_line(line)
        if parsed:
            key, value = parsed
            if key not in ENV_KEYS:
                continue
            values[key] = value
            if key not in os.environ:
                os.environ[key] = value
    return values


def discover_env_files(*extra_roots):
    roots = []
    explicit = os.environ.get(ENV_FILE_ENV, "").strip()
    files = []
    if explicit:
        candidate = Path(explicit).expanduser()
        if _secure_env_file(candidate):
            files.append(candidate)
    for root in extra_roots:
        if root:
            roots.append(Path(root).expanduser())
    roots.extend(env_file_roots())
    seen = set()
    for path in files:
        seen.add(str(path))
    for root in roots:
        path = root / ".env"
        key = str(path)
        if key not in seen and _secure_env_file(path):
            seen.add(key)
            files.append(path)
    return files


_env_bootstrapped = False
# ``.env`` files whose allowlisted keys are already visible to ``os.environ``.
# Tracking individual files (instead of one global "bootstrapped" bit) keeps a
# credential lookup that ran with no data directory from suppressing a later
# ``<data_dir>/.env`` load, while still reading every file at most once.
_env_loaded_files = set()


def bootstrap_env(data_dir=None):
    global _env_bootstrapped
    for path in discover_env_files(data_dir, Path(data_dir).parent if data_dir else None):
        key = str(path)
        if key in _env_loaded_files:
            continue
        _env_loaded_files.add(key)
        load_dotenv(path)
    _env_bootstrapped = True


def ensure_env_loaded(data_dir=None):
    # A bare bootstrap (no data directory) must not suppress a later
    # ``<data_dir>/.env`` load, so any call carrying a data directory re-runs the
    # (idempotent) bootstrap; already-loaded files are skipped inside it.
    if data_dir is not None or not _env_bootstrapped:
        bootstrap_env(data_dir)


def env_value(*names):
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def retroachievements_from_env():
    ensure_env_loaded()
    username = env_value("RETROACHIEVEMENTS_USERNAME", "RA_USERNAME", "OPENBOX_RA_USERNAME")
    api_key = env_value(
        "RETROACHIEVEMENTS_API_KEY",
        "RA_API_KEY",
        "RETROACHIEVEMENTS_KEY",
        "OPENBOX_RA_API_KEY",
    )
    if username and api_key:
        return {"username": username, "api_key": api_key}
    return {}


def emumovies_from_env():
    ensure_env_loaded()
    username = env_value("EMUMOVIES_USERNAME", "OPENBOX_EMUMOVIES_USERNAME")
    password = env_value("EMUMOVIES_PASSWORD", "OPENBOX_EMUMOVIES_PASSWORD")
    if username and password:
        return {"username": username, "password": password}
    return {}


def github_token_from_env():
    ensure_env_loaded()
    return env_value("GITHUB_TOKEN", "GH_TOKEN", "OPENBOX_GITHUB_TOKEN")
