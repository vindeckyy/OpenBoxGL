"""Shared bounded network and filesystem helpers used by backend operations."""

from __future__ import annotations

import errno
import hashlib
import http.client
import ipaddress
import os
import re
import socket
import tempfile
import urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.request import (
    HTTPHandler,
    HTTPSHandler,
    Request,
    build_opener,
    urlopen,
)


DEFAULT_MAX_DOWNLOAD = 64 * 1024 * 1024
CHUNK_SIZE = 1024 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


def validate_http_url(url: str) -> str:
    parsed = urlparse(str(url).strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Only absolute HTTP(S) URLs are supported.")
    if parsed.username or parsed.password:
        raise ValueError("URLs with embedded credentials are not supported.")
    return parsed.geturl()


# Well-known prefixes that embed an IPv4 address. Python reports some of them
# as global even though the embedded address is link-local or loopback.
_NAT64_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)
_6TO4_NETWORK = ipaddress.ip_network("2002::/16")
# Deprecated IPv6 site-local fec0::/10. `ipaddress` reports it as global on
# some Python versions, so reject it explicitly.
_SITE_LOCAL_NETWORK = ipaddress.ip_network("fec0::/10")


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        return mapped
    if any(ip in network for network in _NAT64_NETWORKS):
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if ip in _6TO4_NETWORK:
        return ipaddress.IPv4Address((int(ip) >> 80) & 0xFFFFFFFF)
    return None


def is_public_ip(address) -> bool:
    """True when *address* is a globally routable unicast address.

    Rejects loopback, private, link-local, multicast, reserved, and IPv6
    forms that embed one of those (IPv4-mapped, NAT64, 6to4).
    """
    if isinstance(address, str):
        address = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(address, ipaddress.IPv6Address):
        if address in _SITE_LOCAL_NETWORK:
            return False
        embedded = _embedded_ipv4(address)
        if embedded is not None:
            address = embedded
    if not isinstance(address, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        return False
    if (
        address.is_multicast
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_unspecified
    ):
        return False
    return bool(address.is_global)


def _addresses_for_host(host: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    host = str(host or "").strip().rstrip(".")
    if not host:
        raise ValueError("The download URL needs a host.")
    if host.casefold() == "localhost" or host.casefold().endswith(".localhost"):
        raise ValueError("Downloads may only target public addresses.")
    try:
        return [ipaddress.ip_address(host.split("%", 1)[0])]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as error:
        raise ValueError("The download host could not be resolved.") from error
    found = []
    for info in infos:
        try:
            found.append(ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]))
        except (IndexError, ValueError) as error:
            raise ValueError("The download host resolved to an invalid address.") from error
    if not found:
        raise ValueError("The download host could not be resolved.")
    return found


def assert_public_url(url: str) -> str:
    """Return *url* when every resolved address is public. Fail closed."""
    cleaned = validate_http_url(url)
    host = urlparse(cleaned).hostname
    if not host:
        raise ValueError("The download URL needs a host.")
    for address in _addresses_for_host(host):
        if not is_public_ip(address):
            raise ValueError("Downloads may only target public addresses.")
    return cleaned


def public_https_url(url: str) -> str:
    """Return *url* when it is public HTTPS, otherwise an empty string."""
    try:
        cleaned = assert_public_url(url)
    except ValueError:
        return ""
    if urlparse(cleaned).scheme != "https":
        return ""
    return cleaned


class _PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-check every redirect target before following it.

    HTTPS -> HTTP downgrades are always refused. ``https_only`` and
    ``allowed_host`` pin provider API calls to their own origin so query-string
    credentials and Authorization headers never travel to another host.
    Credential headers are always dropped when a redirect changes origin,
    because ``HTTPRedirectHandler`` otherwise forwards them verbatim.
    """

    def __init__(self, *, https_only=False, allowed_host=""):
        super().__init__()
        self.https_only = bool(https_only)
        self.allowed_host = str(allowed_host or "").casefold()

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        absolute = urljoin(getattr(req, "full_url", "") or "", newurl)
        origin = urlparse(str(getattr(req, "full_url", "") or ""))
        target = urlparse(validate_http_url(absolute))
        if origin.scheme == "https" and target.scheme != "https":
            raise ValueError("Redirects may not downgrade from HTTPS.")
        if self.https_only and target.scheme != "https":
            raise ValueError("Redirects must stay on HTTPS.")
        if self.allowed_host and (target.hostname or "").casefold() != self.allowed_host:
            raise ValueError("Redirect left the provider host.")
        assert_public_url(absolute)
        redirected = super().redirect_request(req, fp, code, msg, headers, absolute)
        if redirected is not None and _origin_key(origin) != _origin_key(target):
            _drop_credential_headers(redirected)
        return redirected


def _origin_key(parsed) -> tuple:
    """(scheme, host, port) identity of a parsed URL, with default ports filled in."""
    scheme = (parsed.scheme or "").casefold()
    host = (parsed.hostname or "").casefold().rstrip(".")
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        port = {"http": 80, "https": 443}.get(scheme)
    return scheme, host, port


# Credential-bearing headers that must never follow a redirect to another host.
_CREDENTIAL_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "cookie2",
        "www-authenticate",
        "x-api-key",
        "api-key",
        "x-auth-token",
        "x-access-token",
        "x-session-token",
        "x-csrf-token",
    }
)
_CREDENTIAL_HEADER_RE = re.compile(
    r"(?:^|[-_])(?:auth|authorization|token|secret|password|passwd|session|"
    r"apikey|api[-_]?key)(?:$|[-_])",
    re.IGNORECASE,
)


def is_credential_header(name: str) -> bool:
    """True when a request header carries a credential rather than metadata."""
    lowered = str(name or "").strip().casefold()
    if not lowered:
        return False
    if lowered in _CREDENTIAL_HEADERS:
        return True
    return bool(_CREDENTIAL_HEADER_RE.search(lowered))


def _drop_credential_headers(request) -> None:
    for bucket in (getattr(request, "headers", None), getattr(request, "unredirected_hdrs", None)):
        if not bucket:
            continue
        for name in [key for key in bucket if is_credential_header(key)]:
            bucket.pop(name, None)


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """Connect to an address validated at connect time, keeping the URL host."""

    def __init__(self, host, **kwargs):
        super().__init__(host, **kwargs)
        # ``HTTPConnection.__init__`` stores ``socket.create_connection`` as the
        # instance attribute ``_create_connection``, shadowing any subclass
        # method of that name, so the pin has to be rebound afterwards.
        self._create_connection = self._connect_pinned

    def _connect_pinned(self, address, timeout, source_address):
        return socket.create_connection(
            (_validated_address(self.host, address[1]), self.port),
            timeout,
            source_address,
        )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS variant; TLS still validates the certificate against the URL host."""

    def __init__(self, host, **kwargs):
        super().__init__(host, **kwargs)
        self._create_connection = self._connect_pinned

    def _connect_pinned(self, address, timeout, source_address):
        return socket.create_connection(
            (_validated_address(self.host, address[1]), self.port),
            timeout,
            source_address,
        )


def _validated_address(host: str, port) -> str:
    """Resolve *host* once, reject non-public answers, and return the address to dial.

    Validating and dialling the same answer closes the DNS-rebinding window
    between ``assert_public_url()`` and the connection.
    """
    del port  # the port on the connection object is authoritative
    addresses = _addresses_for_host(str(host or "").strip())
    if not addresses or any(not is_public_ip(address) for address in addresses):
        raise ValueError("Downloads may only target public addresses.")
    # socket.create_connection expects bare IP literals without brackets,
    # including for IPv6 addresses.
    return str(addresses[0])


def _is_proxied(request) -> bool:
    """True when a proxy handler rewrote the request to a different endpoint."""
    try:
        host = urlparse(str(getattr(request, "full_url", "") or "")).hostname or ""
        raw_conn = str(getattr(request, "host", "") or "").strip()
        connection_host = urlparse(f"http://{raw_conn}").hostname or ""
    except ValueError:
        return True
    return connection_host.casefold() != host.casefold()


class _PinnedHTTPHandler(HTTPHandler):
    def http_open(self, request):
        if _is_proxied(request):
            return super().http_open(request)
        return self.do_open(_PinnedHTTPConnection, request)


class _PinnedHTTPSHandler(HTTPSHandler):
    def https_open(self, request):
        if _is_proxied(request):
            return super().https_open(request)
        return self.do_open(
            _PinnedHTTPSConnection, request, context=self._context
        )


def _guarded_opener(handler: _PublicRedirectHandler):
    """Opener that refuses private targets and pins each validated address."""
    return build_opener(handler, _PinnedHTTPHandler(), _PinnedHTTPSHandler())


def guarded_urlopen(request, timeout=30, *, https_only=False, allowed_host=""):
    """urlopen that refuses redirects onto a private or unresolved host."""
    url = str(getattr(request, "full_url", "") or "")
    parsed = urlparse(validate_http_url(url))
    expected_host = str(allowed_host or "").casefold()
    if https_only and parsed.scheme != "https":
        raise ValueError("Only HTTPS requests are allowed.")
    if expected_host and (parsed.hostname or "").casefold() != expected_host:
        raise ValueError("The request host is not allowlisted.")
    assert_public_url(url)
    handler = _PublicRedirectHandler(https_only=https_only, allowed_host=expected_host)
    return _guarded_opener(handler).open(request, timeout=timeout)


def provider_urlopen(request, timeout=30):
    """HTTPS-only, same-origin opener for credentialed provider API calls."""
    url = str(getattr(request, "full_url", "") or "")
    parsed = urlparse(validate_http_url(url))
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("Provider requests must use HTTPS.")
    return guarded_urlopen(
        request,
        timeout=timeout,
        https_only=True,
        allowed_host=parsed.hostname,
    )


def read_limited(response, max_bytes=MAX_RESPONSE_BYTES) -> bytes:
    """Read a response without allowing an unbounded API payload into memory."""
    declared = 0
    headers = getattr(response, "headers", None)
    if headers:
        try:
            declared = int(headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            declared = 0
    if declared < 0 or declared > max_bytes:
        raise ValueError("The remote response is too large.")
    chunks = []
    total = 0
    while True:
        chunk = response.read(min(CHUNK_SIZE, max(0, max_bytes - total + 1)))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("The remote response is too large.")
        chunks.append(chunk)
    return b"".join(chunks)


# Filesystems that carry a user's data but reject POSIX modes: FAT32/exFAT,
# SMB/CIFS, NTFS mounts, and rclone/FUSE (PP-201).  `tempfile.mkstemp` already
# creates the staging file 0600, so skipping the chmod there loses nothing.
_MODE_UNSUPPORTED_ERRNOS = frozenset({
    errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EINVAL, errno.ENOSYS,
    errno.EROFS,
})


def apply_mode(path, mode) -> None:
    """Best-effort ``chmod``, tolerating filesystems without POSIX modes.

    Matches the Rust transport, which ignores ``set_permissions`` errors
    (``crates/openbox-sync/src/saves.rs::set_mode``).  An unexpected errno still
    raises, so a real permission bug is not hidden.
    """
    try:
        os.chmod(path, mode)
    except (PermissionError, NotImplementedError):
        return
    except OSError as error:
        if error.errno in _MODE_UNSUPPORTED_ERRNOS:
            return
        raise


def fsync_directory(path: Path) -> None:
    try:
        directory_fd = os.open(Path(path), os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError:
        pass


def atomic_write_bytes(path: Path, data: bytes, *, mode=0o600) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        apply_mode(temporary, mode)
        os.replace(temporary, path)
        apply_mode(path, mode)
        fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def atomic_write_text(path: Path, value: str, *, mode=0o600) -> Path:
    return atomic_write_bytes(Path(path), str(value).encode("utf-8"), mode=mode)


def atomic_copy_stream(source, path: Path, *, mode=0o600, max_bytes=None) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    total = 0
    try:
        with os.fdopen(fd, "wb") as output:
            while True:
                chunk = source.read(CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if max_bytes is not None and total > max_bytes:
                    raise ValueError("The file is larger than the allowed limit.")
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        apply_mode(temporary, mode)
        os.replace(temporary, path)
        apply_mode(path, mode)
        fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def contained_path(path: Path, roots, *, must_exist=False) -> Path:
    candidate = Path(path).expanduser().resolve(strict=False)
    allowed = [Path(root).expanduser().resolve(strict=False) for root in roots]
    if not any(candidate == root or root in candidate.parents for root in allowed):
        raise ValueError(f"Path is outside an approved OpenBox directory: {candidate}")
    if must_exist and not candidate.exists():
        raise FileNotFoundError(str(candidate))
    return candidate


def download_file(
    url: str,
    destination: Path,
    *,
    expected_types=(),
    max_bytes=DEFAULT_MAX_DOWNLOAD,
    timeout=30,
    opener=urlopen,
    headers=None,
    sha256="",
    mode=0o644,
    https_only=False,
) -> Path:
    use_guard = opener is None or opener is urlopen
    url = assert_public_url(url) if use_guard else validate_http_url(url)
    if https_only and urlparse(url).scheme != "https":
        raise ValueError("Only HTTPS downloads are allowed.")
    request = Request(url, headers={"User-Agent": "OpenBox/1", **(headers or {})})
    if use_guard:
        opener = lambda req, timeout=timeout: guarded_urlopen(  # noqa: E731
            req, timeout=timeout, https_only=https_only
        )
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_name = None
    digest = hashlib.sha256()
    try:
        with opener(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            if status and int(status) >= 400:
                raise ValueError(f"The remote server returned HTTP {status}.")
            headers = getattr(response, "headers", {}) or {}
            if hasattr(headers, "get_content_type"):
                content_type = headers.get_content_type()
            else:
                content_type = str(headers.get("Content-Type", "")).split(";", 1)[0] if headers else ""
            if expected_types and not any(content_type.startswith(item) for item in expected_types):
                raise ValueError(f"The remote server returned an unsupported content type: {content_type or 'unknown'}")
            try:
                declared = int(headers.get("Content-Length", "0"))
            except (TypeError, ValueError):
                declared = 0
            if declared > max_bytes:
                raise ValueError("The download is too large.")
            fd, temporary_name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
            with os.fdopen(fd, "wb") as output:
                total = 0
                while True:
                    chunk = response.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError("The download is too large.")
                    digest.update(chunk)
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
        if sha256 and digest.hexdigest().casefold() != str(sha256).casefold():
            raise ValueError("The downloaded file failed checksum verification.")
        apply_mode(temporary_name, mode)
        os.replace(temporary_name, destination)
        fsync_directory(destination.parent)
        temporary_name = None
    finally:
        if temporary_name:
            Path(temporary_name).unlink(missing_ok=True)
    return destination

