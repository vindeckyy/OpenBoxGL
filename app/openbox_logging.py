"""Local diagnostic logging with secret redaction."""

import logging
import os
import re
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path


LOG_NAME = "openbox"
LOG_FILE = "openbox.log"
MAX_BYTES = 2 * 1024 * 1024
BACKUP_COUNT = 4
# Key names are matched by suffix, not by an exact quoted form: persisted
# settings use prefixed keys (``gameyfin_password``, ``obs_websocket_password``,
# ``ra_key``) and the original patterns only matched a bare ``"password"``.
_SECRET_WORDS = (
    r"(?:token|password|passwd|secret|api[_-]?key|apikey|authorization|"
    r"client[_-]?secret|ra[_-]?key|session[_-]?key|access[_-]?key)"
)
_SECRET_KEY = rf"[a-z0-9_.-]*{_SECRET_WORDS}"
_SECRET = re.compile(
    r'(?i)(token|password|passwd|secret|api[_-]?key|authorization|client[_-]?secret|ra[\s_-]*(?:api[\s_-]*)?key)'
    r'([=:]\s*)(?!<redacted>)(?!bearer)([^\s,&"\']+)'
)
_JSON_SECRET = re.compile(rf'(?i)("{_SECRET_KEY}"\s*:\s*")(?:[^"\\]|\\.)*"')
_QUOTED_SECRET = re.compile(
    rf"""(?i)(['"]?{_SECRET_KEY}['"]?\s*[:=]\s*)(['"])(?!<redacted>)(?:(?!\2).)*\2"""
)
_PYTHON_SECRET = re.compile(
    rf"""(?i)(['\"]?{_SECRET_KEY}['\"]?\s*[:=]\s*)(?!['\"])(?!bearer)([^\s,}}\]'\"]+)"""
)
_BEARER = re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+")
# RetroAchievements carries its web API key as ``?y=<key>``, which none of the
# ``key=`` patterns above match.
_QUERY_SECRET = re.compile(r"(?i)([?&;](?:y|token|key|api[_-]?key|apikey)=)(?!<redacted>)[^&\s'\"]+")
logging.getLogger(LOG_NAME).addHandler(logging.NullHandler())


def redact(value):
    text = str(value)
    text = _BEARER.sub(r'\1<redacted>', text)
    text = _JSON_SECRET.sub(r'\1<redacted>"', text)
    text = _QUOTED_SECRET.sub(r'\1<redacted>', text)
    text = _PYTHON_SECRET.sub(r'\1<redacted>', text)
    text = _QUERY_SECRET.sub(r'\1<redacted>', text)
    return _SECRET.sub(r'\1\2<redacted>', text)


class _PrivateRotatingFileHandler(RotatingFileHandler):
    """Rotating handler that keeps the log owner-only (0600), including rotations."""

    def _open(self):
        stream = super()._open()
        try:
            os.chmod(self.baseFilename, 0o600)
        except OSError:  # pragma: no cover - a read-only data dir already logs a warning
            pass
        return stream


class RedactingFormatter(logging.Formatter):
    def format(self, record):
        copy = logging.makeLogRecord(record.__dict__.copy())
        copy.msg = redact(record.getMessage())
        copy.args = ()
        return redact(super().format(copy))

    def formatException(self, exc_info):
        return redact(super().formatException(exc_info))


def diagnostic_log_path(data_dir):
    return Path(data_dir) / LOG_FILE


def read_diagnostic_log(data_dir, limit=250_000):
    """Return the tail of the diagnostic log with secrets redacted on read.

    Redacting at write time is not enough: lines written before
    ``configure_logging`` ran, or by a crash that bypassed the handler, would
    otherwise reach a shared crash report verbatim.
    """
    path = diagnostic_log_path(data_dir)
    try:
        with path.open("rb") as source:
            source.seek(0, 2)
            start = max(0, source.tell() - limit)
            source.seek(start)
            raw = source.read()
    except OSError:
        return "No diagnostic log has been written yet."
    if start > 0:
        # A window that starts mid-line can slice off the key half of a
        # credential (``token=`` before the window), and the value would then
        # reach a shared crash report unredacted. Drop the partial first line.
        newline = raw.find(b"\n")
        raw = raw[newline + 1:] if newline >= 0 else b""
    return redact(raw.decode("utf-8", errors="replace"))


def configure_logging(data_dir):
    logger = logging.getLogger(LOG_NAME)
    path = diagnostic_log_path(data_dir)
    if any(getattr(handler, "_openbox_diagnostic", False) for handler in logger.handlers):
        return logger
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = _PrivateRotatingFileHandler(
        path, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8"
    )
    handler._openbox_diagnostic = True
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(threadName)s %(name)s: %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    def uncaught(exc_type, exc_value, exc_traceback):
        logger.critical("Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback))

    def uncaught_thread(args):
        logger.critical("Uncaught exception in thread %s", args.thread.name, exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = uncaught
    threading.excepthook = uncaught_thread
    logger.info("Diagnostic logging started at %s", path)
    return logger
