import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import updates
from updates import (
    ASSET,
    RELEASE_API,
    TRUSTED_RELEASE_PREFIX,
    VERSION,
    check_update,
    install_update,
    load_checksum_file,
    verify_artifact,
    verify_release_signature,
    version_tuple,
)


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def next_patch_version(value):
    major, minor, patch = version_tuple(value)
    return f"{major}.{minor}.{patch + 1}"


def main():
    assert version_tuple("v1.2.3") > version_tuple("1.2.2")
    assert RELEASE_API == "https://api.github.com/repos/vindeckyy/OpenBoxGL/releases/latest"
    assert TRUSTED_RELEASE_PREFIX == "https://github.com/vindeckyy/OpenBoxGL/releases/download/"
    latest = next_patch_version(VERSION)
    tag = f"v{latest}"
    payload = b"new appimage"
    digest = hashlib.sha256(payload).hexdigest()
    public_key = bytes.fromhex("03a107bff3ce10be1d70dd18e74bc09967e4d6309ba50d5f1ddc8664125531b8")
    signature = base64.b64decode("53/D1Z5YXcVxj9ZgLlTSt/jkeX9MDO53qddaj7bh64byCG1YW1/oTIbdiO8tNmoO7WaHkjkmM5SbYWusjIp6Dg==")
    signature_payload = {
        "algorithm": "ed25519",
        "artifact": ASSET,
        "digest_algorithm": "sha256",
        "digest": digest,
        "signature": base64.b64encode(signature).decode("ascii"),
    }
    release = {
        "tag_name": tag,
        "html_url": f"https://github.com/vindeckyy/OpenBoxGL/releases/tag/{tag}",
        "assets": [
            {
                "name": ASSET,
                "browser_download_url": f"https://github.com/vindeckyy/OpenBoxGL/releases/download/{tag}/{ASSET}",
                "digest": f"sha256:{digest}",
            },
            {"name": f"{ASSET}.sha256", "browser_download_url": f"https://github.com/vindeckyy/OpenBoxGL/releases/download/{tag}/{ASSET}.sha256"},
            {"name": f"{ASSET}.sig", "browser_download_url": f"https://github.com/vindeckyy/OpenBoxGL/releases/download/{tag}/{ASSET}.sig"},
        ],
    }
    def opener(request, timeout=0):
        url = request.full_url
        if url.endswith(".sha256"):
            return Response(f"{digest}  {ASSET}\n".encode())
        if url.endswith(".sig"):
            return Response(json.dumps(signature_payload).encode())
        if url.endswith(ASSET):
            return Response(payload)
        return Response(json.dumps(release).encode())
    update = check_update(opener)
    assert update["available"] and update["latest"] == latest
    assert update["checksum"] == digest
    assert update["sig"] is True
    if os.name != "nt":
        # The AppImage channel replaces the running file in place.
        with mock.patch.object(updates, "IS_MACOS", False), mock.patch(
            "updates._release_public_key", return_value=public_key
        ):
            with tempfile.TemporaryDirectory() as directory:
                destination = Path(directory) / ASSET
                destination.write_bytes(b"old appimage")
                result = install_update(update, destination, opener)
                assert destination.read_bytes() == payload
                assert Path(result["backup"]).read_bytes() == b"old appimage"
    try:
        unsigned = dict(release, assets=[asset for asset in release["assets"] if not asset["name"].endswith(".sig")])
        check_update(lambda request, timeout=0: Response(json.dumps(unsigned).encode()))
        raise AssertionError("unsigned release should fail closed")
    except ValueError as error:
        assert "signature" in str(error).casefold()
    from updates import PLACEHOLDER_PUBLIC_KEY
    with mock.patch("updates._release_public_key", return_value=PLACEHOLDER_PUBLIC_KEY):
        try:
            verify_release_signature(update, digest, opener)
            raise AssertionError("placeholder release key should fail closed")
        except ValueError as error:
            assert "placeholder" in str(error).casefold()
    try:
        load_checksum_file(
            f"{TRUSTED_RELEASE_PREFIX}{tag}/{ASSET}.sha256",
            opener=lambda request, timeout=0: Response(b" \n"),
        )
        raise AssertionError("empty checksum should fail")
    except ValueError as error:
        assert "checksum" in str(error).casefold()

    # A pre-release tag parses without raising and is not "available".
    from updates import _version_key
    assert _version_key("1.2.3-rc1") < _version_key("1.2.3")
    assert _version_key("1.2.3+build") < _version_key("1.2.3")
    pre_release = dict(release, tag_name=f"v{latest}-rc1")
    def pre_opener(request, timeout=0):
        return Response(json.dumps(pre_release).encode())
    pre_update = check_update(pre_opener)
    assert pre_update["available"] is False

    # Malformed Ed25519 points must be rejected, never verified.
    from updates import _point_decompress, _verify_ed25519
    p = 2 ** 255 - 19
    for bad in (
        (p).to_bytes(32, "little"),          # y == p: out of range
        (2).to_bytes(32, "little"),          # not on the curve
        bytes(32),                           # y == 0: order-4 point
        (1).to_bytes(32, "little"),          # identity
        (p - 1).to_bytes(32, "little"),      # order-2 point
        # Order-8 points (libsodium/ZIP-215 blacklist), both sign bits.
        bytes.fromhex("26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05"),
        bytes.fromhex("26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc85"),
        bytes.fromhex("c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a"),
        bytes.fromhex("c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac03fa"),
    ):
        try:
            _point_decompress(bad)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid point accepted")
    for bad in (
        bytes(32),
        (1).to_bytes(32, "little"),
        (p).to_bytes(32, "little"),
        bytes.fromhex("26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05"),
        bytes.fromhex("c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac03fa"),
    ):
        try:
            result = _verify_ed25519(bad, bytes(64), b"msg")
        except ValueError:
            result = False
        assert result is False

    # Architecture-aware updater: ASSET follows the host arch, and a release
    # without the matching-arch artifact is refused (ADR 0024).
    from updates import _arch_asset, _current_arch
    if os.name == "nt":
        # The Windows ARM64 artifact is published under the "arm64" tag.
        asset_pattern = "OpenBox-{}-windows.zip"
        arm64_asset = "OpenBox-arm64-windows.zip"
    elif sys.platform == "darwin":
        # One universal bundle serves both architectures.
        asset_pattern = "OpenBox-macos.zip"
        arm64_asset = asset_pattern
    else:
        asset_pattern = "OpenBox-{}.AppImage"
        arm64_asset = asset_pattern.format("aarch64")
    assert _arch_asset("x86_64") == asset_pattern.format("x86_64")
    assert _arch_asset("aarch64") == arm64_asset
    assert _current_arch("x86_64") == "x86_64"
    assert _current_arch("amd64") == "x86_64"
    assert _current_arch("aarch64") == "aarch64"
    assert _current_arch("arm64") == "aarch64"
    # ASSET is bound at import time from the host arch, so an aarch64 host is
    # simulated by patching ASSET/SIGNATURE_ASSET directly. A release shipping
    # only the x86_64 AppImage must then be refused (matching asset absent).
    x86_only_release = {
        "tag_name": tag,
        "html_url": f"https://github.com/vindeckyy/OpenBoxGL/releases/tag/{tag}",
        "assets": [
            {
                "name": "OpenBox-x86_64.AppImage",
                "browser_download_url": f"https://github.com/vindeckyy/OpenBoxGL/releases/download/{tag}/OpenBox-x86_64.AppImage",
                "digest": f"sha256:{digest}",
            },
        ],
    }
    with mock.patch("updates.ASSET", "OpenBox-aarch64.AppImage"), \
         mock.patch("updates.SIGNATURE_ASSET", "OpenBox-aarch64.AppImage.sig"):
        try:
            check_update(lambda request, timeout=0: Response(json.dumps(x86_only_release).encode()))
            raise AssertionError("aarch64 host should refuse an x86_64-only release")
        except ValueError as error:
            assert "asset" in str(error).casefold()

    # A non-dict releases payload fails closed with ValueError, not a crash.
    try:
        check_update(lambda request, timeout=0: Response(json.dumps([1, 2, 3]).encode()))
        raise AssertionError("non-dict release payload should fail")
    except ValueError as error:
        assert "payload" in str(error).casefold()

    # PC-118: the error body is read with a bound and the response is closed, so
    # a proxy error page cannot be pulled into memory or leak.
    from urllib.error import HTTPError

    class ErrorBody(io.BytesIO):
        closed_by_update = False

        def read(self, size=-1):
            assert size is not None and 0 < size <= 4096, f"unbounded error read: {size}"
            return super().read(size)

        def close(self):
            ErrorBody.closed_by_update = True
            super().close()

    def failing_opener(request, timeout=0):
        raise HTTPError(RELEASE_API, 403, "Forbidden", {}, ErrorBody(b"x" * 100_000))

    try:
        check_update(failing_opener)
        raise AssertionError("an HTTP error should fail")
    except ValueError as error:
        assert "403" in str(error), str(error)
    assert ErrorBody.closed_by_update, "the error response must be closed"

    # A .sig digest that JSON-decodes to a non-string is validated cleanly.
    from updates import load_release_signature
    int_digest_payload = dict(signature_payload, digest=int(digest, 16))
    try:
        load_release_signature(
            f"{TRUSTED_RELEASE_PREFIX}{tag}/{ASSET}.sig",
            opener=lambda request, timeout=0: Response(json.dumps(int_digest_payload).encode()),
        )
        raise AssertionError("non-string digest should fail")
    except ValueError as error:
        assert "digest" in str(error).casefold()
    digit_payload = dict(signature_payload, digest=int("1" * 64))
    parsed_sig = load_release_signature(
        f"{TRUSTED_RELEASE_PREFIX}{tag}/{ASSET}.sig",
        opener=lambda request, timeout=0: Response(json.dumps(digit_payload).encode()),
    )
    assert parsed_sig["digest"] == "1" * 64

    if os.name != "nt":
        # A symlinked destination must update the real AppImage, not the link.
        with mock.patch.object(updates, "IS_MACOS", False), mock.patch(
            "updates._release_public_key", return_value=public_key
        ):
            with tempfile.TemporaryDirectory() as directory:
                real = Path(directory) / "real.AppImage"
                real.write_bytes(b"old appimage")
                link = Path(directory) / "link.AppImage"
                link.symlink_to(real)
                install_update(update, link, opener)
                assert link.is_symlink()
                assert real.read_bytes() == payload

        # '%' in the AppImage path must survive desktop-entry field codes.
        from updates import install_desktop_entry
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory) / "Open Box%25.AppImage"
            app.write_bytes(b"x")
            with mock.patch.object(updates, "IS_MACOS", False), mock.patch(
                "updates.Path.home", return_value=Path(directory)
            ):
                desktop = Path(install_desktop_entry(app))
            exec_line = next(line for line in desktop.read_text(encoding="utf-8").splitlines() if line.startswith("Exec="))
            assert "%%25" in exec_line and '\\"' not in exec_line

        # PC-118: a carriage return or NUL in the path corrupts the entry too.
        with tempfile.TemporaryDirectory() as directory:
            for bad_name in ("Open\rBox.AppImage", "Open\x00Box.AppImage"):
                app = Path(directory) / bad_name
                try:
                    app.write_bytes(b"x")
                except (OSError, ValueError):
                    continue  # the filesystem refused the name outright
                with mock.patch.object(updates, "IS_MACOS", False), mock.patch(
                    "updates.Path.home", return_value=Path(directory)
                ):
                    try:
                        install_desktop_entry(app)
                    except ValueError as error:
                        assert "not valid" in str(error), (bad_name, str(error))
                    else:
                        raise AssertionError(f"a control character in the path must be refused: {bad_name!r}")

        # RH-194: the general string escape rule runs before the Exec quoting
        # rule, so a literal backslash needs four in the file, not two.
        from updates import _escape_desktop_exec
        bs = "\\"
        assert _escape_desktop_exec("/opt/a.b.AppImage") == "/opt/a.b.AppImage"
        # A literal backslash needs four; a quote/backtick/dollar needs two plus
        # the character itself.
        assert _escape_desktop_exec("/opt/a" + bs + "b") == "/opt/a" + bs * 4 + "b"
        assert _escape_desktop_exec('/opt/a"b') == '/opt/a' + bs * 2 + '"b'
        assert _escape_desktop_exec("/opt/a`b$c") == "/opt/a" + bs * 2 + "`b" + bs * 2 + "$c"
        assert _escape_desktop_exec("/opt/a%20b") == "/opt/a%%20b"

    # PC-118: the Windows installer only exists on a Windows host, so pin the
    # contract at the source: the update payload must go through the zip-slip
    # safe extractor instead of trusting the archive's own member paths.
    import inspect

    update_source = inspect.getsource(updates)
    assert ".extractall(" not in update_source, "the Windows update must not use extractall"
    assert "safe_zip_extract(archive, payload)" in update_source

    # verify_artifact is what the installers call, so it must work standalone.
    with tempfile.TemporaryDirectory() as directory:
        artifact = Path(directory) / ASSET
        artifact.write_bytes(payload)
        signature_file = Path(directory) / f"{ASSET}.sig"
        signature_file.write_text(json.dumps(signature_payload), encoding="utf-8")
        key_file = Path(directory) / "openbox-release.pub"
        key_file.write_bytes(public_key)
        assert verify_artifact(artifact, signature_file, key_file) == digest
        # The CLI surface the installers use reports success by exit code.
        assert updates.main(["verify", str(artifact), str(signature_file), str(key_file)]) == 0
        assert updates.main(["verify", str(artifact)]) == 2

        artifact.write_bytes(payload + b"tampered")
        try:
            verify_artifact(artifact, signature_file, key_file)
            raise AssertionError("tampered artifact should not verify")
        except ValueError as error:
            assert "digest" in str(error).casefold()
        assert updates.main(["verify", str(artifact), str(signature_file), str(key_file)]) == 1

        artifact.write_bytes(payload)
        key_file.write_bytes(updates.PLACEHOLDER_PUBLIC_KEY)
        try:
            verify_artifact(artifact, signature_file, key_file)
            raise AssertionError("placeholder release key should not verify")
        except ValueError as error:
            assert "placeholder" in str(error).casefold()

    if os.name == "nt":
        import zipfile

        import winreg

        from updates import _applier_script, _install_update_windows

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "OpenBox"
            share = root / "share" / "openbox"
            share.mkdir(parents=True)
            (share / "web_app.py").write_text("# old\n", encoding="utf-8")

            archive = Path(directory) / "payload.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("payload/web_app.py", "# new\n")
                bundle.writestr("payload/pkg/__init__.py", "")
            zip_bytes = archive.read_bytes()
            windows_update = dict(
                update,
                artifact=f"{TRUSTED_RELEASE_PREFIX}{tag}/{ASSET}",
                checksum=hashlib.sha256(zip_bytes).hexdigest(),
            )
            launched = []
            with mock.patch.object(updates, "windows_install_dir", return_value=root), \
                 mock.patch.object(updates, "verify_release_signature", return_value=True), \
                 mock.patch.object(
                     updates, "_powershell",
                     side_effect=lambda script, detached=False: launched.append((script, detached)),
                 ):
                result = _install_update_windows(
                    windows_update, lambda request, timeout=0: Response(zip_bytes)
                )
            assert result["restart_required"] is True
            assert result["backup"] == f"{share}.previous"
            assert launched and launched[0][1] is True, "the applier must run detached"
            assert str(share) in launched[0][0]

            # A checkout is never moved: updates require an installed copy.
            with mock.patch.object(updates, "windows_install_dir", return_value=Path(directory) / "absent"):
                try:
                    _install_update_windows(windows_update, lambda request, timeout=0: Response(zip_bytes))
                    raise AssertionError("an uninstalled copy must refuse to self-update")
                except ValueError as error:
                    assert "installed copy" in str(error).casefold()

        # The applier genuinely swaps the tree once the old process is gone.
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "openbox"
            target.mkdir()
            (target / "web_app.py").write_text("# old\n", encoding="utf-8")
            staged = Path(directory) / "staged"
            staged.mkdir()
            (staged / "web_app.py").write_text("# new\n", encoding="utf-8")
            scratch = Path(directory) / "scratch"
            scratch.mkdir()
            reaped = subprocess.Popen([sys.executable, "-c", "pass"])
            reaped.wait(timeout=30)
            result = updates._powershell(_applier_script(reaped.pid, target, staged, scratch))
            assert result.returncode == 0, result.stderr
            assert (target / "web_app.py").read_text(encoding="utf-8") == "# new\n"
            assert (Path(f"{target}.previous") / "web_app.py").read_text(encoding="utf-8") == "# old\n"
            assert not staged.exists() and not scratch.exists()

        # Desktop integration writes a real Start Menu shortcut and protocol.
        with tempfile.TemporaryDirectory() as directory:
            programs = Path(directory) / "Programs"
            launcher = Path(directory) / "openbox.cmd"
            launcher.write_text("@echo off\r\n", encoding="utf-8")
            # The shortcut and the protocol registry keep the canonical path
            # Windows stores, so compare against the resolved launcher.
            launcher = launcher.resolve()
            with mock.patch.object(updates, "start_menu_programs_dir", return_value=programs), \
                 mock.patch.object(updates, "_install_root", return_value=Path(directory)):
                link = Path(updates.install_desktop_entry(str(launcher)))
            try:
                assert link.is_file()
                resolved = subprocess.run(
                    [
                        "powershell.exe", "-NoProfile", "-Command",
                        f"(New-Object -ComObject WScript.Shell).CreateShortcut('{link}').TargetPath",
                    ],
                    capture_output=True, text=True, check=False,
                )
                assert resolved.stdout.strip() == str(launcher), resolved.stdout
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER, r"Software\Classes\openbox\shell\open\command"
                ) as key:
                    assert str(launcher) in winreg.QueryValueEx(key, "")[0]
            finally:
                for subkey in (
                    r"Software\Classes\openbox\shell\open\command",
                    r"Software\Classes\openbox\shell\open",
                    r"Software\Classes\openbox\shell",
                    r"Software\Classes\openbox",
                ):
                    try:
                        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
                    except FileNotFoundError:
                        pass

    # Trust-chain tamper refusal, through the `verify` CLI surface the
    # installers actually invoke: every refusal exits non-zero and prints the
    # machine-readable TEST-UPDATE-FAIL marker; a fully valid archive exits 0.
    def _run_verify_cli(*args):
        proc = subprocess.run(
            [sys.executable, "-B", str(Path(updates.__file__).resolve()), "verify",
             *[str(arg) for arg in args]],
            capture_output=True, text=True,
            cwd=str(Path(updates.__file__).resolve().parent),
            check=False,
        )
        return proc.returncode, proc.stdout + proc.stderr

    with tempfile.TemporaryDirectory() as directory:
        cli_artifact = Path(directory) / ASSET
        cli_artifact.write_bytes(payload)
        cli_signature = Path(directory) / f"{ASSET}.sig"
        cli_signature.write_text(json.dumps(signature_payload), encoding="utf-8")
        cli_key = Path(directory) / "openbox-release.pub"
        cli_key.write_bytes(public_key)

        # (a) The manifest signature is cryptographically valid — it verifies
        # over the manifest digest with the committed key — but it signs
        # *different* bytes than the artifact on disk. Refused.
        assert updates._verify_ed25519(public_key, signature, bytes.fromhex(digest))
        cli_artifact.write_bytes(b"entirely different bytes, validly signed elsewhere")
        code, output = _run_verify_cli(cli_artifact, cli_signature, cli_key)
        assert code != 0, "valid signature over different bytes must be refused"
        assert "TEST-UPDATE-FAIL" in output
        assert "digest" in output.casefold()

        # (b) The classic tamper: the signed payload with trailing bytes
        # appended, presented with the still-valid manifest signature. Refused,
        # and the artifact on disk is left exactly as the attacker left it.
        cli_artifact.write_bytes(payload + b"tampered")
        before = cli_artifact.read_bytes()
        code, output = _run_verify_cli(cli_artifact, cli_signature, cli_key)
        assert code != 0, "tampered artifact must be refused"
        assert "TEST-UPDATE-FAIL" in output
        assert cli_artifact.read_bytes() == before

        # (c) A missing signature file is a refusal, not a crash: OSError from
        # the read is caught by the CLI and reported with the marker.
        cli_artifact.write_bytes(payload)
        missing_sig = Path(directory) / "absent.sig"
        assert not missing_sig.exists()
        code, output = _run_verify_cli(cli_artifact, missing_sig, cli_key)
        assert code != 0, "missing signature file must be refused"
        assert "TEST-UPDATE-FAIL" in output

        # (d) A fully valid archive still verifies: exit 0, the digest on
        # stdout, and no refusal marker anywhere in the output.
        code, output = _run_verify_cli(cli_artifact, cli_signature, cli_key)
        assert code == 0, f"valid archive must verify: {output}"
        assert digest in output
        assert "TEST-UPDATE-FAIL" not in output

    # GITHUB_TOKEN is scoped to the API origin: release assets 302 to
    # release-assets.githubusercontent.com / Azure Blob, where a forwarded
    # Authorization header leaks the token (and breaks the download).
    from updates import github_request, is_trusted_release_url
    seen_headers = []

    def header_recorder(request, timeout=0):
        seen_headers.append({name.casefold(): value for name, value in request.headers.items()})
        return Response(b"{}")

    with mock.patch("env_config.github_token_from_env", return_value="ghp_SENTINEL"):
        github_request(RELEASE_API, opener=header_recorder)
        github_request(f"{TRUSTED_RELEASE_PREFIX}{tag}/{ASSET}.sig", opener=header_recorder)
    assert seen_headers[0].get("authorization") == "Bearer ghp_SENTINEL", seen_headers[0]
    assert "authorization" not in seen_headers[1], seen_headers[1]

    # Release URLs are parsed, not prefix-matched, so traversal and lookalike
    # hosts cannot pass as trusted assets.
    assert is_trusted_release_url(f"{TRUSTED_RELEASE_PREFIX}{tag}/{ASSET}")
    for bad_url in (
        TRUSTED_RELEASE_PREFIX + "../../../vindeckyy/OpenBoxGL/releases/download/v1/x",
        TRUSTED_RELEASE_PREFIX + "v1/..%2f..%2fevil",
        "https://github.com.evil.example/vindeckyy/OpenBoxGL/releases/download/v1/x",
        "https://user:pw@github.com/vindeckyy/OpenBoxGL/releases/download/v1/x",
        "https://github.com:8443/vindeckyy/OpenBoxGL/releases/download/v1/x",
        "http://github.com/vindeckyy/OpenBoxGL/releases/download/v1/x",
        "https://github.com/vindeckyy/OpenBoxGL/releases/download/",
    ):
        assert not is_trusted_release_url(bad_url), bad_url
    try:
        github_request("https://evil.example/releases/OpenBox-x86_64.AppImage", opener=header_recorder)
        raise AssertionError("an off-origin release URL must be refused")
    except ValueError as error:
        assert "trusted" in str(error).casefold()

    print("trust-chain tamper refusal: ok")
    _macos_update_channel()
    _macos_install_refusals()
    print("update self-test: ok")


def _macos_update_channel():
    """The macOS channel: one universal bundle, swapped in place."""
    with mock.patch.object(updates, "IS_MACOS", True), mock.patch.object(updates, "IS_WINDOWS", False):
        assert updates._arch_asset("x86_64") == "OpenBox-macos.zip"
        assert updates._arch_asset("aarch64") == "OpenBox-macos.zip"

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        bundle = root / "OpenBox.app"
        (bundle / "Contents/MacOS").mkdir(parents=True)
        (bundle / "Contents/MacOS/OpenBox").write_text("old", encoding="utf-8")
        data_dir = root / "data"
        data_dir.mkdir()

        update = {
            "available": True,
            "latest": "9.9.9",
            "artifact": f"{TRUSTED_RELEASE_PREFIX}v9.9.9/OpenBox-macos.zip",
            "checksum": "",
            "data_dir": str(data_dir),
        }

        # Without a bundle there is nothing to update. The lookup is stubbed because
        # sys.executable can sit inside OpenBox.app (the bundled interpreter).
        with mock.patch.object(updates, "macos_app_bundle_for", return_value=None):
            try:
                updates._install_update_macos(update, bundle=None)
                raise AssertionError("an update without a bundle must be refused")
            except ValueError as error:
                assert "bundle" in str(error).casefold()

        # A .app that hosts the interpreter but carries no OpenBox runtime
        # (a Python framework, another launcher) must never be replaced.
        (root / "Other.app" / "Contents" / "MacOS").mkdir(parents=True)
        with mock.patch.object(
            updates, "macos_app_bundle_for", return_value=root / "Other.app"
        ):
            try:
                updates._install_update_macos(update, bundle=None)
                raise AssertionError("an app bundle without the runtime must be refused")
            except ValueError as error:
                assert "bundle" in str(error).casefold()

        # A checksum that does not match the artifact leaves the installed
        # bundle untouched.
        with mock.patch.object(updates, "IS_MACOS", True), mock.patch.object(
            updates, "resolve_update_checksum", return_value="0" * 64
        ), mock.patch.object(updates, "verify_release_signature", return_value=True), mock.patch.object(
            updates, "download_file", side_effect=ValueError("checksum mismatch")
        ):
            try:
                updates._install_update_macos(update, bundle=bundle)
                raise AssertionError("a checksum mismatch must be refused")
            except ValueError as error:
                assert "checksum" in str(error).casefold()
        assert (bundle / "Contents/MacOS/OpenBox").read_text(encoding="utf-8") == "old"

        # A verified update stages the bundle and hands the swap to the
        # applier, which waits for the server to exit.
        staged = {}

        def fake_extract(archive, destination):
            staged["archive"] = archive
            target = Path(destination) / "OpenBox.app"
            (target / "Contents/MacOS").mkdir(parents=True)
            (target / "Contents/MacOS/OpenBox").write_text("new", encoding="utf-8")
            import plistlib

            with (target / "Contents/Info.plist").open("wb") as handle:
                plistlib.dump({"CFBundleShortVersionString": "9.9.9"}, handle)

        spawned = {}

        def fake_spawn(applier, server_pid, target_bundle, staged):
            spawned["applier"] = applier
            spawned["pid"] = server_pid
            spawned["bundle"] = target_bundle
            spawned["staged"] = staged

        with mock.patch.object(updates, "IS_MACOS", True), mock.patch.object(
            updates, "resolve_update_checksum", return_value="a" * 64
        ), mock.patch.object(updates, "verify_release_signature", return_value=True), mock.patch.object(
            updates, "download_file", lambda *args, **kwargs: Path(args[1]).write_bytes(b"zip")
        ), mock.patch.object(
            updates, "_macos_running_sessions", return_value=0
        ):
            result = updates._install_update_macos(
                update,
                bundle=bundle,
                extract=fake_extract,
                verify_bundle=lambda path: None,
                spawn=fake_spawn,
            )
        assert result["restart_required"] is True
        assert result["backup"].endswith("OpenBox.app.previous")
        assert spawned["pid"] == os.getpid()
        assert Path(spawned["applier"]).is_file()

        # The applier swaps the bundle once the server is gone, and keeps
        # the previous bundle.
        # The applier is a POSIX shell script, so the swap only runs on POSIX.
        #
        # The shipped script must refuse its own relaunch when the headless
        # guard is set: /usr/bin/open is only macOS's launcher, and off macOS it
        # is the desktop browser, which took the bundle and never returned --
        # that hung suite then wedged the whole coverage gate. The bound is the
        # belt: a wedged applier fails here instead of eating the job budget.
        if os.name != "nt":
            script = "\n".join(
                line
                for line in updates.MACOS_APPLIER.splitlines()
                if not line.lstrip().startswith("#")
            )
            assert "OPENBOX_DISABLE_EXTERNAL_OPEN" in script.split("/usr/bin/open")[0], (
                "the applier must check the headless guard before it opens the bundle"
            )
            applier_env = os.environ.copy()
            applier_env["OPENBOX_DISABLE_EXTERNAL_OPEN"] = "1"
            try:
                subprocess.run(
                    ["/bin/sh", spawned["applier"], "999999", str(bundle), str(spawned["staged"])],
                    check=False,
                    capture_output=True,
                    env=applier_env,
                    timeout=60,
                )
            except subprocess.TimeoutExpired as error:
                raise AssertionError("the applier never returned") from error
            assert (bundle / "Contents/MacOS/OpenBox").read_text(encoding="utf-8") == "new"
            assert (root / "OpenBox.app.previous/Contents/MacOS/OpenBox").read_text(encoding="utf-8") == "old"

    # The desktop entry is a Linux and Windows concept; macOS integrates
    # through the app bundle.
    with mock.patch.object(updates, "IS_MACOS", True), mock.patch.object(updates, "IS_WINDOWS", False):
        try:
            updates.install_desktop_entry()
            raise AssertionError("a macOS desktop entry must be refused")
        except ValueError as error:
            assert "bundle" in str(error).casefold()


def _macos_install_refusals():
    """Every macOS install refusal and failure raises a clear error and leaves the installed bundle as it was."""
    import contextlib
    import plistlib

    def expect_error(fragment, call):
        try:
            call()
        except ValueError as error:
            assert fragment in str(error), str(error)
            return
        raise AssertionError(f"expected a ValueError containing {fragment!r}")

    def installed_text(bundle):
        return (bundle / "Contents/MacOS/OpenBox").read_text(encoding="utf-8")

    def write_bundle(target, version):
        (target / "Contents/MacOS").mkdir(parents=True)
        (target / "Contents/MacOS/OpenBox").write_text("new", encoding="utf-8")
        with (target / "Contents/Info.plist").open("wb") as handle:
            plistlib.dump({"CFBundleShortVersionString": version}, handle)

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        bundle = root / "OpenBox.app"
        (bundle / "Contents/MacOS").mkdir(parents=True)
        (bundle / "Contents/MacOS/OpenBox").write_text("old", encoding="utf-8")
        data_dir = root / "data"
        data_dir.mkdir()
        base = {
            "available": True,
            "latest": "9.9.9",
            "artifact": f"{TRUSTED_RELEASE_PREFIX}v9.9.9/OpenBox-macos.zip",
            "checksum": "a" * 64,
            "data_dir": str(data_dir),
        }
        with mock.patch.object(updates, "IS_MACOS", True):
            expect_error("up to date", lambda: updates._install_update_macos(dict(base, available=False), bundle=bundle))
            expect_error(
                "not trusted",
                lambda: updates._install_update_macos(dict(base, artifact="https://example.com/OpenBox.zip"), bundle=bundle),
            )
            with mock.patch.object(updates.os, "access", return_value=False):
                expect_error("not writable", lambda: updates._install_update_macos(base, bundle=bundle))
            with mock.patch.object(updates, "_macos_running_sessions", return_value=2):
                expect_error("Close running games", lambda: updates._install_update_macos(base, bundle=bundle))
            with mock.patch.object(updates, "try_file_lock", return_value=contextlib.nullcontext(False)):
                expect_error("already in progress", lambda: updates._install_update_macos(base, bundle=bundle))
        assert installed_text(bundle) == "old"

        # A download that fails leaves the bundle, and any leftovers of an earlier attempt, cleaned up.
        archive = root / ".OpenBox.app.update.zip"
        staging = root / ".OpenBox.app.staging"
        archive.write_bytes(b"stale")
        (staging / "junk").mkdir(parents=True)

        def failing_extract(archive_path, destination):
            raise ValueError("bad archive")

        with mock.patch.object(updates, "IS_MACOS", True), mock.patch.object(
            updates, "resolve_update_checksum", return_value="a" * 64
        ), mock.patch.object(updates, "verify_release_signature", return_value=True), mock.patch.object(
            updates, "download_file", lambda *args, **kwargs: Path(args[1]).write_bytes(b"zip")
        ), mock.patch.object(updates, "_macos_running_sessions", return_value=0), mock.patch.object(
            updates, "_ditto_extract", failing_extract
        ):
            expect_error("bad archive", lambda: updates._install_update_macos(base, bundle=bundle))
        assert not archive.exists() and not staging.exists()
        assert installed_text(bundle) == "old"

        def empty_extract(archive_path, destination):
            Path(destination).mkdir(parents=True)

        def wrong_version_extract(archive_path, destination):
            write_bundle(Path(destination) / "OpenBox.app", "1.0.0")

        def right_version_extract(archive_path, destination):
            write_bundle(Path(destination) / "OpenBox.app", "9.9.9")

        def no_version_extract(archive_path, destination):
            # A bundle with no readable Info.plist has no version at all; the
            # mismatch check used to be skipped for it (PC-118).
            target = Path(destination) / "OpenBox.app"
            (target / "Contents/MacOS").mkdir(parents=True)
            (target / "Contents/MacOS/OpenBox").write_text("new", encoding="utf-8")

        def download_zip(*args, **kwargs):
            Path(args[1]).write_bytes(b"zip")

        common = [
            mock.patch.object(updates, "IS_MACOS", True),
            mock.patch.object(updates, "resolve_update_checksum", return_value="a" * 64),
            mock.patch.object(updates, "verify_release_signature", return_value=True),
            mock.patch.object(updates, "download_file", download_zip),
            mock.patch.object(updates, "_macos_running_sessions", return_value=0),
            mock.patch.object(updates, "_verify_macos_bundle", lambda path: None),
        ]
        with contextlib.ExitStack() as stack:
            for patcher in common:
                stack.enter_context(patcher)
            stack.enter_context(mock.patch.object(updates, "_ditto_extract", empty_extract))
            expect_error("not an OpenBox app bundle", lambda: updates._install_update_macos(base, bundle=bundle))
        with contextlib.ExitStack() as stack:
            for patcher in common:
                stack.enter_context(patcher)
            stack.enter_context(mock.patch.object(updates, "_ditto_extract", wrong_version_extract))
            expect_error("holds version 1.0.0", lambda: updates._install_update_macos(base, bundle=bundle))
        with contextlib.ExitStack() as stack:
            for patcher in common:
                stack.enter_context(patcher)
            stack.enter_context(mock.patch.object(updates, "_ditto_extract", no_version_extract))
            expect_error("no version", lambda: updates._install_update_macos(base, bundle=bundle))
        assert installed_text(bundle) == "old"

        # The default bundle check is the codesign verifier; a failure there refuses the update.
        with contextlib.ExitStack() as stack:
            for patcher in common:
                stack.enter_context(patcher)
            stack.enter_context(mock.patch.object(updates, "_ditto_extract", right_version_extract))
            stack.enter_context(mock.patch.object(updates, "_verify_macos_bundle", side_effect=ValueError("not signed")))
            expect_error("not signed", lambda: updates._install_update_macos(base, bundle=bundle))
        assert installed_text(bundle) == "old"

        # The default extractor, verifier, and applier spawn carry a verified update through and remove the archive.
        spawned = []
        with contextlib.ExitStack() as stack:
            for patcher in common:
                stack.enter_context(patcher)
            stack.enter_context(mock.patch.object(updates, "_ditto_extract", right_version_extract))
            stack.enter_context(mock.patch.object(updates, "_verify_macos_bundle", lambda path: None))
            stack.enter_context(mock.patch.object(updates, "_spawn_macos_applier", lambda *args: spawned.append(args)))
            result = updates._install_update_macos(base, bundle=bundle)
        assert result["installed"] == "9.9.9" and len(spawned) == 1
        assert not (root / ".OpenBox.app.update.zip").exists()

        # The real extractor and verifier report their failures as refusals.
        with mock.patch.object(updates.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 1, stdout="", stderr="corrupt")
            expect_error("could not be extracted", lambda: updates._ditto_extract(root / "x.zip", root / "out"))
            expect_error("not a signed app bundle", lambda: updates._verify_macos_bundle(bundle))
        with mock.patch.object(updates.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout="", stderr="")
            updates._ditto_extract(root / "x.zip", root / "extracted")
            assert (root / "extracted").is_dir()
            updates._verify_macos_bundle(bundle)

        # An unreadable Info.plist has no version; the applier spawn runs the detached shell.
        (bundle / "Contents/Info.plist").write_bytes(b"not a plist")
        assert updates._macos_bundle_version(bundle) == ""
        with mock.patch.object(updates.subprocess, "Popen") as popen:
            updates._spawn_macos_applier(root / "apply.sh", 123, bundle, root / "staged")
        assert popen.call_args.args[0][:3] == ["/bin/sh", str(root / "apply.sh"), "123"]

    # Without the webapp state module, no game can be running.
    with mock.patch.dict(sys.modules, {"webapp_state": None}):
        assert updates._macos_running_sessions() == 0

    # The channel dispatches a macOS update to the bundle installer.
    with mock.patch.object(updates, "IS_MACOS", True), mock.patch.object(updates, "IS_WINDOWS", False), mock.patch.object(
        updates, "_install_update_macos", return_value={"installed": "9.9.9"}
    ) as install:
        update = {"available": True}
        assert updates.install_update(update, opener=None)["installed"] == "9.9.9"
        assert install.call_args.args[0] is update


if __name__ == "__main__":
    main()
