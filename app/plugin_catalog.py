"""Bundled community plugin catalog."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from backend_io import download_file, read_limited

CATALOG_PATH = Path(__file__).resolve().parent.parent / "plugins" / "catalog.json"
# Pinned to the commit whose plugins/catalog.json is byte-for-byte the bundled
# file below. The pin used to sit on 566f57e2, whose catalog held only the
# legacy openbox.library-stats entry: online users saw one plugin while offline
# users saw all three, because a successful online fetch wins. scripts/
# check_plugin_catalog.py keeps REMOTE_CATALOG_SHA256 equal to
# sha256(plugins/catalog.json) so the two can never drift apart again.
REMOTE_CATALOG = "https://raw.githubusercontent.com/vindeckyy/OpenBoxGL/f872e8b1473123e77de42aeaf8c46739c392699e/plugins/catalog.json"
REMOTE_CATALOG_SHA256 = "b44965328028a180c824abed25cd1a92005f0f8f12eb88df780500d8832352ef"
PLUGIN_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")


def _validate_download_url(url, plugin_id):
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise ValueError(f"Catalog entry {plugin_id} has an invalid download URL.") from error
    if (
        parsed.scheme.casefold() != "https"
        or not host
        or parsed.username
        or parsed.password
        or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ValueError(f"Catalog entry {plugin_id} must use an HTTPS download URL.")
    return parsed


def _validate_entry(entry):
    if not isinstance(entry, dict):
        raise ValueError("The plugin catalog contains a malformed entry.")
    plugin_id = str(entry.get("id") or "").strip()
    if not PLUGIN_ID.fullmatch(plugin_id):
        raise ValueError("The plugin catalog contains an invalid plugin id.")
    if not str(entry.get("name") or "").strip() or not str(entry.get("version") or "").strip():
        raise ValueError(f"Catalog entry {plugin_id} is missing a name or version.")
    url = str(entry.get("url") or "").strip()
    if url:
        _validate_download_url(url, plugin_id)
        sha256 = str(entry.get("sha256") or "").strip()
        if not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
            raise ValueError(f"Catalog entry {plugin_id} is missing a valid sha256 checksum.")
    elif not entry.get("local_only"):
        raise ValueError(f"Catalog entry {plugin_id} has no download URL.")
    author = str(entry.get("author") or "").strip()
    if author and len(author) > 80:
        raise ValueError(f"Catalog entry {plugin_id} has an author longer than 80 characters.")
    homepage = str(entry.get("homepage") or "").strip()
    if homepage:
        _validate_download_url(homepage, plugin_id)
        if len(homepage) > 300:
            raise ValueError(f"Catalog entry {plugin_id} has a homepage URL longer than 300 characters.")
    return dict(entry, id=plugin_id, url=url, author=author, homepage=homepage)


def _validate_catalog(payload):
    if not isinstance(payload, list):
        raise ValueError("The plugin catalog must be a list.")
    return [_validate_entry(entry) for entry in payload]


def load_local_catalog():
    if not CATALOG_PATH.is_file():
        return []
    try:
        payload = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    try:
        return _validate_catalog(payload)
    except ValueError:
        return []


def fetch_plugin_catalog(opener=None):
    try:
        from backend_io import guarded_urlopen
        request = Request(REMOTE_CATALOG, headers={"User-Agent": "OpenBox/1"})
        fetch = guarded_urlopen if opener is None else opener
        kwargs = {"timeout": 20, "https_only": True} if opener is None else {"timeout": 20}
        with fetch(request, **kwargs) as response:
            raw = read_limited(response, 4 * 1024 * 1024)
        if hashlib.sha256(raw).hexdigest() != REMOTE_CATALOG_SHA256:
            raise ValueError("The remote plugin catalog failed its pinned checksum.")
        payload = _validate_catalog(json.loads(raw))
        if payload:
            return payload
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return load_local_catalog()


def download_plugin_package(entry, dest_dir, opener=urlopen):
    if not isinstance(entry, dict):
        raise ValueError("The catalog entry is invalid.")
    plugin_id = str(entry.get("id") or "").strip()
    if not PLUGIN_ID.fullmatch(plugin_id):
        raise ValueError("The catalog entry has an invalid plugin id.")
    url = str(entry.get("url") or "").strip()
    if not url:
        raise ValueError("This catalog entry has no download URL.")
    _validate_download_url(url, plugin_id)
    sha256 = str(entry.get("sha256") or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
        raise ValueError(
            f"Catalog entry {entry.get('id', '?')} is missing a valid sha256 checksum; refusing to download."
        )
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    archive = dest / f"{plugin_id}.zip"
    download_file(
        url,
        archive,
        max_bytes=128 * 1024 * 1024,
        timeout=120,
        opener=opener,
        sha256=sha256,
    )
    return archive
