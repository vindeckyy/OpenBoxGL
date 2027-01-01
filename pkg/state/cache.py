"""Cache structures and cached projection builders for OpenBox library state."""

from collections import OrderedDict
import contextvars
import copy
from dataclasses import dataclass, field
import gzip
import hashlib
import json
import logging
import os
from pathlib import Path
import posixpath
import sys
import threading
import time

import openbox
from openbox import DATA, load_state, load_state_readonly, update_state_with_result
from pkg.parity.parity_backup import AUTO_BACKUP_KEEP
from pkg.parity.parity_collections import list_collections
from pkg.parity.parity_discovery import clear_discovery_cache, discovery_lists
from pkg.parity.parity_emulator_defs import list_scan_configs
from pkg.parity.parity_filter_presets import list_presets
from pkg.parity.parity_gamescope import is_gamescope_guest, list_gamescope_presets, is_mangohud_available
from pkg.parity.parity_import_policy import list_exclusions
from pkg.parity.parity_integrations import load_emumovies_credentials
from pkg.parity.parity_integration_tokens import public_tokens
from pkg.parity.parity_media import REGION_PRIORITY_DEFAULT, active_video, media_types_from_settings
from pkg.parity.parity_premium import LIST_COLUMNS_DEFAULT, category_for_platform, custom_field_defs, list_media_packs, platform_categories, strings_for
from pkg.parity.parity_saves import games_with_saves
from pkg.parity.parity_save_tools import save_tool_status
from pkg.parity.parity_steamgrid import is_configured as steamgrid_is_configured
from plugins import merge_library_source_games, run_plugins
from retroachievements import load_credentials as load_ra_credentials
from updates import VERSION

from pkg.state.sqlite_readmodel import SqliteReadModel

# Singleton read model; no-op when OPENBOX_ENABLE_SQLITE_READ is unset.
SQLITE_READ_MODEL = SqliteReadModel(DATA.parent / "sqlite_readmodel.db")


def _read_model_snapshot():
    """The current state and signature for a background read-model rebuild.

    The read model calls this on its own thread, so scheduling a rebuild
    never makes the request that asked for it read the library.
    """
    return load_state_view(), openbox.STATE_STORE.signature()


SQLITE_READ_MODEL.set_state_provider(_read_model_snapshot)

GZIP_THRESHOLD = 1024
LOGGER = logging.getLogger("openbox")
STATE_LOCK = threading.Lock()
# Set while a public-state payload is being built. Plugin hooks that request
# library services must not recursively call public_state() from inside it.
BUILDING_PUBLIC_STATE = contextvars.ContextVar("openbox_building_public_state", default=False)

FILE_PROBE_LOCK = threading.Lock()
FILE_PROBE_TTL = 120.0
FILE_PROBE_MAX = 20000
_KNOWN_MEDIA_MAX = 100000

PLUGIN_LIBRARY_TTL = 30.0
PLUGIN_LIBRARY_LOCK = threading.Lock()
_PLUGIN_REFRESH_IN_PROGRESS = {"value": False}

MEDIA_EPOCH = {"value": 0}
MEDIA_EPOCH_LOCK = threading.Lock()
PLUGIN_EPOCH = {"value": 0}
# Guards PLUGIN_EPOCH the way MEDIA_EPOCH_LOCK guards MEDIA_EPOCH: a read-modify
# write from two threads could otherwise lose a bump and leave the public
# projection serving plugin-decorated games after a plugin was removed.
PLUGIN_EPOCH_LOCK = threading.Lock()

PUBLIC_STATE_LOCK = threading.Lock()
PUBLIC_SETTINGS_LOCK = threading.Lock()

# Available locales for the i18n system (1.7.2).
AVAILABLE_LOCALES = [
    {"code": "en", "name": "English", "native": "English"},
    {"code": "es", "name": "Spanish", "native": "Español"},
    {"code": "de", "name": "German", "native": "Deutsch"},
    {"code": "fr", "name": "French", "native": "Français"},
    {"code": "pt", "name": "Portuguese", "native": "Português"},
]

_KNOWN_MEDIA_SET_LOCK = threading.Lock()

_GAME_PROJECTION_LOCK = threading.Lock()
_GAME_PROJECTION_MAX = 100000

_SANITIZE_MEDIA_PATH_LOCK = threading.Lock()
_SANITIZE_MEDIA_PATH_MAX = 50000

_PLATFORM_CATEGORY_CACHE = {}
_PLATFORM_CATEGORY_LOCK = threading.Lock()
_PLATFORM_CATEGORY_MAX = 5000


def _platform_category_fingerprint(settings) -> bytes:
    """A content fingerprint of the settings that decide a platform category.

    The cache used to be keyed on ``(platform, id(settings))``. Settings are
    persisted **in place**, so ``id()`` never changes for the life of the
    process, and ``_invalidate_all`` did not clear this dict -- so editing
    Settings -> platform categories and saving left every game showing its old
    category until the 5,000-entry clear or an app restart.

    Keying on content makes the cache self-invalidating: it cannot be forgotten
    the way a clear-list can. The inputs are only ``platform_categories``, which
    is ``category_for_platform``'s entire dependency, so nothing else can change
    the answer. Sorted so the digest does not depend on dict insertion order.
    """
    raw = settings.get("platform_categories", {}) if isinstance(settings, dict) else {}
    if not isinstance(raw, dict):
        raw = {}
    canonical = repr(sorted((str(key), str(value)) for key, value in raw.items()))
    return hashlib.blake2b(canonical.encode("utf-8"), digest_size=8).digest()

STATE_VIEW_LOCK = threading.Lock()

FACET_CACHE_MAX = 64
FACET_BUDGET_MS = 50.0
FACET_DEGRADED = "DEGRADED"


class FacetCache:
    """LRU facet cache with time.monotonic budget and epoch tracking.

    - LRU eviction when max_size exceeded.
    - Budget via time.monotonic(): if facet aggregation exceeds budget_ms,
      return partial facets with degraded=True and code=DEGRADED.
    - Epoch bumps on CACHE_EPOCH._invalidate_all().
    """

    def __init__(self, max_size: int = FACET_CACHE_MAX, budget_ms: float = FACET_BUDGET_MS):
        self.max_size = int(max_size)
        self.budget_ms = float(budget_ms)
        self._store: OrderedDict = OrderedDict()
        self.epoch: int = 0
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            if key in self._store:
                value = self._store.pop(key)
                self._store[key] = value
                return value
            return None

    def set(self, key, value):
        with self._lock:
            if key in self._store:
                self._store.pop(key)
            self._store[key] = value
            if len(self._store) > self.max_size:
                self._store.popitem(last=False)

    def clear(self):
        with self._lock:
            self._store.clear()
            self.epoch += 1

    def _explorer_counts(self, games, field: str, start: float, effective: float):
        """Count facets with budget check every iteration. Returns (counts, degraded)."""
        counts: dict[str, int] = {}
        degraded = False
        for game in games:
            # budget check before processing next game
            if (time.monotonic() - start) * 1000.0 > effective:
                degraded = True
                break
            if not isinstance(game, dict):
                continue
            if game.get("hidden"):
                continue
            if field == "genre":
                for part in str(game.get("genre", "")).split(","):
                    label = part.strip()
                    if label:
                        counts[label] = counts.get(label, 0) + 1
            elif field == "developer":
                label = str(game.get("developer", "")).strip()
                if label:
                    counts[label] = counts.get(label, 0) + 1
            elif field == "publisher":
                label = str(game.get("publisher", "")).strip()
                if label:
                    counts[label] = counts.get(label, 0) + 1
            elif field == "platform":
                label = str(game.get("platform", "Unspecified")).strip() or "Unspecified"
                counts[label] = counts.get(label, 0) + 1
            elif field == "progress":
                label = str(game.get("progress", "")).strip() or "Unset"
                counts[label] = counts.get(label, 0) + 1
            elif field == "esrb":
                label = str(game.get("esrb", "")).strip() or "Unrated"
                counts[label] = counts.get(label, 0) + 1
        return counts, degraded

    def compute_facets(self, games, field: str, limit: int = 40, budget_ms: float | None = None):
        """Compute facets with caching and budget. Returns dict with facets/degraded/code/epoch."""
        try:
            limit = max(0, int(limit))
        except (TypeError, ValueError):
            limit = 40
        if field not in {"genre", "developer", "publisher", "platform", "progress", "esrb"}:
            return {"facets": [], "degraded": False, "code": "OK", "epoch": self.epoch}
        # cache key includes epoch so invalidation naturally misses
        # use len + first/last ids for fingerprint to avoid collisions on same len
        try:
            first_id = str(games[0].get("game_id") or games[0].get("id") or "") if games else ""
            last_id = str(games[-1].get("game_id") or games[-1].get("id") or "") if games else ""
        except Exception:
            first_id = ""
            last_id = ""
        key = (field, limit, len(games), first_id, last_id, self.epoch)
        cached = self.get(key)
        if cached is not None:
            return cached
        effective = float(budget_ms) if budget_ms is not None else float(self.budget_ms)
        start = time.monotonic()
        counts, degraded = self._explorer_counts(games, field, start, effective)
        # final budget check if not already degraded but over budget after loop
        if not degraded and (time.monotonic() - start) * 1000.0 > effective:
            degraded = True
        items = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0].casefold()))
        facets = [{"value": value, "count": count} for value, count in items[:limit]]
        result = {"facets": facets, "degraded": degraded, "code": FACET_DEGRADED if degraded else "OK", "epoch": self.epoch}
        # A degraded result is only a prefix of the real answer: caching it would
        # pin truncated facet counts for this (field, limit, library) key until
        # the next epoch bump, i.e. the exact case the budget was meant to survive.
        if not degraded:
            self.set(key, result)
        return result

    def get_facets(self, games, field: str, limit: int = 40, budget_ms: float | None = None):
        """Alias for compute_facets."""
        return self.compute_facets(games, field, limit=limit, budget_ms=budget_ms)


FACET_CACHE = FacetCache()


def _ns(name, default):
    mod = sys.modules.get("webapp_state")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    from pkg.state._deps import get
    return get(name, default)


def clear_file_probe_cache():
    with FILE_PROBE_LOCK:
        FILE_PROBE_CACHE.clear()


def _fast_realpath(value):
    """Fast equivalent of str(Path(value).resolve(strict=False))."""
    return os.path.realpath(os.path.expanduser(value))


def _media_dir_mtime():
    """Compute a combined mtime fingerprint for all media roots.

    Walks subdirectories to detect file additions/removals, which change
    the parent directory mtime but not the root mtime.
    """
    from pkg.state.media_probe import MEDIA_ROOTS_ENV

    data_parent = _ns("DATA", DATA).parent
    combined = 0.0
    try:
        media_dir = data_parent / "media"
        if media_dir.is_dir():
            for dirpath, _dirnames, _filenames in os.walk(str(media_dir)):
                try:
                    combined += os.stat(dirpath).st_mtime
                except OSError:
                    pass
    except OSError:
        pass
    env_value = os.environ.get(MEDIA_ROOTS_ENV, "")
    if env_value:
        for item in env_value.split(os.pathsep):
            item = item.strip()
            if not item:
                continue
            try:
                root = Path(item).expanduser()
                if root.is_dir():
                    for dirpath, _dirnames, _filenames in os.walk(str(root)):
                        try:
                            combined += os.stat(dirpath).st_mtime
                        except OSError:
                            pass
            except OSError:
                pass
    return combined


def _build_known_media_set():
    """Pre-scan all media roots into a set of resolved absolute paths.

    One fast directory walk replaces thousands of individual stat calls in
    _build_public_state for large libraries. Results are memoized keyed
    on the media epoch, and invalidated by bump_media_epoch().
    """
    from pkg.state.media_probe import MEDIA_ROOTS_ENV

    cache_key = (MEDIA_EPOCH["value"], os.environ.get(MEDIA_ROOTS_ENV, ""))
    with _KNOWN_MEDIA_SET_LOCK:
        if _KNOWN_MEDIA_SET_CACHE.get("key") == cache_key and _KNOWN_MEDIA_SET_CACHE.get("result") is not None:
            return _KNOWN_MEDIA_SET_CACHE["result"]
    known = set()
    capped = False

    def _scan_dir(dir_path):
        nonlocal capped
        try:
            with os.scandir(dir_path) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            known.add(entry.path)
                            known.add(os.path.realpath(entry.path))
                        elif entry.is_dir(follow_symlinks=False):
                            _scan_dir(entry.path)
                    except OSError:
                        pass
                    if len(known) > _KNOWN_MEDIA_MAX:
                        capped = True
                        break
        except OSError:
            pass

    data_parent = _ns("DATA", DATA).parent
    try:
        media_dir = data_parent / "media"
        if media_dir.is_dir():
            _scan_dir(str(media_dir))
    except OSError:
        pass
    env_value = os.environ.get(MEDIA_ROOTS_ENV, "")
    if env_value:
        for item in env_value.split(os.pathsep):
            item = item.strip()
            if not item:
                continue
            try:
                root = Path(item).expanduser()
                if root.is_dir():
                    _scan_dir(str(root))
                if capped:
                    break
            except OSError:
                pass
    if capped:
        LOGGER.warning("Media set capped at %d entries; some media files may not be detected", _KNOWN_MEDIA_MAX)
    with _KNOWN_MEDIA_SET_LOCK:
        _KNOWN_MEDIA_SET_CACHE.update({"key": cache_key, "result": known, "mtime_key": None})
    return known


def _media_set_contains(media_set, path_value):
    """O(1) check for whether a sanitized media path is in the pre-scanned set."""
    if not media_set or not path_value:
        return False
    p_str = str(path_value)
    if p_str in media_set:
        return True
    # Normalize POSIX and Windows absolute paths so "C:\dir\.\file" and
    # "C:\dir\file" (or the POSIX equivalents) compare equal.  POSIX-style
    # paths keep POSIX separators even when the host is Windows, so a library
    # imported from another platform still resolves.
    if p_str.startswith("/"):
        if posixpath.normpath(p_str) in media_set:
            return True
    elif os.path.isabs(p_str):
        if os.path.normpath(p_str) in media_set:
            return True
    return False


@dataclass
class CacheEpoch:
    """Centralized cache epoch for coordinated invalidation (ADR-0005).

    Owns every mutable cache dict so that a single ``_invalidate_all`` call
    clears them atomically, eliminating the risk of missed invalidation when
    new caches are added.
    """
    media: int = 0
    plugin: int = 0
    state: dict = field(default_factory=lambda: {
        "signature": None, "payload": None, "raw": None,
        "raw_gzip": None, "games_by_id": None,
    })
    settings: dict = field(default_factory=lambda: {
        "signature": None, "payload": None,
    })
    media_set: dict = field(default_factory=lambda: {
        "key": None, "result": None, "mtime_key": None,
    })
    game_projection: dict = field(default_factory=dict)
    sanitize_media_path: dict = field(default_factory=dict)
    file_probe: dict = field(default_factory=OrderedDict)

    # -- invalidation --------------------------------------------------------

    def _invalidate_all(
        self,
        *,
        bump_media: bool = False,
        bump_plugin: bool = False,
    ) -> None:
        """Atomically clear every cache dict, optionally bumping epoch counters.

        Lock acquisition order matches the original hand-written sequence to
        avoid introducing deadlocks with code that holds a single cache lock.
        """
        if bump_media:
            self.media += 1
            with MEDIA_EPOCH_LOCK:
                MEDIA_EPOCH["value"] += 1
        if bump_plugin:
            self.plugin += 1
            with PLUGIN_EPOCH_LOCK:
                PLUGIN_EPOCH["value"] += 1
        with _KNOWN_MEDIA_SET_LOCK:
            self.media_set.update({"key": None, "result": None, "mtime_key": None})
        with _GAME_PROJECTION_LOCK:
            self.game_projection.clear()
        with _SANITIZE_MEDIA_PATH_LOCK:
            self.sanitize_media_path.clear()
        # Keyed on settings *content* now, so this is not what makes the cache
        # correct -- a stale entry is unreachable, not merely present. Clearing
        # it here as well keeps the dict from accumulating one entry per distinct
        # platform-category configuration the user has ever saved.
        with _PLATFORM_CATEGORY_LOCK:
            _PLATFORM_CATEGORY_CACHE.clear()
        with PLUGIN_LIBRARY_LOCK:
            PLUGIN_LIBRARY_CACHE.update({"at": 0.0, "payload": None, "state_signature": None, "epoch": 0})
        with PUBLIC_STATE_LOCK:
            self.state.update({
                "signature": None, "payload": None, "raw": None,
                "raw_gzip": None, "games_by_id": None,
            })
        with PUBLIC_SETTINGS_LOCK:
            self.settings.update({"signature": None, "payload": None})
        with STATE_VIEW_LOCK:
            STATE_VIEW_CACHE.update({"signature": None, "state": None})
        # Facet cache epoch bump and clear
        try:
            FACET_CACHE.clear()
        except NameError:
            pass
        clear_file_probe_cache()


CACHE_EPOCH = CacheEpoch()

# -- module-level aliases (backward compat) ----------------------------------
# These point to the same dict objects owned by CACHE_EPOCH so that existing
# ``from pkg.state.cache import PUBLIC_STATE_CACHE`` imports keep working.
FILE_PROBE_CACHE = CACHE_EPOCH.file_probe
PLUGIN_LIBRARY_CACHE = {"at": 0.0, "payload": None, "state_signature": None, "epoch": 0}
PUBLIC_STATE_CACHE = CACHE_EPOCH.state
PUBLIC_SETTINGS_CACHE = CACHE_EPOCH.settings
_KNOWN_MEDIA_SET_CACHE = CACHE_EPOCH.media_set
_GAME_PROJECTION_CACHE = CACHE_EPOCH.game_projection
_SANITIZE_MEDIA_PATH_CACHE = CACHE_EPOCH.sanitize_media_path
STATE_VIEW_CACHE = {"signature": None, "state": None}


def bump_plugin_epoch():
    """Advance PLUGIN_EPOCH under PLUGIN_EPOCH_LOCK (NEW-PC-08)."""
    with PLUGIN_EPOCH_LOCK:
        PLUGIN_EPOCH["value"] += 1
        return PLUGIN_EPOCH["value"]


def bump_media_epoch():
    """Invalidate browser media caches by bumping the version suffix in media URLs."""
    CACHE_EPOCH._invalidate_all(bump_media=True)


def invalidate_state_cache():
    """Drop public-state and projection caches after an out-of-band file change."""
    CACHE_EPOCH._invalidate_all()


def public_settings(state=None):
    load_fn = _ns("load_state", load_state)
    state = state or load_fn()
    sig = openbox.STATE_STORE.signature()
    with PUBLIC_SETTINGS_LOCK:
        if sig and PUBLIC_SETTINGS_CACHE["signature"] == sig and PUBLIC_SETTINGS_CACHE["payload"] is not None:
            return PUBLIC_SETTINGS_CACHE["payload"]
    uncached_fn = _ns("_public_settings_uncached", _public_settings_uncached)
    result = uncached_fn(state)
    # Recheck signature after computing to avoid caching stale data under a new signature
    sig_after = openbox.STATE_STORE.signature()
    if sig_after == sig:
        with PUBLIC_SETTINGS_LOCK:
            PUBLIC_SETTINGS_CACHE.update({"signature": sig, "payload": result})
    return result


def _public_settings_uncached(state):
    from pkg.state.media_probe import sanitize_document_records

    data_parent = _ns("DATA", DATA).parent
    settings = state.get("settings", {})
    platform_documents = settings.get("platform_documents", {})
    if not isinstance(platform_documents, dict):
        platform_documents = {}
    return {
        "watch_folders": settings.get("watch_folders", []),
        "library_root": settings.get("library_root", ""),
        "path_mode": settings.get("path_mode", "absolute"),
        "screensaver_seconds": settings.get("screensaver_seconds", 90),
        "controller_map": settings.get("controller_map", {}),
        "controller_types": settings.get("controller_types", []),
        "integration_tokens": public_tokens(settings.get("integration_tokens", {})),
        "emulator_platform_settings": settings.get("emulator_platform_settings", {}),
        "keyboard_map": settings.get("keyboard_map", {}),
        "pointer_nav_enabled": settings.get("pointer_nav_enabled", True),
        "mouse_wheel_nav": settings.get("mouse_wheel_nav", True),
        "spinner_sensitivity": settings.get("spinner_sensitivity", 6),
        "bigbox_wheel_speed": settings.get("bigbox_wheel_speed", 1.0),
        "bigbox_back_hold_seconds": settings.get("bigbox_back_hold_seconds", 0.8),
        "battery_indicator": settings.get("battery_indicator", True),
        "bigbox_hidden_platforms": settings.get("bigbox_hidden_platforms", []),
        "bigbox_hidden_categories": settings.get("bigbox_hidden_categories", []),
        "bigbox_hidden_playlists": settings.get("bigbox_hidden_playlists", []),
        "theme": settings.get("theme", ""),
        "reader_theme": settings.get("reader_theme", "light"),
        "reader_spread": settings.get("reader_spread", "single"),
        "cover_model": settings.get("cover_model", "box"),
        "cover_model_by_platform": settings.get("cover_model_by_platform", {}),
        "model_rotation_lock": settings.get("model_rotation_lock", "free"),
        "model_back_by_platform": settings.get("model_back_by_platform", {}),
        "model_case_by_platform": settings.get("model_case_by_platform", {}),
        "model_rotation_lock_by_platform": settings.get("model_rotation_lock_by_platform", {}),
        "bigbox_video_controls": settings.get("bigbox_video_controls", True),
        "bigbox_video_volume": settings.get("bigbox_video_volume", 0.8),
        "bigbox_video_backdrop": settings.get("bigbox_video_backdrop", False),
        "bigbox_sounds_enabled": bool(settings.get("bigbox_sounds_enabled", True)),
        "bigbox_startup_video_loop": settings.get("bigbox_startup_video_loop", False),
        "ra_hardcore": bool(settings.get("ra_hardcore", False)),
        "platform_videos": settings.get("platform_videos", {}),
        "badge_visibility": settings.get("badge_visibility", ["favorite", "installed", "saves", "documents", "progress", "storefront", "achievements", "rating"]),
        "image_group": settings.get("image_group", "cover"),
        "image_group_by_platform": settings.get("image_group_by_platform", {}),
        "image_group_by_playlist": settings.get("image_group_by_playlist", {}),
        "cloud_folder": settings.get("cloud_folder", ""),
        "library_sync_enabled": settings.get("library_sync_enabled", False),
        "last_cloud_sync": settings.get("last_cloud_sync", ""),
        "last_cloud_sync_error": settings.get("last_cloud_sync_error", ""),
        "cloud_sync_beta": bool(settings.get("cloud_sync_beta", False)),
        "startup_commands": settings.get("startup_commands", []),
        "shutdown_commands": settings.get("shutdown_commands", []),
        "track_session_history": settings.get("track_session_history", True),
        "session_recap_enabled": settings.get("session_recap_enabled", True),
        "quick_resume_enabled": settings.get("quick_resume_enabled", True),
        "moments_autocapture": settings.get("moments_autocapture", True),
        "state_retention": settings.get("state_retention", 1),
        "backup_on_close": settings.get("backup_on_close", False),
        "save_backup_limit": settings.get("save_backup_limit", 10),
        "save_management_enabled": bool(settings.get("save_management_enabled", True)),
        "save_vault_enabled": bool(settings.get("save_vault_enabled", True)),
        "save_vault_keep": settings.get("save_vault_keep", 5),
        "save_vault_on_close": bool(settings.get("save_vault_on_close", False)),
        "save_vault_auto_days": settings.get("save_vault_auto_days", 0),
        "deals_enabled": bool(settings.get("deals_enabled", False)),
        "deals_poll_hours": settings.get("deals_poll_hours", 168),
        "deals_min_drop_pct": settings.get("deals_min_drop_pct", 10),
        "deals_store_cc": settings.get("deals_store_cc", "us"),
        "backup_auto_enabled": settings.get("backup_auto_enabled", False),
        "backup_auto_keep": settings.get("backup_auto_keep", AUTO_BACKUP_KEEP),
        "health_rescan": settings.get("health_rescan", "weekly"),
        "last_auto_backup": settings.get("last_auto_backup", ""),
        "progress_automation_enabled": settings.get("progress_automation_enabled", False),
        "progress_automation_play_minutes": settings.get("progress_automation_play_minutes", 30),
        "progress_automation_idle_days": settings.get("progress_automation_idle_days", 30),
        "welcome_completed": settings.get("welcome_completed", False),
        "auto_import_media_types": sorted(media_types_from_settings(settings)),
        "media_manifest_enabled": bool(settings.get("media_manifest_enabled", True)),
        "inspect_archives_on_import": bool(settings.get("inspect_archives_on_import", True)),
        "relink_moved_on_import": settings.get("relink_moved_on_import", "auto"),
        "media_download_limit": settings.get("media_download_limit", 0),
        "media_download_limit_per_group": settings.get("media_download_limit_per_group", 0),
        "metadata_provider_priority": settings.get("metadata_provider_priority", []),
        "plugin_metadata_priority": bool(settings.get("plugin_metadata_priority", False)),
        "memories_import_enabled": settings.get("memories_import_enabled", False),
        "memories_import_roots": settings.get("memories_import_roots", []),
        "steamgrid_enabled": settings.get("steamgrid_enabled", True),
        "steamgrid_key_configured": steamgrid_is_configured(),
        "region_priority": settings.get("region_priority", list(REGION_PRIORITY_DEFAULT)),
        "video_priority": settings.get("video_priority", ["video_snap", "video_theme", "video_trailer", "video_recording"]),
        "library_music": settings.get("library_music", ""),
        "video_bgm_mix": settings.get("video_bgm_mix", False),
        "bigbox_mode": settings.get("bigbox_mode", "stage"),
        "bigbox_start_at_launch": settings.get("bigbox_start_at_launch", False),
        "show_insights": settings.get("show_insights", True),
        "show_launch_badges": settings.get("show_launch_badges", True),
        "show_playlist_actions": settings.get("show_playlist_actions", True),
        "sidebar_sections": settings.get("sidebar_sections", ["search", "view", "filters", "platforms", "playlists", "explorer"]),
        "progress_values": settings.get("progress_values", ["Unplayed", "Playing", "Paused", "Beaten", "Completed", "Mastered", "Abandoned"]),
        "backlog_progress_suggest": bool(settings.get("backlog_progress_suggest", True)),
        "hidden_sidebar_sections": settings.get("hidden_sidebar_sections", []),
        "storefront_auto_import": settings.get("storefront_auto_import", {"steam": {"enabled": False, "platform": "", "include_uninstalled": False}, "heroic": {"enabled": False, "platform": "", "include_uninstalled": False}, "lutris": {"enabled": False, "platform": "", "include_uninstalled": False}, "gameyfin": {"enabled": False, "platform": "", "include_uninstalled": False}}),
        "auto_import_excluded_platforms": settings.get("auto_import_excluded_platforms", []),
        "emulator_update_checks": settings.get("emulator_update_checks", []),
        "obs_auto_attach": settings.get("obs_auto_attach", True),
        "obs_recording_path": settings.get("obs_recording_path", ""),
        "obs_replay_enabled": bool(settings.get("obs_replay_enabled", False)),
        "obs_websocket_url": settings.get("obs_websocket_url", ""),
        "household_stats_sharing": bool(settings.get("household_stats_sharing", False)),
        "museum_kiosk_enabled": bool(settings.get("museum_kiosk_enabled", False)),
        "museum_kiosk_pin_set": bool(settings.get("museum_kiosk_pin_hash")),
        "dynamic_play_button": settings.get("dynamic_play_button", True),
        "gameyfin_url": settings.get("gameyfin_url", ""),
        "gameyfin_username": settings.get("gameyfin_username", ""),
        "gameyfin_password_set": bool(settings.get("gameyfin_password")),
        "gameyfin_install_dir": settings.get("gameyfin_install_dir", ""),
        "gameyfin_provider": settings.get("gameyfin_provider", ""),
        "ludusavi_backup_path": settings.get("ludusavi_backup_path", ""),
        "save_tools": save_tool_status(),
        "platform_documents": {
            str(platform): sanitize_document_records(documents)
            for platform, documents in platform_documents.items()
        },
        "custom_field_defs": custom_field_defs(settings),
        "platform_categories": platform_categories(settings),
        "list_columns": settings.get("list_columns", list(LIST_COLUMNS_DEFAULT)),
        "library_view": settings.get("library_view", "grid"),
        "cover_grouping": settings.get("cover_grouping", "shape"),
        "locale": settings.get("locale", "en"),
        "font_family": settings.get("font_family", "system"),
        "currency": settings.get("currency", "USD"),
        "available_locales": AVAILABLE_LOCALES,
        "strings": strings_for(settings.get("locale", "en")),
        "attract_mode_seconds": settings.get("attract_mode_seconds", settings.get("screensaver_seconds", 90)),
        "bigbox_startup_video": settings.get("bigbox_startup_video", ""),
        "bigbox_shutdown_commands": settings.get("bigbox_shutdown_commands", []),
        "tray_enabled": settings.get("tray_enabled", False),
        "minimize_to_tray": settings.get("minimize_to_tray", False),
        "media_packs": list_media_packs(settings),
        "controller_prompt_hint": (
            "A Play · B Back · M Menu"
            if settings.get("controller_prompt_hint") is True
            else ""
            if settings.get("controller_prompt_hint") is False
            else str(settings.get("controller_prompt_hint") or "")
        ),
        "controller_prompt_pack": settings.get("controller_prompt_pack", "xbox"),
        "premium_features_free": True,
        "progress_on_first_play": settings.get("progress_on_first_play", "Playing"),
        "tracking_mode": settings.get("tracking_mode", "default"),
        "tracking_delay": settings.get("tracking_delay", 0),
        "tracking_frequency": settings.get("tracking_frequency", 2),
        "tracking_process_name": settings.get("tracking_process_name", ""),
        "apply_perf": settings.get("apply_perf", "auto"),
        "auto_close_store_clients": settings.get("auto_close_store_clients", False),
        "filter_presets": list_presets(state),
        "import_exclusions": list_exclusions(state),
        "emulator_scan_configs": list_scan_configs(state),
        "safe_mode": bool(os.environ.get("OPENBOX_SAFE_MODE")),
        "emumovies_configured": bool(load_emumovies_credentials(data_parent).get("username")),
        "version": VERSION,
        "appimage": bool(os.environ.get("APPIMAGE")),
        "gamescope_guest": is_gamescope_guest(force="--game-mode" in sys.argv),
        "gamescope_custom_presets": settings.get("gamescope_custom_presets", []),
        "gamescope_presets": list_gamescope_presets(settings.get("gamescope_custom_presets")),
        "mangohud_available": is_mangohud_available(),
        "gamescope_preset": settings.get("gamescope_preset", ""),
        "mangohud_enabled": settings.get("mangohud_enabled", False),
        "mood_match_enabled": settings.get("mood_match_enabled", False),
        "mood_match_bigbox": settings.get("mood_match_bigbox", False),
    }


def _public_state_signature():
    return (openbox.STATE_STORE.signature(), MEDIA_EPOCH["value"], PLUGIN_EPOCH["value"])


def _ra_cache_record(game_id, data_parent):
    """Read the small per-game RA projection used by auto-moment triggers."""
    game_id = str(game_id or "").strip()
    if not game_id:
        return {}
    path = Path(data_parent) / "cache" / "retroachievements" / f"{game_id}.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _achievement_source(name, earned, total, items=None, mastered=False):
    try:
        earned = max(0, int(earned))
        total = max(0, int(total))
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return None
    earned = min(earned, total)
    source = {
        "name": str(name or ""),
        "earned": earned,
        "total": total,
        "progress_pct": round(earned * 100.0 / total, 1),
        "mastered": bool(mastered) or earned >= total,
        "items": items if isinstance(items, list) else [],
    }
    return source


def _achievement_sources(game, ra_cache, data_parent, plugin_entry, overrides):
    """Merge RA, cached Steam, plugin caches, and manual corrections."""
    sources = {}
    if game.get("ra_game_id"):
        ra_source = _achievement_source(
            "RetroAchievements",
            ra_cache.get("earned", game.get("ra_achievements_earned", 0)),
            ra_cache.get("total", game.get("ra_achievements_total", 0)),
            ra_cache.get("achievements") or ra_cache.get("items"),
            ra_cache.get("mastered", game.get("ra_mastered", False)),
        )
        if ra_source is not None:
            ra_source["id"] = "retroachievements"
            sources["retroachievements"] = ra_source
    steam_app_id = str(game.get("steam_app_id") or "").strip()
    if steam_app_id:
        try:
            from pkg.parity.parity_steam_achievements import load_cache

            cached = load_cache(data_parent, steam_app_id, ttl=float("inf")) or {}
        except (ImportError, OSError, ValueError):
            cached = {}
        achievement = cached.get("achievement") if isinstance(cached, dict) else None
        if isinstance(achievement, dict):
            steam_source = _achievement_source(
                achievement.get("name") or "Steam",
                achievement.get("earned", 0),
                achievement.get("total", 0),
                achievement.get("items"),
            )
            if steam_source is not None:
                steam_source["id"] = "steam"
                sources["steam"] = steam_source
    if isinstance(plugin_entry, dict):
        for key, value in (plugin_entry.get("sources") or {}).items():
            if not isinstance(value, dict):
                continue
            plugin_source = _achievement_source(
                value.get("name", key), value.get("earned", 0), value.get("total", 0), value.get("items")
            )
            if plugin_source is not None:
                plugin_source["id"] = str(key)
                sources[str(key)] = plugin_source
    raw_overrides = overrides.get(str(game.get("game_id") or "")) if isinstance(overrides, dict) else {}
    if isinstance(raw_overrides, dict):
        for key, value in raw_overrides.items():
            if not isinstance(value, dict):
                continue
            source = sources.get(key) or {
                "name": key, "earned": 0, "total": 0, "progress_pct": 0.0,
                "mastered": False, "items": [], "id": key,
            }
            earned = value.get("earned", source.get("earned", 0))
            total = value.get("total", source.get("total", 0))
            try:
                total_value = int(total or 0)
            except (TypeError, ValueError):
                total_value = 0
            if total_value <= 0:
                sources.pop(key, None)
                continue
            corrected = _achievement_source(
                source.get("name", key), earned, total, source.get("items"), value.get("mastered", False)
            )
            if corrected is not None:
                corrected.update({"id": key, "manual": True})
                sources[key] = corrected
    return sources


def _projection_count_key(value):
    """Hashable stand-in for a sub-collection length in the projection cache key.

    ``len(game["memories"])`` used to raise ``TypeError`` for a library that
    stored a count (or any plugin-written non-list) where a list belongs, which
    took down the projection for every game in the request. Non-list values key
    on their type instead -- they all project to an empty list, so the looser key
    cannot collide with a list of the same length.
    """
    if isinstance(value, list):
        return ("len", len(value))
    return ("type", type(value).__name__)


def _safe_int(value, default=0):
    """``int(value)`` that never raises, for hostile persisted field values."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _project_game(game, index, media_set, save_indices, video_priority, settings, media_epoch,
                  plugin_stats=None, achievement_overrides=None):
    from pkg.state.media_probe import probe_path, sanitize_document_records, sanitize_media_path

    san_med = _ns("sanitize_media_path", sanitize_media_path)
    prb_pth = _ns("probe_path", probe_path)
    san_doc = _ns("sanitize_document_records", sanitize_document_records)
    med_cnt = _ns("_media_set_contains", _media_set_contains)
    game_id = game.get("game_id", "")
    data_parent = _ns("DATA", DATA).parent
    ra_game_id = game.get("ra_game_id", "")
    ra_cache = _ra_cache_record(game_id, data_parent) if ra_game_id else {}
    plugin_entry = (plugin_stats or {}).get(str(game_id), {}) if isinstance(plugin_stats, dict) else {}
    achievement_sources = _achievement_sources(
        game, ra_cache, data_parent, plugin_entry, achievement_overrides or {}
    )
    ra_cache_key = tuple(str(ra_cache.get(key, "")) for key in (
        "earned", "earned_hardcore", "total", "progress_pct", "mastered",
    ))

    ckey = (
        id(game), index, media_epoch,
        game.get("favorite"), game.get("hidden"), game.get("hide_in_bigbox"),
        game.get("last_played"), game.get("play_count"), game.get("playtime_seconds"),
        game.get("progress"), game.get("rating"), repr(game.get("notes")),
        game.get("resume_slot"),
        game.get("user_rating"), game.get("manual_playtime_seconds"),
        game.get("price_paid_cents"), game.get("price_currency"),
        game.get("gog_id"), game.get("ea_id"), game.get("ubisoft_id"),
        repr(game.get("manual_sessions")),
        game.get("name"), game.get("path"), game.get("cover"), game.get("background"),
        game.get("platform"), index in save_indices,
        game.get("manual_entry"),
        game.get("launch_confirm"),
        game.get("gamescope_preset"),
        tuple(sorted((str(key), str(value)) for key, value in game.get("launch_env").items())) if isinstance(game.get("launch_env"), dict) else (),
        game_id, ra_game_id, ra_cache_key,
        repr(achievement_sources), repr(plugin_entry),
        game.get("ra_achievements_earned"), game.get("ra_achievements_earned_hardcore"),
        game.get("ra_achievements_total"), game.get("ra_progress_pct"), game.get("ra_mastered"),
        _projection_count_key(game.get("memories")),
        _projection_count_key(game.get("moments")),
        _projection_count_key(game.get("clips")),
    )
    cached = None
    try:
        with _GAME_PROJECTION_LOCK:
            cached = _GAME_PROJECTION_CACHE.get(ckey)
    except TypeError:
        # An unhashable value where a scalar belongs (a list in ``favorite``, a
        # dict in ``user_rating``) means "cannot cache this game", not "fail the
        # request". Project it fresh and skip the store below.
        ckey = None
    if cached is not None:
        return cached

    cov = san_med(game.get("cover", ""))
    bg = san_med(game.get("background", ""))
    logo = san_med(game.get("clear_logo", ""))
    fanart = san_med(game.get("fanart", ""))
    banner = san_med(game.get("banner", ""))
    icon = san_med(game.get("icon", ""))
    bback = san_med(game.get("box_back", ""))
    bspine = san_med(game.get("box_spine", ""))
    b3d = san_med(game.get("box_3d", ""))
    tscreen = san_med(game.get("title_screen", ""))
    cfront = san_med(game.get("cart_front", ""))
    cback = san_med(game.get("cart_back", ""))
    disc = san_med(game.get("disc", ""))
    ad = san_med(game.get("advertisement", ""))
    man = san_med(game.get("manual", ""))
    poster = san_med(game.get("poster", ""))
    square = san_med(game.get("square", ""))
    mus = san_med(game.get("music", ""))

    has_cov = med_cnt(media_set, cov)
    vfield, vpath = active_video(dict(game), video_priority)
    vpath_clean = san_med(vpath) if vpath else ""
    if not vpath_clean:
        vfield = ""

    raw_path = game.get("path", "")
    shelf_entry = bool(game.get("manual_entry"))
    path_exists = prb_pth(str(raw_path), file_only=False) if raw_path else False
    if "store_installed" in game:
        store_installed = bool(game["store_installed"])
    elif str(game.get("steam_app_id") or "") and str(game.get("install_dir") or ""):
        store_installed = path_exists and prb_pth(str(game["install_dir"]), file_only=False)
    else:
        store_installed = path_exists

    def ra_int(key, fallback=0):
        try:
            return int(ra_cache.get(key, fallback) or 0)
        except (TypeError, ValueError):
            return int(fallback or 0)

    try:
        ra_progress_pct = float(ra_cache.get("progress_pct", game.get("ra_progress_pct", 0)) or 0)
    except (TypeError, ValueError):
        ra_progress_pct = 0.0
    steam_id = game.get("steam_app_id", "")
    heroic_id = game.get("heroic_app_id", "")
    lutris_id = game.get("lutris_id", "")
    gameyfin_id = game.get("gameyfin_id", "")
    store_catalog = bool(game.get("store_catalog"))
    store_backed = bool(store_catalog or game.get("steam_app_id") or game.get("heroic_app_id") or game.get("gameyfin_id"))
    playable = bool((store_installed if store_backed else (path_exists or store_installed))) and not shelf_entry
    raw_price = game.get("price_paid_cents")
    price_paid_cents = raw_price if isinstance(raw_price, int) and not isinstance(raw_price, bool) and raw_price >= 0 else None
    price_currency = str(game.get("price_currency") or "").strip().upper() if price_paid_cents is not None else ""

    alt = game.get("alternate_names", [])
    if not isinstance(alt, list):
        alt = [n.strip() for n in str(alt or "").split(";") if n.strip()]

    custom = game.get("custom_fields", {})
    if not isinstance(custom, dict):
        custom = {}

    tags = game.get("tags", [])
    if not isinstance(tags, list):
        tags = []

    # F4 backlog fields: personal star rating, manual playtime, dated notes.
    # Notes migrate from the legacy single string on read; absent fields
    # project to their defaults so old libraries load unchanged.
    from catalog import normalize_manual_sessions, normalize_notes
    note_entries = _ns("normalize_notes", normalize_notes)(game.get("notes"))
    manual_sessions = _ns("normalize_manual_sessions", normalize_manual_sessions)(game.get("manual_sessions"))
    try:
        manual_seconds = sum(entry["seconds"] for entry in manual_sessions)
    except (TypeError, ValueError):
        manual_seconds = 0
    try:
        user_rating = int(game.get("user_rating") or 0)
    except (TypeError, ValueError):
        user_rating = 0
    user_rating = max(0, min(5, user_rating))
    try:
        observed_seconds = int(game.get("playtime_seconds") or 0)
    except (TypeError, ValueError):
        observed_seconds = 0
    plugin_seconds = plugin_entry.get("playtime_seconds", 0) if isinstance(plugin_entry, dict) else 0
    if not isinstance(plugin_seconds, int) or isinstance(plugin_seconds, bool) or plugin_seconds < 0:
        plugin_seconds = 0
    display_playtime = max(0, observed_seconds, plugin_seconds)
    last_played = str(game.get("last_played") or "")
    plugin_last_played = str(plugin_entry.get("last_played") or "") if isinstance(plugin_entry, dict) else ""
    if plugin_last_played:
        from pkg.platform_compat import parse_utc_instant

        pl_dt = parse_utc_instant(plugin_last_played)
        cur_dt = parse_utc_instant(last_played) if last_played else None
        if pl_dt is not None and (cur_dt is None or pl_dt > cur_dt):
            last_played = plugin_last_played
        elif pl_dt is None and not last_played:
            last_played = plugin_last_played

    documents = san_doc(game.get("documents", []))
    raw_screenshots = game.get("screenshots", [])
    if not isinstance(raw_screenshots, list):
        raw_screenshots = []
    screenshots = [safe_path for p in raw_screenshots for safe_path in [san_med(p)] if safe_path]
    available_screenshots = [i for i, p in enumerate(screenshots) if med_cnt(media_set, p)]

    raw_memories = game.get("memories", [])
    if not isinstance(raw_memories, list):
        raw_memories = []
    memories = []
    for memory in raw_memories:
        if not isinstance(memory, dict):
            continue
        safe_memory_path = san_med(memory.get("path"))
        if not safe_memory_path:
            continue
        memories.append({
            "path": safe_memory_path,
            "sha256": str(memory.get("sha256") or ""),
            "bytes": _safe_int(memory.get("bytes") or 0),
            "source": str(memory.get("source") or ""),
            "taken_at": str(memory.get("taken_at") or ""),
            "imported_at": str(memory.get("imported_at") or ""),
        })

    raw_moments = game.get("moments", [])
    if not isinstance(raw_moments, list):
        raw_moments = []
    moments_count = sum(1 for moment in raw_moments if isinstance(moment, dict))

    raw_clips = game.get("clips", [])
    if not isinstance(raw_clips, list):
        raw_clips = []
    clips = []
    for clip in raw_clips[-100:]:
        if not isinstance(clip, dict):
            continue
        safe_clip_path = san_med(clip.get("path"))
        if not safe_clip_path:
            continue
        clips.append({
            "path": safe_clip_path,
            "clip_id": str(clip.get("clip_id") or ""),
            "created_at": str(clip.get("created_at") or ""),
            "launch_id": str(clip.get("launch_id") or ""),
            "title": str(clip.get("title") or "Replay clip"),
            "source": str(clip.get("source") or ""),
            "fallback": bool(clip.get("fallback")),
        })

    platform = str(game.get("platform", ""))
    max_cat = _ns("_PLATFORM_CATEGORY_MAX", _PLATFORM_CATEGORY_MAX)
    with _PLATFORM_CATEGORY_LOCK:
        cat_key = (platform, _platform_category_fingerprint(settings))
        platform_cat = _PLATFORM_CATEGORY_CACHE.get(cat_key)
        if platform_cat is None:
            platform_cat = category_for_platform(platform, settings)
            if len(_PLATFORM_CATEGORY_CACHE) >= max_cat:
                _PLATFORM_CATEGORY_CACHE.clear()
            _PLATFORM_CATEGORY_CACHE[cat_key] = platform_cat

    proj = {
        "name": game.get("name", ""),
        "platform": platform,
        "genre": game.get("genre", ""),
        "year": game.get("year", ""),
        "developer": game.get("developer", ""),
        "publisher": game.get("publisher", ""),
        "series": game.get("series", ""),
        "collection": game.get("collection", ""),
        "description": game.get("description", ""),
        "path": raw_path,
        "manual_entry": shelf_entry,
        "entry_type": "shelf" if shelf_entry else "playable",
        "playable": playable,
        "steam_installable": bool(steam_id) and not store_installed,
        "steam_repairable": bool(steam_id) and store_installed,
        "launch": game.get("launch", ""),
        "launch_profile": game.get("launch_profile", ""),
        "gamescope_preset": game.get("gamescope_preset", ""),
        "launch_env": {str(k): str(v) for k, v in game.get("launch_env").items()} if isinstance(game.get("launch_env"), dict) else {},
        "cover": cov,
        "background": bg,
        "clear_logo": logo,
        "fanart": fanart,
        "banner": banner,
        "icon": icon,
        "box_back": bback,
        "box_spine": bspine,
        "box_3d": b3d,
        "title_screen": tscreen,
        "cart_front": cfront,
        "cart_back": cback,
        "disc": disc,
        "advertisement": ad,
        "manual": man,
        "source": game.get("source", ""),
        "cover_model": game.get("cover_model", ""),
        "steam_app_id": steam_id,
        "lutris_id": lutris_id,
        "gog_id": game.get("gog_id", ""),
        "ea_id": game.get("ea_id", ""),
        "ubisoft_id": game.get("ubisoft_id", ""),
        "install_dir": game.get("install_dir", ""),
        "import_batch_id": game.get("import_batch_id", ""),
        "heroic_app_id": heroic_id,
        "rom_name": game.get("rom_name", ""),
        "clone_of": game.get("clone_of", ""),
        "set_type": game.get("set_type", ""),
        "ra_game_id": game.get("ra_game_id", ""),
        "ra_achievements_earned": ra_int("earned", game.get("ra_achievements_earned", 0)),
        "ra_achievements_earned_hardcore": ra_int("earned_hardcore", game.get("ra_achievements_earned_hardcore", 0)),
        "ra_achievements_total": ra_int("total", game.get("ra_achievements_total", 0)),
        "ra_progress_pct": ra_progress_pct,
        "ra_mastered": bool(ra_cache.get("mastered", game.get("ra_mastered", False))),
        "ra_hash": game.get("ra_hash", ""),
        "launchbox_db_id": game.get("launchbox_db_id", ""),
        "archive_member": game.get("archive_member", ""),
        "video": san_med(game.get("video", "")),
        "music": mus,
        "video_snap": san_med(game.get("video_snap", "")),
        "video_theme": san_med(game.get("video_theme", "")),
        "video_trailer": san_med(game.get("video_trailer", "")),
        "video_recording": san_med(game.get("video_recording", "")),
        "progress": game.get("progress", ""),
        "rating": game.get("rating", ""),
        "notes": note_entries,
        "user_rating": user_rating,
        "price_paid_cents": price_paid_cents,
        "price_currency": price_currency,
        "manual_playtime_seconds": manual_seconds,
        "manual_sessions": manual_sessions,
        "total_playtime_seconds": display_playtime + manual_seconds,
        "region": game.get("region", ""),
        "play_mode": game.get("play_mode", ""),
        "sort_title": game.get("sort_title", ""),
        "added_at": game.get("added_at", ""),
        "alternate_names": alt,
        "max_players": game.get("max_players", ""),
        "wikipedia_url": game.get("wikipedia_url", ""),
        "video_url": game.get("video_url", ""),
        "hide_in_bigbox": bool(game.get("hide_in_bigbox")),
        "esrb": game.get("esrb", ""),
        "broken": bool(game.get("broken")),
        "portable": bool(game.get("portable")),
        "controller_support": game.get("controller_support", ""),
        "disc_count": game.get("disc_count", ""),
        "gameyfin_id": gameyfin_id,
        "gameyfin_provider": game.get("gameyfin_provider", ""),
        "store_catalog": store_catalog,
        "store_installed": store_installed,
        "owned": bool(game.get("owned") or store_catalog or steam_id or heroic_id or lutris_id or gameyfin_id),
        "tracking_mode": game.get("tracking_mode", ""),
        "tracking_delay": game.get("tracking_delay", ""),
        "tracking_frequency": game.get("tracking_frequency", ""),
        "tracking_process_name": game.get("tracking_process_name", ""),
        "igdb_id": game.get("igdb_id", ""),
        "id": index,
        "game_id": game_id,
        "favorite": bool(game.get("favorite")),
        "hidden": bool(game.get("hidden")),
        "last_played": last_played,
        "play_count": game.get("play_count", 0),
        "playtime_seconds": display_playtime,
        "time_to_beat_hours": game.get("time_to_beat_hours"),
        "path_exists": path_exists,
        "has_cover": has_cov,
        "has_background": med_cnt(media_set, bg),
        "has_clear_logo": med_cnt(media_set, logo),
        "has_fanart": med_cnt(media_set, fanart),
        "has_banner": med_cnt(media_set, banner),
        "has_icon": med_cnt(media_set, icon),
        "has_box_back": med_cnt(media_set, bback),
        "has_box_spine": med_cnt(media_set, bspine),
        "has_box_3d": med_cnt(media_set, b3d),
        "has_title_screen": med_cnt(media_set, tscreen),
        "has_cart_front": med_cnt(media_set, cfront),
        "has_cart_back": med_cnt(media_set, cback),
        "has_disc": med_cnt(media_set, disc),
        "has_advertisement": med_cnt(media_set, ad),
        "has_poster": med_cnt(media_set, poster),
        "has_square": med_cnt(media_set, square),
        "has_manual": med_cnt(media_set, man),
        "has_video": bool(vpath_clean),
        "active_video_field": vfield,
        "has_music": med_cnt(media_set, mus),
        "has_saves": index in save_indices or bool(game.get("save_paths")),
        "has_documents": bool(documents),
        "has_versions": bool(game.get("versions")),
        "has_achievements": bool(achievement_sources),
        "achievement_sources": achievement_sources,
        "has_highscores": bool(game.get("rom_name")) and platform.casefold() in {"arcade", "mame", "finalburn neo"},
        "has_missing_media": not has_cov,
        "extract_archive": bool(game.get("extract_archive")),
        "launch_confirm": bool(game.get("launch_confirm")),
        "applications": game.get("applications", []),
        "versions": game.get("versions", []),
        "documents": documents,
        "save_paths": game.get("save_paths", []),
        "screenshots": screenshots,
        "available_screenshots": available_screenshots,
        "memories": memories,
        "has_memories": bool(memories),
        "moments_count": moments_count,
        "has_moments": moments_count > 0,
        "clips": clips,
        "has_clips": bool(clips),
        "custom_fields": custom,
        "resume_slot": str(game.get("resume_slot") or ""),
        "platform_category": platform_cat,
        "tags": tags,
        "installable": bool(gameyfin_id) and not store_installed,
        "legacy_game_ids": list(game.get("legacy_game_ids", [])) if isinstance(game.get("legacy_game_ids"), list) else [],
    }
    max_proj = _ns("_GAME_PROJECTION_MAX", _GAME_PROJECTION_MAX)
    if ckey is not None:
        with _GAME_PROJECTION_LOCK:
            if len(_GAME_PROJECTION_CACHE) >= max_proj:
                _GAME_PROJECTION_CACHE.clear()
            _GAME_PROJECTION_CACHE[ckey] = proj
    return proj


def _discovery_with_plugins(games, data_parent):
    """Built-in discovery lists plus enabled plugin-defined lists."""
    payload = discovery_lists(games)
    names = {}
    try:
        from plugins import list_plugins
        from pkg.parity.parity_plugin_discovery import fetch_plugin_discovery

        for manifest in list_plugins(Path(data_parent) / "plugins"):
            if not manifest.get("valid") or not manifest.get("enabled"):
                continue
            capabilities = manifest.get("capabilities") or {}
            if not isinstance(capabilities.get("discovery"), dict):
                continue
            extra = fetch_plugin_discovery(manifest["id"], games, plugins_dir=Path(data_parent) / "plugins")
            payload.update(extra.get("lists") or {})
            names.update(extra.get("names") or {})
    except (ImportError, OSError, ValueError):
        pass
    if names:
        payload["discovery_names"] = names
    return payload


def _source_labels(games):
    """Map raw source ids to their display names for badges and audit views."""
    labels = {"Local": "Local"}
    for game in games:
        if not isinstance(game, dict):
            continue
        source = str(game.get("source") or "").strip()
        if not source:
            continue
        labels[source] = str(game.get("plugin_source_name") or source)
    return labels


def _filter_plugin_storefront_games(games, data_parent):
    """Hide games imported by a storefront plugin that is no longer enabled."""
    tagged = [game for game in games if isinstance(game, dict) and game.get("plugin_source")]
    if not tagged:
        return games
    from plugins import list_plugins

    root = Path(data_parent) / "plugins"
    try:
        enabled = {
            str(manifest.get("id"))
            for manifest in list_plugins(root)
            if manifest.get("valid") and manifest.get("enabled")
        }
    except (OSError, ValueError):
        return games
    return [
        game for game in games
        if not (isinstance(game, dict) and game.get("plugin_source")
                and str(game.get("plugin_source")) not in enabled)
    ]


def _build_public_state():
    state_lock = _ns("STATE_LOCK", STATE_LOCK)
    load_ro = _ns("load_state_readonly", load_state_readonly)
    build_known = _ns("_build_known_media_set", _build_known_media_set)
    proj_game = _ns("_project_game", _project_game)
    pub_settings = _ns("public_settings", public_settings)
    run_pl = _ns("run_plugins", run_plugins)
    data_parent = _ns("DATA", DATA).parent

    with state_lock:
        state = _ns("load_state", load_state)() if "load_state" in globals() else load_ro()
        state_signature = openbox.STATE_STORE.signature()
    raw_games = _filter_plugin_storefront_games(state["games"], data_parent)
    # Indices below are positions in ``raw_games``, so the save scan has to see
    # the same list or ``has_saves`` lands on the wrong games.
    save_indices = set(games_with_saves(raw_games))
    media_set = build_known()
    video_priority = state.get("settings", {}).get("video_priority")
    settings = state.get("settings", {})
    media_epoch = MEDIA_EPOCH["value"]
    try:
        from pkg.parity.parity_plugin_stats import load_plugin_stats

        plugin_stats = load_plugin_stats(data_parent)
    except (ImportError, OSError, ValueError):
        plugin_stats = {}
    achievement_overrides = state.get("achievement_overrides") or {}

    games = [
        proj_game(
            game, index, media_set, save_indices, video_priority, settings, media_epoch,
            plugin_stats, achievement_overrides,
        )
        for index, game in enumerate(raw_games)
    ]
    decorated = games
    if not os.environ.get("OPENBOX_SAFE_MODE"):
        now = time.monotonic()
        cached = PLUGIN_LIBRARY_CACHE
        hit = None
        spawn_refresh = None
        with PLUGIN_LIBRARY_LOCK:
            epoch = PLUGIN_EPOCH["value"]
            if (
                cached["payload"] is not None
                and cached.get("state_signature") == state_signature
                and cached.get("epoch") == epoch
            ):
                # Return cached result immediately; refresh in background if stale
                hit = cached["payload"]
                if now - cached["at"] >= PLUGIN_LIBRARY_TTL and not _PLUGIN_REFRESH_IN_PROGRESS["value"]:
                    _PLUGIN_REFRESH_IN_PROGRESS["value"] = True
                    refresh_games = games
                    refresh_signature = state_signature
                    refresh_epoch = epoch

                    def _refresh_plugins(games_snapshot=refresh_games, expected_signature=refresh_signature, expected_epoch=refresh_epoch):
                        try:
                            fresh = run_pl(data_parent / "plugins", "library", {"games": games_snapshot})
                            with state_lock:
                                if openbox.STATE_STORE.signature() != expected_signature:
                                    return
                                with PLUGIN_LIBRARY_LOCK:
                                    if PLUGIN_EPOCH["value"] != expected_epoch:
                                        return
                                    with PLUGIN_EPOCH_LOCK:
                                        PLUGIN_EPOCH["value"] += 1
                                        fresh_epoch = PLUGIN_EPOCH["value"]
                                    PLUGIN_LIBRARY_CACHE.update({
                                        "at": time.monotonic(),
                                        "payload": fresh,
                                        "state_signature": expected_signature,
                                        "epoch": fresh_epoch,
                                    })
                            with PUBLIC_STATE_LOCK:
                                PUBLIC_STATE_CACHE.update({"signature": None, "payload": None, "raw": None, "raw_gzip": None, "games_by_id": None})
                        except Exception:
                            LOGGER.exception("Background plugin refresh failed")
                        finally:
                            with PLUGIN_LIBRARY_LOCK:
                                _PLUGIN_REFRESH_IN_PROGRESS["value"] = False

                    def _spawn_refresh_thread(target=_refresh_plugins):
                        # A bare Thread starts with an empty context, so the
                        # plugin host would see BUILDING_PUBLIC_STATE as False
                        # and a library-service hook could recurse back into
                        # public_state(). Run with the caller's context.
                        context = contextvars.copy_context()
                        threading.Thread(
                            target=context.run, args=(target,), name="plugin-library-refresh", daemon=True,
                        ).start()

                    spawn_refresh = _spawn_refresh_thread
        # Never call run_plugins() while holding PLUGIN_LIBRARY_LOCK: the plugin
        # host acquires STATE_LOCK, and the refresh thread above takes the two
        # locks in the opposite order, which is a lock-order inversion.
        if spawn_refresh is not None:
            spawn_refresh()
        if hit is not None:
            result = hit
        else:
            # First call or changed state: block and populate cache
            result = run_pl(data_parent / "plugins", "library", {"games": games})
            with PLUGIN_LIBRARY_LOCK:
                cached.update({"at": now, "payload": result, "state_signature": state_signature, "epoch": epoch})
        decorated = result.get("games", games) if isinstance(result, dict) else games
    if isinstance(decorated, list) and len(decorated) == len(games) and all(isinstance(game, dict) for game in decorated):
        games = decorated
        for index, game in enumerate(games):
            game["id"] = index
            source = raw_games[index] if index < len(raw_games) else {}
            game.setdefault("game_id", source.get("game_id", "") if isinstance(source, dict) else "")
    # Importer plugins (F1d): merge `library_source` games with plugin-
    # namespaced ids and provenance. Runs on every build, so disabling or
    # removing a plugin drops its games on the next rebuild.
    if not os.environ.get("OPENBOX_SAFE_MODE"):
        games = merge_library_source_games(games, data_parent)
    from handlers.pins import sanitize_continue_shelf

    return {
        "games": games,
        "playlists": state.get("playlists", []),
        "filter_presets": list_presets(state),
        "smart_collections": list_collections(state),
        "ra_configured": bool(load_ra_credentials(data_parent)),
        "ra_hardcore": bool(settings.get("ra_hardcore", False)),
        "settings": pub_settings(state),
        "continue_shelf": sanitize_continue_shelf(state),
        "discovery": _discovery_with_plugins(raw_games, data_parent),
        "media_epoch": media_epoch,
        "startup_errors": list(_ns("STARTUP_ERRORS", []))[:20],
        "source_labels": _source_labels(raw_games),
    }


def _public_state_cached():
    build_pub = _ns("_build_public_state", _build_public_state)
    with PUBLIC_STATE_LOCK:
        signature = _public_state_signature()
        if PUBLIC_STATE_CACHE["raw"] is not None and PUBLIC_STATE_CACHE["signature"] == signature:
            return dict(PUBLIC_STATE_CACHE)
    token = BUILDING_PUBLIC_STATE.set(True)
    try:
        payload = build_pub()
    finally:
        BUILDING_PUBLIC_STATE.reset(token)
    raw = json.dumps(payload).encode()
    raw_gzip = gzip.compress(raw) if len(raw) >= GZIP_THRESHOLD else raw
    games_by_id = {}
    for game in payload["games"]:
        gid = str(game.get("game_id") or "")
        if gid:
            games_by_id[gid] = game
        for leg_id in game.get("legacy_game_ids", []):
            if leg_id:
                games_by_id[str(leg_id)] = game
        games_by_id[str(game.get("id"))] = game
    snapshot = {
        "signature": signature,
        "payload": payload,
        "raw": raw,
        "raw_gzip": raw_gzip,
        "games_by_id": games_by_id,
    }
    with PUBLIC_STATE_LOCK:
        current_sig = _public_state_signature()
        if PUBLIC_STATE_CACHE["raw"] is not None and PUBLIC_STATE_CACHE["signature"] == current_sig:
            return dict(PUBLIC_STATE_CACHE)
        if signature == current_sig:
            PUBLIC_STATE_CACHE.update(snapshot)
        return snapshot


def public_state():
    """Return the full library projection, cached until library state changes."""
    cached_fn = _ns("_public_state_cached", _public_state_cached)
    return cached_fn()["payload"]


def public_state_bytes():
    """Return the serialized library projection, cached until library state changes."""
    cached_fn = _ns("_public_state_cached", _public_state_cached)
    return cached_fn()["raw"]


def public_state_etag():
    """Stable ETag for the library projection, derived from its signature."""
    signature = _public_state_signature()
    stat = signature[0] or (0, 0, 0)
    return f'"{stat[0]:x}-{stat[1]:x}-{signature[1]}-{signature[2]}"'


def load_state_view():
    """Read-only library snapshot reused across requests until the file changes."""
    load_safe = _ns("load_state_readonly", load_state_readonly)
    with STATE_VIEW_LOCK:
        signature = openbox.STATE_STORE.signature()
        if STATE_VIEW_CACHE["state"] is not None and STATE_VIEW_CACHE["signature"] == signature:
            return copy.deepcopy(STATE_VIEW_CACHE["state"])
    raw = load_safe()
    detached = copy.deepcopy(dict(raw))
    with STATE_VIEW_LOCK:
        if STATE_VIEW_CACHE["state"] is not None and STATE_VIEW_CACHE["signature"] == signature:
            return copy.deepcopy(STATE_VIEW_CACHE["state"])
        STATE_VIEW_CACHE.update({"signature": signature, "state": detached})
        return copy.deepcopy(detached)


def transact_state(mutator):
    """Run one read-modify-write transaction under the local and process lock."""
    state_lock = _ns("STATE_LOCK", STATE_LOCK)
    upd_res = _ns("update_state_with_result", update_state_with_result)

    with state_lock:
        result = upd_res(mutator)
    CACHE_EPOCH._invalidate_all()
    clear_discovery_cache()
    # The write invalidates the projection and queues a debounced rebuild on
    # a background thread. Reads that arrive before it lands answer from the
    # canonical JSON state instead of waiting.
    SQLITE_READ_MODEL.invalidate()
    SQLITE_READ_MODEL.schedule_rebuild()
    return result
