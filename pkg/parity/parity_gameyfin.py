"""Gameyfin self-hosted library client for OpenBox."""

from __future__ import annotations

import json
import base64
import binascii
import hashlib
import hmac
import os
import re
import shutil
import stat
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

from backend_io import fsync_directory, read_limited
from pkg.platform_compat import is_group_or_world_writable, owned_by_current_user, user_symlink_component

DEFAULT_PROVIDER = "org.gameyfin.plugins.download.direct.DirectDownloadPlugin$DirectDownloadProvider"
GAMEYFIN_ID_RE = re.compile(r"[0-9]{1,20}\Z")
MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024 * 1024


class GameyfinError(ValueError):
    """A Gameyfin request failed.

    ``status`` is the HTTP status when the failure came from one, so callers can
    tell "the session is closed" (401/403) from a 500, a timeout or bad JSON.
    """

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class GameyfinPasswordRequired(GameyfinError):
    """A test request changed the Gameyfin target without its own password."""


def _slug(value):
    text = re.sub(r"[^a-z0-9]+", "-", str(value or "game").casefold()).strip("-")
    return text or "game"


def validate_gameyfin_id(value):
    text = str(value or "").strip()
    if not GAMEYFIN_ID_RE.fullmatch(text):
        raise GameyfinError("Gameyfin IDs must be 1 to 20 decimal digits.")
    return str(int(text))


def _origin(url):
    parsed = urllib.parse.urlsplit(str(url))
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname:
        raise GameyfinError("Gameyfin URL must use HTTP(S) with a host.")
    if parsed.username or parsed.password:
        raise GameyfinError("Gameyfin URLs may not contain embedded credentials.")
    try:
        port = parsed.port or (443 if parsed.scheme.casefold() == "https" else 80)
    except ValueError as error:
        raise GameyfinError("Gameyfin URL has an invalid port.") from error
    return parsed.scheme.casefold(), parsed.hostname.casefold(), port


def _same_origin(base_url, candidate_url):
    try:
        return _origin(base_url) == _origin(candidate_url)
    except GameyfinError:
        return False


class _SameOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, base_url):
        super().__init__()
        self.base_url = base_url

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _same_origin(self.base_url, newurl):
            raise GameyfinError("Gameyfin redirect leaves the configured origin.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _expected_sha256(headers):
    for name in ("X-Checksum-SHA256", "X-SHA256", "Content-SHA256"):
        value = str(headers.get(name, "")).strip().casefold()
        if value:
            if not re.fullmatch(r"[0-9a-f]{64}", value):
                raise GameyfinError(f"Gameyfin returned an invalid {name} checksum.")
            return value
    digest_header = str(headers.get("Digest", "")).strip()
    for item in digest_header.split(","):
        name, separator, value = item.partition("=")
        if separator and name.strip().casefold() == "sha-256":
            try:
                decoded = base64.b64decode(value.strip(), validate=True)
            except (binascii.Error, ValueError, TypeError) as error:
                raise GameyfinError("Gameyfin returned an invalid Digest checksum.") from error
            if len(decoded) != hashlib.sha256().digest_size:
                raise GameyfinError("Gameyfin returned an invalid Digest checksum.")
            return decoded.hex()
    return ""


def _atomic_download(response, target):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    headers = getattr(response, "headers", {}) or {}
    try:
        declared = int(headers.get("Content-Length", "0"))
    except (TypeError, ValueError) as error:
        raise GameyfinError("Gameyfin returned an invalid Content-Length.") from error
    if declared < 0 or declared > MAX_DOWNLOAD_BYTES:
        raise GameyfinError("The Gameyfin download is too large.")
    expected = _expected_sha256(headers)
    digest = hashlib.sha256()
    fd, temporary_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    temporary = Path(temporary_name)
    total = 0
    try:
        with os.fdopen(fd, "wb") as output:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise GameyfinError("The Gameyfin download is too large.")
                digest.update(chunk)
                output.write(chunk)
            if declared and declared != total:
                raise GameyfinError("Gameyfin download length did not match its Content-Length.")
            output.flush()
            os.fsync(output.fileno())
        if expected and not hmac.compare_digest(digest.hexdigest(), expected):
            raise GameyfinError("Gameyfin download checksum verification failed.")
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
        os.chmod(target, 0o600)
    finally:
        temporary.unlink(missing_ok=True)


_RFC6266_EXTENDED_RE = re.compile(r"filename\*\s*=\s*(?P<value>[^;]+)", re.I)
_RFC6266_PLAIN_RE = re.compile(r'filename\s*=\s*"?(?P<value>[^";]*)"?', re.I)


def _error_detail(error):
    """Bounded text of an HTTP error body, for a message.

    ``error.read()`` pulled the whole body into memory before slicing it, and the
    slice was the only thing keeping it small.
    """
    try:
        raw = error.read(4096)
    except (OSError, ValueError):
        return ""
    if not isinstance(raw, (bytes, bytearray)):
        return ""
    return bytes(raw).decode("utf-8", errors="replace")[:400]


def _download_filename(disposition, game_id):
    """Pick a safe local filename from a ``Content-Disposition`` header.

    ``filename*`` (RFC 6266) wins over the plain ``filename``, which it was
    ignored in favour of. The decoded value is then reduced to a bare name and
    validated: ``Path("..").name`` is still ``".."``, so the old
    ``Path(filename).name`` accepted a traversal segment and only failed later,
    in ``os.replace``, after downloading up to 4 GB. Backslashes, control
    characters, separator segments and empty names all fall back instead.
    """
    fallback = f"gameyfin-{game_id}.bin"
    raw = ""
    extended = _RFC6266_EXTENDED_RE.search(disposition or "")
    if extended:
        value = extended.group("value").strip().strip('"')
        # `filename*=UTF-8''name`: charset and language are optional.
        parts = value.split("'", 2)
        if len(parts) == 3:
            value = parts[2]
        raw = urllib.parse.unquote(value)
    else:
        plain = _RFC6266_PLAIN_RE.search(disposition or "")
        if plain:
            # Decoded too: `filename="%2e%2e"` is the traversal spelling that used
            # to survive `Path(...).name` as "..".
            raw = urllib.parse.unquote(plain.group("value"))
    name = raw.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or name in {".", ".."} or len(name) > 255:
        return fallback
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in name):
        return fallback
    return name


def normalize_base_url(url):
    value = str(url or "").strip().rstrip("/")
    if not value:
        raise GameyfinError("Gameyfin URL is required.")
    if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", value):
        value = "https://" + value
    scheme, host, _port = _origin(value)
    parsed = urllib.parse.urlsplit(value)
    if parsed.query or parsed.fragment:
        # Every request is `base_url + "/path"`, so a query or fragment on the base
        # URL produced a malformed URL rather than the request the user meant.
        raise GameyfinError("Gameyfin URL may not contain a query or fragment.")
    if scheme == "http" and host not in {"127.0.0.1", "localhost", "::1"} and os.environ.get("OPENBOX_ALLOW_HTTP_GAMEYFIN") != "1":
        raise GameyfinError("Gameyfin must use HTTPS unless HTTP is explicitly allowed for this deployment.")
    return value


def _storefront_enabled(value):
    """Read a storefront config that may be a legacy boolean or an options object."""
    if isinstance(value, dict):
        return bool(value.get("enabled"))
    return bool(value)


def _auto_import_flag(value):
    """Read ``storefront_auto_import["gameyfin"]`` from any stored shape.

    The setting is written by several paths and can be ``None`` or a plain string
    on an old profile; ``.get`` on those raised ``AttributeError`` and took the
    whole settings read down with it.
    """
    if not isinstance(value, dict):
        return False
    return _storefront_enabled(value.get("gameyfin"))


def gameyfin_settings(settings):
    settings = settings or {}
    return {
        "url": str(settings.get("gameyfin_url", "")).strip(),
        "username": str(settings.get("gameyfin_username", "")).strip(),
        "password": str(settings.get("gameyfin_password", "")),
        "install_dir": str(settings.get("gameyfin_install_dir", "")).strip(),
        "provider": str(settings.get("gameyfin_provider", "")).strip() or DEFAULT_PROVIDER,
        "auto_import": _auto_import_flag(settings.get("storefront_auto_import")),
    }


def _test_origin(url):
    """Origin of a test target, tolerating a missing scheme and unusable input."""
    value = str(url or "").strip()
    if value and not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", value):
        value = "https://" + value
    try:
        return _origin(value)
    except GameyfinError:
        return None


GAMEYFIN_PASSWORD_REQUIRED_MESSAGE = (
    "Re-enter the Gameyfin password to test a different server or account."
)

# Fields a `/gameyfin/test` payload may override; anything else stays as saved.
GAMEYFIN_TEST_KEYS = (
    "gameyfin_url",
    "gameyfin_username",
    "gameyfin_password",
    "gameyfin_provider",
)


def gameyfin_test_settings(settings, payload):
    """Merge a Gameyfin test payload over the saved settings.

    The saved password is only reused while the test targets the saved origin
    and account. Testing another server requires its own password, so the
    stored one is never forwarded to a caller-supplied URL.
    """
    merged = dict(settings or {})
    supplied = dict(payload or {})
    stored_password = str(merged.get("gameyfin_password") or "")
    if stored_password and not str(supplied.get("gameyfin_password") or "").strip():
        stored_url = str(merged.get("gameyfin_url") or "").strip()
        stored_user = str(merged.get("gameyfin_username") or "").strip()
        target_url = str(supplied.get("gameyfin_url") or stored_url).strip()
        target_user = str(supplied.get("gameyfin_username") or stored_user).strip()
        stored_origin = _test_origin(stored_url)
        same_origin = stored_origin is not None and stored_origin == _test_origin(target_url)
        if not same_origin or target_user != stored_user:
            raise GameyfinPasswordRequired(GAMEYFIN_PASSWORD_REQUIRED_MESSAGE)
    for key, value in supplied.items():
        # A connection test only ever overrides the connection fields; arbitrary
        # keys used to be merged into the settings dict the client is built from.
        if key not in GAMEYFIN_TEST_KEYS:
            continue
        if key == "gameyfin_password" and not str(value or "").strip():
            continue
        merged[key] = value
    return merged


class GameyfinClient:
    def __init__(self, base_url, username="", password="", opener=None):
        self.base_url = normalize_base_url(base_url)
        self.username = username
        self.password = password
        self.jar = CookieJar()
        self.opener = opener or urllib.request.build_opener(
            _SameOriginRedirectHandler(self.base_url),
            urllib.request.HTTPCookieProcessor(self.jar),
        )
        self._logged_in = False

    def request(self, method, path, data=None, headers=None, raw=False):
        path = str(path)
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", path):
            if not _same_origin(self.base_url, path):
                raise GameyfinError("Gameyfin request leaves the configured origin.")
            url = path
        elif path.startswith("/"):
            url = f"{self.base_url}{path}"
        else:
            raise GameyfinError("Gameyfin request paths must be absolute paths.")
        body = None
        request_headers = {"User-Agent": "OpenBox/Gameyfin", "Accept": "application/json, */*"}
        if headers:
            request_headers.update(headers)
        if data is not None and not isinstance(data, (bytes, bytearray)):
            body = json.dumps(data).encode()
            request_headers.setdefault("Content-Type", "application/json")
        elif isinstance(data, (bytes, bytearray)):
            body = data
        request = urllib.request.Request(url, data=body, headers=request_headers, method=method)
        try:
            response = self.opener.open(request, timeout=60)
        except urllib.error.HTTPError as error:
            detail = _error_detail(error)
            raise GameyfinError(
                f"Gameyfin request failed ({error.code}): {detail or error.reason}", status=error.code
            ) from error
        except urllib.error.URLError as error:
            raise GameyfinError(f"Could not reach Gameyfin: {error.reason}") from error
        final_url = response.geturl() if callable(getattr(response, "geturl", None)) else url
        if not _same_origin(self.base_url, final_url):
            response.close()
            raise GameyfinError("Gameyfin response came from an unexpected origin.")
        if raw:
            # The caller owns the response: it must consume it inside a
            # ``with response:`` block before the object goes out of scope.
            return response
        with response:
            content_type = response.headers.get("Content-Type", "")
            try:
                payload = read_limited(response, 16 * 1024 * 1024)
            except ValueError as error:
                # `read_limited` reports an oversized body as ValueError, which used
                # to escape every `except GameyfinError` around the client.
                raise GameyfinError(str(error)) from error
        if "json" in content_type or payload[:1] in (b"{", b"["):
            try:
                return json.loads(payload.decode() or "null")
            except (json.JSONDecodeError, UnicodeDecodeError) as error:
                raise GameyfinError("Gameyfin returned invalid JSON.") from error
        return payload.decode(errors="replace")

    def login(self):
        if not self.username:
            self._logged_in = True
            return False
        body = urllib.parse.urlencode({
            "username": self.username,
            "password": self.password,
        }).encode()
        response = self.request(
            "POST",
            "/login",
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "text/html,application/json"},
            raw=True,
        )
        # Only the session cookie matters; the body is never read.
        response.close()
        self._logged_in = True
        return True

    def ensure_session(self):
        if not self._logged_in:
            self.login()

    def connect(self, endpoint, method, payload=None):
        self.ensure_session()
        path = f"/connect/{endpoint}/{method}"
        try:
            return self.request("POST", path, data=payload if payload is not None else {})
        except GameyfinError as error:
            # Retry once after a forced login, and only when the *session* is what
            # failed: an anonymous client has nothing to log in with, and retrying
            # a 500, a timeout or invalid JSON just repeated the failing request.
            if not self.username or error.status not in {401, 403}:
                raise
            self._logged_in = False
            self.login()
            return self.request("POST", path, data=payload if payload is not None else {})

    def list_games(self):
        result = self.connect("GameEndpoint", "getAll")
        if not isinstance(result, list):
            raise GameyfinError("Gameyfin GameEndpoint.getAll returned an unexpected payload.")
        return result

    def list_providers(self):
        try:
            result = self.connect("DownloadProviderEndpoint", "getProviders")
        except GameyfinError:
            return [{"key": DEFAULT_PROVIDER, "name": "Direct Download", "priority": 1}]
        if not isinstance(result, list):
            return [{"key": DEFAULT_PROVIDER, "name": "Direct Download", "priority": 1}]
        providers = [item for item in result if isinstance(item, dict)]
        if not providers:
            return [{"key": DEFAULT_PROVIDER, "name": "Direct Download", "priority": 1}]
        return providers

    def download_game(self, game_id, provider, destination):
        self.ensure_session()
        game_id = validate_gameyfin_id(game_id)
        provider = provider or DEFAULT_PROVIDER
        query = urllib.parse.urlencode({"provider": provider})
        url = f"{self.base_url}/download/{int(game_id)}?{query}"
        request_headers = {
            "User-Agent": "OpenBox/Gameyfin",
            "Accept": "application/octet-stream,*/*",
        }
        request = urllib.request.Request(url, headers=request_headers, method="GET")
        try:
            response = self.opener.open(request, timeout=60)
        except urllib.error.HTTPError as error:
            detail = _error_detail(error)
            raise GameyfinError(
                f"Gameyfin request failed ({error.code}): {detail or error.reason}", status=error.code
            ) from error
        except urllib.error.URLError as error:
            raise GameyfinError(f"Could not reach Gameyfin: {error.reason}") from error
        final_url = response.geturl() if callable(getattr(response, "geturl", None)) else url
        if not _same_origin(self.base_url, final_url):
            response.close()
            raise GameyfinError("Gameyfin download came from an unexpected origin.")
        filename = _download_filename(response.headers.get("Content-Disposition", ""), game_id)
        destination = Path(destination)
        destination.mkdir(parents=True, exist_ok=True)
        target = destination / filename
        with response:
            _atomic_download(response, target)
        fsync_directory(destination)
        return target


def platform_from_gameyfin(platforms):
    if not platforms:
        return "PC"
    first = platforms[0]
    if isinstance(first, dict):
        name = str(first.get("name") or first.get("displayName") or first.get("id") or "PC")
    else:
        name = str(first)
    return name.replace("_", " ").title() if name.isupper() or "_" in name else name


def _reject_symlink_components(path):
    try:
        component = user_symlink_component(path)
    except OSError as error:
        raise GameyfinError(f"Could not inspect Gameyfin path: {path}") from error
    if component is not None:
        raise GameyfinError(f"Gameyfin paths may not contain symlinks: {component}")


def _canonical_install_root(install_root):
    raw = Path(install_root).expanduser()
    if not raw.is_absolute():
        raise GameyfinError("Gameyfin install directory must be absolute.")
    _reject_symlink_components(raw)
    root = raw.resolve(strict=False)
    if root == Path("/") or root == Path(root.anchor):
        raise GameyfinError("Refusing to use the filesystem root for Gameyfin installs.")
    try:
        info = root.lstat()
    except FileNotFoundError:
        return root
    except OSError as error:
        raise GameyfinError(f"Could not inspect Gameyfin install root: {root}") from error
    if not stat.S_ISDIR(info.st_mode) or not owned_by_current_user(info) or is_group_or_world_writable(info):
        raise GameyfinError("Gameyfin install root must be an owner-controlled, non-group-writable directory.")
    return root


def _contained_install_path(root, path, *, allow_root=False):
    raw = Path(path).expanduser()
    if not raw.is_absolute():
        raise GameyfinError("Gameyfin install paths must be absolute.")
    _reject_symlink_components(raw)
    candidate = raw.resolve(strict=False)
    try:
        candidate.relative_to(root)
    except ValueError as error:
        raise GameyfinError(f"Gameyfin path escapes the configured install root: {candidate}") from error
    if not allow_root and candidate == root:
        raise GameyfinError("Refusing to use the configured install root as a game directory.")
    return candidate


def game_from_gameyfin(record, install_root, provider=""):
    if not isinstance(record, dict):
        raise GameyfinError("Gameyfin returned an invalid game record.")
    game_id = validate_gameyfin_id(record.get("id"))
    root = _canonical_install_root(install_root)
    title = str(record.get("title") or f"Gameyfin {game_id}")
    platforms = record.get("platforms") or []
    platform = platform_from_gameyfin(platforms)
    folder = _contained_install_path(root, root / f"{_slug(title)[:120].strip('-') or 'game'}-{game_id}")
    try:
        installed = folder.exists() and any(folder.iterdir()) if folder.is_dir() else folder.is_file()
    except OSError as error:
        raise GameyfinError(f"Could not inspect Gameyfin install folder: {folder}") from error
    path = str(folder)
    cover = ""
    cover_info = record.get("cover") or {}
    if isinstance(cover_info, dict) and cover_info.get("id"):
        cover = f"cover:{cover_info['id']}"
    return {
        "name": title,
        "platform": platform,
        "source": "Gameyfin",
        "collection": "Gameyfin",
        "description": str(record.get("summary") or ""),
        "developer": ", ".join(record.get("developers") or []) if isinstance(record.get("developers"), list) else "",
        "publisher": ", ".join(record.get("publishers") or []) if isinstance(record.get("publishers"), list) else "",
        "year": str(record.get("release") or "")[:4],
        "path": path,
        "launch": path if installed else "",
        "install_dir": str(folder),
        "gameyfin_id": str(game_id),
        "gameyfin_provider": provider,
        "store_catalog": True,
        "store_installed": installed,
        "owned": True,
        "notes": "" if installed else "Owned on Gameyfin. Install to download locally.",
        "cover": cover,
    }


def _resolve_provider(client, conf, providers):
    provider = conf["provider"]
    if provider not in {item.get("key") for item in providers if isinstance(item, dict)}:
        provider = providers[0].get("key", DEFAULT_PROVIDER) if providers else DEFAULT_PROVIDER
    return provider


def catalog_gameyfin(settings, client=None):
    conf = gameyfin_settings(settings)
    if not conf["url"]:
        raise GameyfinError("Configure Gameyfin URL in Settings or Storefronts first.")
    install_root = _canonical_install_root(conf["install_dir"] or Path.home() / "Games" / "Gameyfin")
    client = client or GameyfinClient(conf["url"], conf["username"], conf["password"])
    providers = client.list_providers()
    provider = _resolve_provider(client, conf, providers)
    catalog = []
    for record in client.list_games():
        if not isinstance(record, dict) or record.get("id") is None:
            continue
        try:
            entry = game_from_gameyfin(record, install_root, provider)
        except GameyfinError:
            continue
        catalog.append({
            "id": entry["gameyfin_id"],
            "name": entry["name"],
            "source": "Gameyfin",
            "installed": entry["store_installed"],
            "install_uri": f"gameyfin://install/{entry['gameyfin_id']}",
            "path": entry["path"],
            "launch": entry["launch"] or entry["path"],
            "install_dir": entry["install_dir"],
            "gameyfin_id": entry["gameyfin_id"],
            "gameyfin_provider": provider,
            "description": entry.get("description", ""),
            "platform": entry.get("platform", "PC"),
        })
    return catalog, providers


def install_gameyfin_game(settings, game_id, client=None):
    game_id = validate_gameyfin_id(game_id)
    conf = gameyfin_settings(settings)
    if not conf["url"]:
        raise GameyfinError("Configure Gameyfin URL first.")
    install_root = _canonical_install_root(conf["install_dir"] or Path.home() / "Games" / "Gameyfin")
    install_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(install_root, 0o700)
    except OSError as error:
        raise GameyfinError(f"Could not secure Gameyfin install root: {install_root}") from error
    client = client or GameyfinClient(conf["url"], conf["username"], conf["password"])
    records = {}
    for item in client.list_games():
        if not isinstance(item, dict):
            continue
        try:
            records[validate_gameyfin_id(item.get("id"))] = item
        except GameyfinError:
            continue
    record = records.get(game_id)
    if not record:
        raise GameyfinError(f"Gameyfin game {game_id} was not found.")
    providers = client.list_providers()
    provider = _resolve_provider(client, conf, providers)
    entry = game_from_gameyfin(record, install_root, provider)
    destination = _contained_install_path(install_root, entry["install_dir"])
    previous = _contained_install_path(install_root, destination.with_name(f".{destination.name}.openbox-previous"))
    # `mkdtemp` already created the directory with 0o700. Deleting it and
    # re-creating it with `mkdir` under the default umask weakened those
    # permissions and left a window where another process could claim the name.
    staging = Path(tempfile.mkdtemp(prefix=f".{destination.name}.openbox-", dir=install_root))
    _contained_install_path(install_root, staging)
    if previous.exists():
        shutil.rmtree(previous) if previous.is_dir() else previous.unlink()
    try:
        downloaded = client.download_game(game_id, provider, staging)
        downloaded = Path(downloaded).expanduser()
        downloaded = _contained_install_path(staging.resolve(strict=False), downloaded)
        if not downloaded.is_file():
            raise GameyfinError("Gameyfin download did not produce a regular file.")
        if destination.exists():
            destination.rename(previous)
        staging.rename(destination)
        if previous.exists():
            shutil.rmtree(previous) if previous.is_dir() else previous.unlink()
    except Exception:
        if staging.exists():
            shutil.rmtree(staging) if staging.is_dir() else staging.unlink()
        if not destination.exists() and previous.exists():
            previous.rename(destination)
        raise
    # Prefer launching a single downloaded file; otherwise point at the folder.
    downloaded_name = Path(downloaded).name
    launch_candidate = destination / downloaded_name
    launch_path = launch_candidate if launch_candidate.is_file() else destination
    return {
        **entry,
        "path": str(launch_path),
        "launch": str(launch_path),
        "store_installed": True,
        "notes": f"Installed from Gameyfin to {destination}",
    }


def uninstall_gameyfin_game(game, install_root):
    root = _canonical_install_root(install_root)
    install_dir_text = str(game.get("install_dir") or "").strip()
    path_text = str(game.get("path") or "").strip()
    install_dir = _contained_install_path(root, Path(install_dir_text)) if install_dir_text else None
    path = _contained_install_path(root, Path(path_text)) if path_text else None
    if not str(game.get("install_dir") or "").strip():
        raise GameyfinError("Refusing to uninstall a Gameyfin game without an install directory.")
    removed = []
    seen = set()
    for candidate in (install_dir, path):
        if candidate is None or candidate in seen:
            continue
        seen.add(candidate)
        if not candidate.exists():
            continue
        if candidate.is_dir():
            shutil.rmtree(candidate)
        else:
            candidate.unlink()
        removed.append(str(candidate))
    game["store_installed"] = False
    game["path"] = str(install_dir) if install_dir.as_posix() else game.get("path", "")
    game["launch"] = ""
    game["notes"] = "Owned on Gameyfin. Install to download locally."
    return {"removed": removed, "game": game}


def test_gameyfin_connection(settings, client=None):
    conf = gameyfin_settings(settings)
    client = client or GameyfinClient(conf["url"], conf["username"], conf["password"])
    games = client.list_games()
    providers = client.list_providers()
    return {"ok": True, "games": len(games), "providers": providers}
