//! Cross-platform OS shims for Linux, macOS, and Windows (sole crate permitted `unsafe` FFI).
//! Mirrors `pkg/platform_compat.py`.

pub mod battery;
pub mod features;
pub mod lock;
pub mod paths;
pub mod process;
pub mod shell;
pub mod storefronts;

pub use battery::{BatteryStatus, battery_status, parse_pmset_battery, parse_windows_power_status};
pub use features::{
    IS_LINUX, IS_MACOS, IS_POSIX, IS_WINDOWS, PlatformFeatures, platform_features, platform_key,
    platform_label, python_command,
};
pub use lock::{DEFAULT_LOCK_TIMEOUT, FileLockGuard, file_lock, try_file_lock};
pub use paths::{
    MAX_FILENAME_COMPONENT, UnsafeIdentifier, apply_macos_tool_path, contained_path,
    default_data_dir, display_name_for_file, ensure_macos_tool_path, env_file_roots, expand_user,
    file_identity_key, file_is_private, home_dir, is_group_or_world_writable,
    libretro_core_filename, libretro_system_core_dir, macos_app_bundle_for, macos_app_executable,
    macos_screenshot_command, owned_by_current_user, path_identity_fold, resolve_non_strict,
    resolve_non_strict_checked, resolved_data_dir, safe_filename_component, safe_identifier,
    start_menu_programs_dir, user_symlink_component, windows_install_dir,
};
pub use process::{
    ProcessIdentity, SECRET_ENV_MARKERS, apply_scrubbed_env, child_pids, find_identities_by_name,
    find_identities_in_folder, find_pids_by_name, find_pids_in_folder, is_secret_env_name,
    process_alive, process_command_argv, process_command_line, process_cwd, process_exe,
    process_group_id, process_identity, process_identity_alive, process_is_zombie, process_name,
    process_start_token, resume_process_tree, scrub_child_env, scrubbed_child_env,
    suspend_process_tree, terminate_process, terminate_process_tree,
};
pub use shell::{
    EXTERNAL_OPEN_DISABLED_ENV, browser_application_commands, executable_paths,
    external_open_disabled, flatpak_app_installed, is_executable, join_command, open_path,
    open_url, resolve_browser_application, resolve_native_executable, reveal_path,
    run_command_timeout, spawn_detached_pid, split_command, split_posix_command,
    split_windows_command, which,
};
pub use storefronts::{
    epic_manifest_paths, steam_candidate_roots, steam_install_roots, windows_registry_tree,
};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn safe_identifier_and_filename_rules() {
        assert_eq!(
            safe_identifier("abc_123-x.json", "id").unwrap(),
            "abc_123-x.json"
        );
        assert!(safe_identifier("../escape", "id").is_err());
        assert!(safe_identifier(".hidden", "id").is_err());
        assert!(safe_identifier("a/b", "id").is_err());

        assert_eq!(
            safe_filename_component("Sonic & Knuckles (Disc 1).bin", "file").unwrap(),
            "Sonic & Knuckles (Disc 1).bin"
        );
        assert!(safe_filename_component("CON.txt", "file").is_err());
        assert!(safe_filename_component("nul", "file").is_err());
        assert!(safe_filename_component("game.", "file").is_err());
        assert!(safe_filename_component("a\\b", "file").is_err());
        // A colon is an NTFS stream separator / drive-relative prefix, so it
        // moves the write even though it is not a path separator.
        assert!(safe_filename_component("game.bin:stream", "file").is_err());
        assert!(safe_filename_component("C:evil.bin", "file").is_err());
    }

    #[test]
    fn windows_and_posix_command_splitting() {
        assert_eq!(
            split_windows_command(r#""C:\Program Files\Emu\emu.exe" --rom "C:\My Games\a.iso""#),
            vec![
                r"C:\Program Files\Emu\emu.exe",
                "--rom",
                r"C:\My Games\a.iso"
            ]
        );
        assert_eq!(
            split_posix_command("retroarch -L '/opt/cores/snes9x.so' \"My Game.sfc\"").unwrap(),
            vec!["retroarch", "-L", "/opt/cores/snes9x.so", "My Game.sfc"]
        );
    }

    #[test]
    fn battery_parsers_match_python() {
        let pm = "Now drawing from 'AC Power'\n -InternalBattery-0 (id=123) 87%; charging; 0:42 remaining";
        let st = parse_pmset_battery(pm);
        assert_eq!(
            st,
            BatteryStatus {
                present: true,
                percent: 87,
                charging: true
            }
        );
        assert_eq!(
            parse_windows_power_status(0, 50, 128),
            BatteryStatus::default()
        );
        assert_eq!(
            parse_windows_power_status(1, 255, 8),
            BatteryStatus {
                present: true,
                percent: 0,
                charging: true
            }
        );
    }

    #[test]
    fn advisory_file_lock_and_try_lock() {
        let dir = std::env::temp_dir().join(format!("openbox-lock-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let lock_path = dir.join(".test.lock");
        let guard = file_lock(&lock_path, true, DEFAULT_LOCK_TIMEOUT).unwrap();
        // Contending via separate fd on same file fails non-blocking try_file_lock
        let contended = try_file_lock(&lock_path).unwrap();
        assert!(contended.is_none());
        drop(guard);
        let acquired = try_file_lock(&lock_path).unwrap();
        assert!(acquired.is_some());
        drop(acquired);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn current_process_introspection_works() {
        let pid = std::process::id() as i32;
        assert!(process_alive(pid));
        assert!(!process_is_zombie(pid));
        assert!(process_start_token(pid).is_some());
        assert!(!process_command_line(pid).is_empty());
        assert!(!process_name(pid).is_empty());
        assert!(!process_exe(pid).is_empty());
        let ident = process_identity(pid).expect("current process has verified identity");
        assert!(process_identity_alive(&ident));
        let reused_pid_ident = ProcessIdentity {
            pid,
            start_token: "forged-different-start-token".to_owned(),
        };
        assert!(
            !process_identity_alive(&reused_pid_ident),
            "reused PID with mismatched start token must be rejected"
        );
        #[cfg(target_os = "linux")]
        assert!(!process_command_argv(pid).is_empty());
        assert!(!terminate_process(1, true));
    }

    #[test]
    fn child_env_scrub_drops_credentials_and_keeps_launch_vars() {
        let vars: Vec<(String, String)> = [
            ("PATH", "/usr/local/bin:/usr/bin"),
            ("HOME", "/home/gamer"),
            ("DISPLAY", ":0"),
            ("WAYLAND_DISPLAY", "wayland-0"),
            ("XDG_RUNTIME_DIR", "/run/user/1000"),
            ("LANG", "en_US.UTF-8"),
            ("PULSE_SERVER", "unix:/run/user/1000/pulse/native"),
            ("OPENBOX_TOKEN", "server-token"),
            ("OPENBOX_DATA_DIR", "/home/gamer/.local/share/openbox"),
            ("STEAMGRIDDB_API_KEY", "sgdb-key"),
            ("IGDB_CLIENT_SECRET", "igdb-secret"),
            ("SCREENSCRAPER_PASSWORD", "ss-password"),
            ("RETROACHIEVEMENTS_API_KEY", "ra-key"),
            ("GITHUB_TOKEN", "gh-token"),
            ("DISCORD_WEBHOOK_URL", "https://discord.example/hook"),
            ("MY_VENDOR_API_KEY", "vendor-key"),
        ]
        .iter()
        .map(|(name, value)| ((*name).to_owned(), (*value).to_owned()))
        .collect();
        let scrubbed: Vec<String> = scrub_child_env(vars).into_iter().map(|(k, _)| k).collect();
        for kept in [
            "PATH",
            "HOME",
            "DISPLAY",
            "WAYLAND_DISPLAY",
            "XDG_RUNTIME_DIR",
            "LANG",
            "PULSE_SERVER",
        ] {
            assert!(
                scrubbed.iter().any(|name| name == kept),
                "{kept} must survive the child environment scrub"
            );
        }
        for dropped in [
            "OPENBOX_TOKEN",
            "OPENBOX_DATA_DIR",
            "STEAMGRIDDB_API_KEY",
            "IGDB_CLIENT_SECRET",
            "SCREENSCRAPER_PASSWORD",
            "RETROACHIEVEMENTS_API_KEY",
            "GITHUB_TOKEN",
            "DISCORD_WEBHOOK_URL",
            "MY_VENDOR_API_KEY",
        ] {
            assert!(
                !scrubbed.iter().any(|name| name == dropped),
                "{dropped} must not reach a launched child"
            );
        }
        assert!(is_secret_env_name("openbox_token"));
        assert!(!is_secret_env_name("PATH"));
        // A non-UTF-8 entry must be classified, never panic the launch path.
        #[cfg(unix)]
        {
            use std::os::unix::ffi::OsStrExt;
            let secret = std::ffi::OsStr::from_bytes(b"OPENBOX_TOKEN_\xff").to_owned();
            assert!(is_secret_env_name(&secret));
            let plain = std::ffi::OsStr::from_bytes(b"PATH_\xff").to_owned();
            assert!(!is_secret_env_name(&plain));
        }

        // `Command::env_clear()` + the scrubbed map leaves nothing inherited.
        let mut cmd = std::process::Command::new("true");
        cmd.env("OPENBOX_TOKEN", "leaked");
        apply_scrubbed_env(&mut cmd);
        let envs: Vec<_> = cmd.get_envs().collect();
        assert!(
            !envs
                .iter()
                .any(|(name, _)| name.to_str() == Some("OPENBOX_TOKEN")),
            "apply_scrubbed_env must drop an already-set credential"
        );
        assert!(
            !envs.iter().any(|(_, value)| value.is_none()),
            "every variable must be set explicitly, never inherited"
        );
    }

    #[cfg(unix)]
    #[test]
    fn run_command_timeout_kills_slow_process_and_bounds_capture() {
        let started = std::time::Instant::now();
        let mut cmd = std::process::Command::new("sh");
        cmd.args(["-c", "sleep 10"]);
        let err = run_command_timeout(cmd, std::time::Duration::from_millis(80), 1024).unwrap_err();
        assert_eq!(err.kind(), std::io::ErrorKind::TimedOut);
        assert!(started.elapsed() < std::time::Duration::from_secs(2));

        let mut noisy = std::process::Command::new("sh");
        noisy.args(["-c", "head -c 262144 /dev/zero | tr '\\0' 'A'"]);
        let out = run_command_timeout(noisy, std::time::Duration::from_secs(5), 1024).unwrap();
        assert!(out.status.success());
        assert_eq!(out.stdout.len(), 1024);
    }
}
