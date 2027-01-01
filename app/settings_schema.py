"""Settings key registry: one source of truth for keys in state["settings"].

Unknown keys are dropped on save; when adding a setting, add it here and validate it in _save_settings_locked.
"""

KNOWN_SETTINGS = {
    # watch folders and import
    "watch_folders",
    "storefront_auto_import",
    "auto_import_excluded_platforms",
    "emulator_update_checks",
    "emulator_scan_configs",
    "import_exclusions",
    "inspect_archives_on_import",
    "relink_moved_on_import",
    "memories_import_enabled",
    "memories_import_roots",
    "steamgrid_enabled",
    "steamgrid_key_configured",
    # launch and sessions
    "track_session_history",
    "session_recap_enabled",
    "quick_resume_enabled",
    "moments_autocapture",
    "state_retention",
    "tracking_mode",
    "tracking_delay",
    "tracking_frequency",
    "tracking_process_name",
    "progress_values",
    "progress_automation_enabled",
    "progress_automation_play_minutes",
    "progress_automation_idle_days",
    "progress_on_first_play",
    "backlog_progress_suggest",
    "auto_close_store_clients",
    "apply_perf",
    # library presentation
    "library_view",
    "cover_grouping",
    "list_columns",
    "list_sort",
    "list_sort_dir",
    "image_group",
    "image_group_by_platform",
    "reader_theme",
    "reader_spread",
    "cover_model",
    "cover_model_by_platform",
    "model_rotation_lock",
    "model_back_by_platform",
    "model_case_by_platform",
    "model_rotation_lock_by_platform",
    "image_group_by_playlist",
    "badge_visibility",
    "hidden_sidebar_sections",
    "sidebar_sections",
    "theme",
    "theme_by_platform",
    "platform_categories",
    "platform_documents",
    "platform_videos",
    "custom_field_defs",
    "filter_presets",
    # library storage: portable paths and the media manifest
    "library_root",
    "path_mode",
    "media_manifest_enabled",
    # media and metadata
    "media_download_limit",
    "media_download_limit_per_group",
    "metadata_provider_priority",
    "plugin_metadata_priority",
    "auto_import_media_types",
    "region_priority",
    "video_priority",
    "library_music",
    "video_bgm_mix",
    "active_media_packs",
    # automatic post-import scrape (Flagship 2): master toggle plus per-provider
    # opt-ins. Online providers stay off unless explicitly opted in.
    "scrape_after_import",
    "scrape_screenscraper_enabled",
    "scrape_igdb_enabled",
    "scrape_steamgrid_enabled",
    "retroachievements_enabled",
    # big box and display
    "bigbox_mode",
    "bigbox_quick",
    "bigbox_start_at_launch",
    "bigbox_startup_video",
    "bigbox_startup_video_loop",
    "bigbox_video_controls",
    "bigbox_video_volume",
    "bigbox_video_backdrop",
    "bigbox_sounds_enabled",
    "bigbox_shutdown_commands",
    "attract_mode_seconds",
    "screensaver_seconds",
    "locale",
    "currency",
    "font_family",
    # commands
    "startup_commands",
    "shutdown_commands",
    # backup and cloud
    "backup_on_close",
    "save_backup_limit",
    "save_management_enabled",
    "save_vault_enabled",
    "save_vault_keep",
    "save_vault_on_close",
    "save_vault_auto_days",
    "ra_hardcore",
    "deals_enabled",
    "deals_poll_hours",
    "deals_min_drop_pct",
    "deals_store_cc",
    "backup_auto_enabled",
    "backup_auto_keep",
    "last_auto_backup",
    "cloud_folder",
    "library_sync_enabled",
    "library_journal_enabled",
    "last_cloud_sync",
    "last_health_rescan",
    "last_update_check",
    # integrations
    "obs_auto_attach",
    "obs_recording_path",
    "obs_replay_enabled",
    "obs_websocket_url",
    "obs_websocket_password",
    "obs_websocket_timeout",
    "gameyfin_url",
    "gameyfin_username",
    "gameyfin_password",
    "gameyfin_password_set",
    "gameyfin_provider",
    "gameyfin_install_dir",
    "ludusavi_backup_path",
    # webhooks
    "webhooks",
    "webhook_attempts",
    "webhook_timeout",
    # controller prompts and mapping
    "controller_map",
    "controller_types",
    "integration_tokens",
    "emulator_platform_settings",
    "controller_prompt_hint",
    "pointer_nav_enabled",
    "mouse_wheel_nav",
    "spinner_sensitivity",
    "keyboard_map",
    "bigbox_wheel_speed",
    "bigbox_back_hold_seconds",
    "battery_indicator",
    "bigbox_hidden_platforms",
    "bigbox_hidden_categories",
    "bigbox_hidden_playlists",
    "controller_prompt_pack",
    "gamescope_preset",
    "gamescope_custom_presets",
    "mangohud_enabled",
    # window and tray
    "tray_enabled",
    "minimize_to_tray",
    # onboarding
    "welcome_completed",
    # misc UI toggles
    "show_playlist_actions",
    # library health (Flagship 8)
    "health_rescan",
    "dynamic_play_button",
    "gamescope_guest",
    "show_insights",
    "show_launch_badges",
    "mood_match_enabled",
    "mood_match_bigbox",
    "party_queue",
    "party_players",
    "party_index",
    "household_stats_sharing",
    "museum_kiosk_enabled",
    "museum_kiosk_pin_hash",
}


RELINK_MODES = ("auto", "ask", "off")
DEFAULT_INSPECT_ARCHIVES_ON_IMPORT = True
DEFAULT_RELINK_MOVED_ON_IMPORT = "auto"


def normalize_relink_mode(value):
    """Normalize relink_moved_on_import values, defaulting unknown values to 'auto'."""
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in RELINK_MODES:
            return normalized
    return DEFAULT_RELINK_MOVED_ON_IMPORT


def sanitize_settings(settings):
    """Return a copy of settings containing only known keys; unknown keys are dropped (names returned)."""
    if not isinstance(settings, dict):
        return {}, []
    dropped = [key for key in settings if key not in KNOWN_SETTINGS]
    return {key: value for key, value in settings.items() if key in KNOWN_SETTINGS}, dropped


def prune_unknown_settings(state):
    """One-time jumble cleanup: drop unknown keys from stored state["settings"].

    Returns the sorted list of removed key names. Never touches known keys.
    """
    if not isinstance(state, dict):
        return []
    settings = state.get("settings")
    if not isinstance(settings, dict):
        return []
    removed = sorted(key for key in settings if key not in KNOWN_SETTINGS)
    for key in removed:
        del settings[key]
    return removed
