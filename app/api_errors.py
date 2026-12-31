"""Structured API errors with stable machine-readable codes.

Handlers raise these; the dispatcher maps each class to an HTTP status and a JSON body with error/code/request_id.
"""


class ApiError(Exception):
    """Base class for all structured API errors."""

    status = 500
    code = "INTERNAL_ERROR"

    def __init__(self, message, *, code=None, detail=None):
        super().__init__(message)
        self.message = str(message)
        self.code = code or self.code
        self.detail = detail

    def to_payload(self, request_id=""):
        payload = {"error": self.message, "code": self.code}
        if self.detail is not None:
            payload["detail"] = self.detail
        if request_id:
            payload["request_id"] = request_id
        return payload


class BadRequest(ApiError):
    status = 400
    code = "BAD_REQUEST"


class MissingGameError(BadRequest, IndexError):
    """Raised when a game lookup misses; subclasses IndexError for legacy callers."""


class V1ApiRemoved(ApiError):
    """The /api/v1 surface was removed in 2.1 (ADR 0103)."""

    status = 410
    code = "V1_API_REMOVED"


class ApiVersionRequired(ApiError):
    """An unversioned API path is no longer served; use its /api/v2 twin (ADR 0103)."""

    status = 410
    code = "API_VERSION_REQUIRED"


class HostChannelRetired(ApiError):
    """A legacy native-host path was removed; hosts must use /api/host (ADR 0103)."""

    status = 410
    code = "HOST_CHANNEL_RETIRED"


class NotFound(ApiError):
    status = 404
    code = "NOT_FOUND"


class GameNotFound(NotFound):
    code = "GAME_NOT_FOUND"


class MediaNotFound(NotFound):
    code = "MEDIA_NOT_FOUND"


class DocumentNotFound(NotFound):
    code = "DOCUMENT_NOT_FOUND"


class BadgeNotFound(NotFound):
    code = "BADGE_NOT_FOUND"


class PlatformDocumentNotFound(NotFound):
    code = "PLATFORM_DOCUMENT_NOT_FOUND"


class RouteNotFound(NotFound):
    code = "ROUTE_NOT_FOUND"


class Conflict(ApiError):
    status = 409
    code = "CONFLICT"


class JobStateConflict(Conflict):
    code = "JOB_STATE_CONFLICT"


class JobNotCancellable(Conflict):
    code = "JOB_NOT_CANCELLABLE"


class JobNotResumable(Conflict):
    code = "JOB_NOT_RESUMABLE"


class PreviewNotFound(NotFound):
    code = "PREVIEW_NOT_FOUND"


class PreviewExpired(Conflict):
    code = "PREVIEW_EXPIRED"


class PreviewStale(Conflict):
    code = "PREVIEW_STALE"


class PreviewLibraryChanged(Conflict):
    code = "PREVIEW_LIBRARY_CHANGED"


class UnresolvedCandidates(Conflict):
    code = "UNRESOLVED_CANDIDATES"


class PreviewLimitExceeded(BadRequest):
    code = "PREVIEW_LIMIT_EXCEEDED"


class PreviewEntryLimitExceeded(BadRequest):
    code = "PREVIEW_ENTRY_LIMIT_EXCEEDED"


class RangeParseError(ValueError):
    """``send_file`` could not parse the request's ``Range`` header.

    A ``ValueError`` subclass so legacy ``except ValueError`` handlers keep
    working; byte-serving routes catch this exact type to answer 416 without
    also swallowing unrelated validation errors.
    """


PROBLEM_TYPE_BASE = "https://openbox.local/problems/"
_RETRYABLE_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
_STATUS_TITLES = {
    400: "Bad request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not found",
    405: "Method not allowed",
    409: "Conflict",
    410: "Gone",
    413: "Payload too large",
    415: "Unsupported media type",
    422: "Unprocessable content",
    429: "Too many requests",
    500: "Internal error",
    503: "Service unavailable",
}


def problem_payload(status, payload, *, request_id="", instance=""):
    """Return an RFC 9457-style problem document built from a legacy error payload.

    ``code`` is the stable machine-readable key and ``type`` is derived from it,
    so both survive rewording. ``error`` duplicates ``detail`` for one major cycle.
    """
    title = _STATUS_TITLES.get(status, "Request failed")
    detail_value = payload.get("detail")
    message = str(payload.get("error") or (detail_value if isinstance(detail_value, str) else "") or title)
    code = str(payload.get("code") or f"HTTP_{status}")
    body = dict(payload)
    body.update({
        "type": PROBLEM_TYPE_BASE + code.lower().replace("_", "-"),
        "title": title,
        "status": status,
        "detail": message,
        "code": code,
        "error": message,
        "retryable": status in _RETRYABLE_STATUSES or "retry_after" in payload,
    })
    if isinstance(detail_value, dict):
        body["context"] = detail_value
    if request_id:
        body["request_id"] = request_id
    if instance:
        body["instance"] = instance
    return body


class HostApiUnsupported(Conflict):
    """A native host sent a major API version this server does not speak."""

    code = "HOST_API_UNSUPPORTED"


class BackupFormatUnsupported(BadRequest):
    """A backup manifest declares a format this build cannot read or write (ADR 0093)."""

    code = "BACKUP_FORMAT_UNSUPPORTED"


class BackupFormatRetired(ApiError):
    """A backup write requested a format this build no longer writes (ADR 0104)."""

    status = 410
    code = "BACKUP_FORMAT_RETIRED"


class MovePlanStale(Conflict):
    """The library changed after a move preview; the preview must be run again (ADR 0090)."""

    code = "MOVE_PLAN_STALE"


class VaultSnapshotMissing(NotFound):
    """Requested Save Vault snapshot does not exist (ADR 0107)."""

    code = "VAULT_SNAPSHOT_MISSING"


class VaultGameMismatch(Conflict):
    """Save Vault snapshot does not belong to the requested game (ADR 0107)."""

    code = "VAULT_GAME_MISMATCH"


class VaultPathEscape(BadRequest):
    """Save Vault path escaped declared save roots or contained a symlink (ADR 0107)."""

    code = "VAULT_PATH_ESCAPE"


class VaultLimitExceeded(BadRequest):
    """Save Vault snapshot exceeded file count or byte size limit (ADR 0107)."""

    code = "VAULT_LIMIT_EXCEEDED"


class VaultNoSaves(Conflict):
    """No save files were discovered for Save Vault snapshot (ADR 0107)."""

    code = "NO_SAVES"


class VaultSafetySnapshotFailed(Conflict):
    """Pre-restore safety snapshot failed, so live saves were left untouched (ADR 0107)."""

    code = "VAULT_SAFETY_SNAPSHOT_FAILED"


class RaDisabled(Conflict):
    """RetroAchievements integration is disabled or unconfigured (ADR 0108)."""

    code = "RA_DISABLED"


class RaNotLinked(Conflict):
    """Game has no cached RetroAchievements progress yet (ADR 0108)."""

    code = "RA_NOT_LINKED"


class TrailGameUnknown(NotFound):
    """Requested game_id does not exist in the library (ADR 0108)."""

    code = "TRAIL_GAME_UNKNOWN"


class DealsDisabled(Conflict):
    """Deal Radar is disabled by user preference (ADR 0109)."""

    code = "DEALS_DISABLED"


class DealsInvalidAppId(BadRequest):
    """Steam App ID must be 1 to 10 ASCII digits (ADR 0109)."""

    code = "DEALS_INVALID_APPID"


class DealsNotFound(NotFound):
    """Requested Deal Radar watchlist entry does not exist (ADR 0109)."""

    code = "DEALS_NOT_FOUND"


class DealsLimitExceeded(Conflict):
    """Deal Radar watchlist limit reached (ADR 0109)."""

    code = "DEALS_LIMIT"


class DealsHostBlocked(BadRequest):
    """Outbound Deal Radar URL did not match the strict Steam host allowlist (ADR 0109)."""

    code = "DEALS_HOST_BLOCKED"


class CapsuleNotFound(NotFound):
    """Requested Time Capsule does not exist (ADR 0110)."""

    code = "CAPSULE_NOT_FOUND"


class CapsuleLocked(Conflict):
    """Time Capsule cannot be opened before its unlock_at date (ADR 0110)."""

    code = "CAPSULE_LOCKED"


class CapsuleInvalidDate(BadRequest):
    """Time Capsule unlock_at must be a valid YYYY-MM-DD calendar date (ADR 0110)."""

    code = "CAPSULE_INVALID_DATE"


class CapsuleBodyTooLarge(BadRequest):
    """Time Capsule body or title exceeded maximum length (ADR 0110)."""

    code = "CAPSULE_BODY_TOO_LARGE"


class ItineraryNoGames(Conflict):
    """No eligible unfinished games match the requested itinerary scope (ADR 0111)."""

    code = "ITINERARY_NO_GAMES"


class ItineraryInvalidStrategy(BadRequest):
    """Requested Backlog Itinerary strategy is unsupported (ADR 0111)."""

    code = "ITINERARY_INVALID_STRATEGY"
