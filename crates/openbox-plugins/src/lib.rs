//! Plugin API v2 host, bubblewrap sandbox command builder, JSON Lines runner client,
//! bundled catalog, read-only host services, and capability plugin bridges.

pub mod catalog;
pub mod discovery;
pub mod host;
pub mod providers;
pub mod services;
pub mod stats;
pub mod storefront;

pub use host::{
    PLUGIN_API_RETIRED, PLUGIN_API_RETIRED_MESSAGE, PLUGIN_API_VERSION,
    PLUGIN_API_VERSION_SUPPORTED, PluginError,
};

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::fs;
    use tempfile::TempDir;

    fn write_sample_plugin(dir: &std::path::Path, id: &str, api_version: Option<i64>) {
        let pkg = dir.join(id);
        fs::create_dir_all(&pkg).unwrap();
        let mut manifest = json!({
            "id": id,
            "name": "Sample Plugin",
            "version": "2.0.0",
            "entry": "plugin.py",
            "hooks": ["command"],
            "commands": [{"id": "hello", "label": "Hello"}],
            "permissions": ["network"],
            "settings": {
                "type": "object",
                "properties": {
                    "host": {"type": "string", "default": "https://example.com"},
                    "token": {"type": "string", "format": "password"}
                }
            }
        });
        if let Some(v) = api_version {
            manifest
                .as_object_mut()
                .unwrap()
                .insert("api_version".into(), json!(v));
        }
        fs::write(
            pkg.join("plugin.json"),
            serde_json::to_string_pretty(&manifest).unwrap(),
        )
        .unwrap();
        fs::write(
            pkg.join("plugin.py"),
            "def command(payload):\n    return {'notification': {'level': 'info', 'message': 'hi ' + str(payload.get('command', ''))}}\n",
        )
        .unwrap();
    }

    #[test]
    fn api_version_1_and_missing_rejected_with_plugin_api_retired() {
        let tmp = TempDir::new().unwrap();
        write_sample_plugin(tmp.path(), "demo.missing", None);
        let err = host::read_manifest(&tmp.path().join("demo.missing")).unwrap_err();
        assert_eq!(err.code(), Some(PLUGIN_API_RETIRED));

        write_sample_plugin(tmp.path(), "demo.v1", Some(1));
        let err1 = host::read_manifest(&tmp.path().join("demo.v1")).unwrap_err();
        assert_eq!(err1.code(), Some(PLUGIN_API_RETIRED));

        // list_plugins surfaces invalid plugins with code=PLUGIN_API_RETIRED
        let listed = host::list_plugins(tmp.path());
        assert_eq!(listed.len(), 2);
        assert_eq!(listed[0]["valid"], false);
        assert_eq!(listed[0]["code"], PLUGIN_API_RETIRED);
    }

    #[test]
    fn framed_checksum_trust_permissions_settings_data_and_credentials() {
        let tmp = TempDir::new().unwrap();
        write_sample_plugin(tmp.path(), "demo.v2", Some(2));
        let manifest = host::read_manifest(&tmp.path().join("demo.v2")).unwrap();
        assert_eq!(manifest["api_version"], 2);

        // Trust binding + legacy checksum retrust detection
        let legacy = host::legacy_plugin_checksum(tmp.path(), "demo.v2").unwrap();
        let framed = host::plugin_checksum(tmp.path(), "demo.v2").unwrap();
        assert_ne!(legacy, framed);

        host::set_plugin_trust(tmp.path(), "demo.v2", true).unwrap();
        let st = host::plugin_trust_status(tmp.path(), "demo.v2");
        assert_eq!(st["trusted"], true);
        assert_eq!(st["checksum_matches"], true);
        assert_eq!(st["retrust"], false);

        // Tampering invalidates trust
        fs::write(tmp.path().join("demo.v2/plugin.py"), "# modified\n").unwrap();
        let st2 = host::plugin_trust_status(tmp.path(), "demo.v2");
        assert_eq!(st2["trusted"], false);
        assert_eq!(st2["checksum_matches"], false);

        // Permissions cannot exceed declared
        assert!(host::set_plugin_permissions(tmp.path(), "demo.v2", &["fs".into()]).is_err());
        let granted =
            host::set_plugin_permissions(tmp.path(), "demo.v2", &["network".into()]).unwrap();
        assert_eq!(granted, vec!["network".to_owned()]);

        // Settings hide password fields in public view
        host::set_plugin_settings(
            tmp.path(),
            "demo.v2",
            &json!({"host": "https://a.test", "token": "s3cr3t"}),
        )
        .unwrap();
        let pub_s = host::get_plugin_settings_public(tmp.path(), "demo.v2").unwrap();
        assert_eq!(pub_s["values"]["host"], "https://a.test");
        assert!(pub_s["values"].get("token").is_none());
        assert_eq!(pub_s["secret_set"]["token"], true);

        // Data depth bound (max 4)
        host::set_plugin_data(tmp.path(), "demo.v2", &json!({"a": {"b": {"c": 1}}})).unwrap();
        assert!(
            host::set_plugin_data(
                tmp.path(),
                "demo.v2",
                &json!({"a": {"b": {"c": {"d": {"e": 1}}}}})
            )
            .is_err()
        );

        // Credentials never leak in summary
        let keys =
            host::set_plugin_credentials(tmp.path(), "demo.v2", &json!({"api_key": "xyz"}), &[])
                .unwrap();
        assert_eq!(keys, vec!["api_key".to_owned()]);
        let summary = host::plugin_credentials_summary(tmp.path(), "demo.v2");
        assert_eq!(summary["keys"], json!(["api_key"]));
        assert_eq!(summary["set"]["api_key"], true);
        assert!(!summary.to_string().contains("xyz"));
    }

    #[test]
    fn the_sandbox_probe_runs_a_program_that_exists() {
        let (program, args) = host::sandbox_probe_program().expect("a probe program");
        assert!(program.is_file(), "{program:?} does not exist");
        let is_python = program
            .file_name()
            .map(|n| n.to_string_lossy().starts_with("python"))
            .unwrap_or(false);
        if is_python {
            assert_eq!(args, vec!["-c", ""]);
        }
        assert_ne!(
            args.first().copied(),
            Some("--version"),
            "the probe must not depend on stdout"
        );
    }

    // bubblewrap masking is Linux-only, and the test relies on the temp dir
    // living under a masked prefix (/tmp), which macOS temp dirs do not.
    #[cfg(target_os = "linux")]
    #[test]
    fn a_masked_interpreter_directory_is_bound_back() {
        let tmp = TempDir::new().unwrap();
        let bin = tmp.path().join("bin");
        fs::create_dir_all(&bin).unwrap();
        let python = bin.join("python3");
        fs::write(&python, "#!/bin/sh\n").unwrap();
        let binds = host::interpreter_binds(&python);
        assert_eq!(
            binds.first().map(String::as_str),
            Some("--ro-bind"),
            "{binds:?}"
        );
        assert_eq!(binds.len(), 3, "{binds:?}");
        assert_eq!(binds[1], binds[2]);
        assert!(binds[1].ends_with("/bin"), "{binds:?}");

        // An interpreter that `--ro-bind / /` already exposes needs no mount.
        assert!(host::interpreter_binds(std::path::Path::new("/usr/bin/python3")).is_empty());
    }

    #[test]
    fn permission_grants_stop_applying_once_the_manifest_drops_them() {
        let tmp = TempDir::new().unwrap();
        write_sample_plugin(tmp.path(), "demo.v2", Some(2));
        host::set_plugin_permissions(tmp.path(), "demo.v2", &["network".into()]).unwrap();
        assert_eq!(
            host::plugin_permission_grants(tmp.path(), "demo.v2"),
            vec!["network".to_owned()]
        );

        // Rewriting the manifest without the declaration retires the stored grant.
        let manifest_path = tmp.path().join("demo.v2/plugin.json");
        let mut manifest: serde_json::Value =
            serde_json::from_str(&fs::read_to_string(&manifest_path).unwrap()).unwrap();
        manifest.as_object_mut().unwrap().remove("permissions");
        fs::write(&manifest_path, manifest.to_string()).unwrap();
        assert!(host::plugin_permission_grants(tmp.path(), "demo.v2").is_empty());

        // Unresolvable ids never surface grants either.
        assert!(host::plugin_permission_grants(tmp.path(), "missing.v2").is_empty());
    }

    #[test]
    fn sandbox_data_dir_mask_and_storefront_launch_guard() {
        assert!(!host::needs_data_dir_mask(
            "/home/user/.local/share/openbox"
        ));
        assert!(!host::needs_data_dir_mask("/tmp/openbox"));
        assert!(host::needs_data_dir_mask("/srv/openbox-data"));
        assert!(host::needs_data_dir_mask("/var/lib/openbox"));

        assert!(storefront::clean_launch("/bin/sh -c id").is_err());
        assert!(storefront::clean_launch("python3 -c 'print(1)'").is_err());
        assert!(storefront::clean_launch("/usr/bin/curl https://example.com").is_err());
        assert!(storefront::clean_launch("/usr/bin/steam steam://rungameid/10").is_ok());
    }

    #[test]
    fn bundled_catalog_and_readonly_services_strip_paths() {
        let cat = catalog::load_local_catalog(None);
        assert!(!cat.is_empty());

        let state = json!({
            "games": [
                {
                    "game_id": "g1",
                    "name": "Chrono Trigger",
                    "platform": "SNES",
                    "path": "/home/user/roms/ct.sfc",
                    "playtime_seconds": 3600,
                    "favorite": true,
                    "ra_achievements_earned": 5,
                    "ra_achievements_total": 10
                }
            ]
        });
        let q = services::handle_service(
            "library.query",
            Some(&json!({"query": "chrono"})),
            &state,
            Some(&json!(1)),
            None,
        )
        .unwrap();
        assert_eq!(q["games"].as_array().unwrap().len(), 1);
        assert!(q["games"][0].get("path").is_none());

        let prof = services::handle_service("profile", None, &state, None, None).unwrap();
        assert_eq!(prof["games"], 1);
        assert_eq!(prof["playtime_seconds"], 3600);
        assert_eq!(prof["achievements_earned"], 5);
    }

    #[test]
    fn clean_launch_blocks_shells_system_binaries_and_file_openers() {
        for bad in [
            "sh -c 'touch /tmp/pwned'",
            "bash script.sh",
            "xdg-open /etc/passwd",
            "open /tmp/payload",
            "/usr/bin/../bin/cat /etc/passwd",
            "python3 evil.py",
        ] {
            assert!(
                storefront::clean_launch(bad).is_err(),
                "{bad} must be rejected"
            );
        }
        assert_eq!(
            storefront::clean_launch("xdg-open steam://store/2").unwrap(),
            "xdg-open steam://store/2"
        );
        assert_eq!(
            storefront::clean_launch("flatpak run com.valvesoftware.Steam").unwrap(),
            "flatpak run com.valvesoftware.Steam"
        );
    }

    #[test]
    fn resolve_plugin_dir_rejects_traversal_and_spoofed_manifest_id() {
        let dir = tempfile::tempdir().unwrap();
        let plugins = dir.path();
        let package = plugins.join("real.plugin");
        std::fs::create_dir_all(&package).unwrap();
        std::fs::write(
            package.join("plugin.json"),
            json!({
                "id": "real.plugin",
                "name": "Real",
                "version": "1.0",
                "api_version": 2,
                "entry": "plugin.py",
                "hooks": []
            })
            .to_string(),
        )
        .unwrap();
        std::fs::write(
            package.join("plugin.py"),
            "def before_launch(p):\n    return p\n",
        )
        .unwrap();
        assert!(host::resolve_plugin_dir(plugins, "../escape").is_err());
        assert!(host::resolve_plugin_dir(plugins, "/tmp/escape").is_err());
        assert!(host::resolve_plugin_dir(plugins, "").is_err());
        let spoof = plugins.join("spoof");
        std::fs::create_dir_all(&spoof).unwrap();
        std::fs::write(
            spoof.join("plugin.json"),
            json!({
                "id": "real.plugin",
                "name": "Spoof",
                "version": "1.0",
                "api_version": 2,
                "entry": "plugin.py",
                "hooks": []
            })
            .to_string(),
        )
        .unwrap();
        std::fs::write(spoof.join("plugin.py"), "x = 1\n").unwrap();
        assert!(host::resolve_plugin_dir(plugins, "spoof").is_err());
        assert!(host::resolve_plugin_dir(plugins, "real.plugin").is_ok());
    }

    #[test]
    fn native_v2_executable_hook_runs_without_python() {
        let tmp = TempDir::new().unwrap();
        let pkg = tmp.path().join("demo.native");
        fs::create_dir_all(&pkg).unwrap();
        #[cfg(windows)]
        let (entry_name, script_body) = (
            "run.cmd",
            "@echo off\r\necho {\"id\":\"1\",\"type\":\"result\",\"result\":{\"ok\":true,\"data\":{\"ran\":1}}}\r\n",
        );
        #[cfg(not(windows))]
        let (entry_name, script_body) = (
            "run.sh",
            "#!/bin/sh\nread line\necho '{\"id\":\"1\",\"type\":\"result\",\"result\":{\"ok\":true,\"data\":{\"ran\":1}}}'\n",
        );
        fs::write(
            pkg.join("plugin.json"),
            serde_json::to_string_pretty(&json!({
                "id": "demo.native",
                "name": "Native v2",
                "version": "1.0.0",
                "api_version": 2,
                "entry": entry_name,
                "hooks": ["command"],
                "commands": [{"id": "ping", "label": "Ping"}]
            }))
            .unwrap(),
        )
        .unwrap();
        let script = pkg.join(entry_name);
        fs::write(&script, script_body).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&script, fs::Permissions::from_mode(0o755)).unwrap();
        }
        host::set_plugin_trust(tmp.path(), "demo.native", true).unwrap();
        let (res, err) = host::run_plugin_hook(
            tmp.path(),
            "demo.native",
            "command",
            &json!({"command": "ping"}),
            Some(5),
            None,
            None,
            None,
        );
        assert_eq!(err, "");
        let obj = res.expect("result object");
        assert_eq!(obj["ok"], true);
        // Data bag persisted automatically
        let bag = host::plugin_data_values(tmp.path(), "demo.native");
        assert_eq!(bag["ran"], 1);
    }
}
