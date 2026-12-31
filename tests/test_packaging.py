#!/usr/bin/env python3
"""Packaging acceptance tests for OpenBox Linux distribution."""

import ast
import hashlib
import json
import os
from pathlib import Path
import re
import time
import subprocess
import sys
import tempfile
import shutil
from urllib.request import urlopen
from xml.etree import ElementTree

def _posix_only(function):
    """Skip packaging checks that only apply to the POSIX/AppImage flow."""
    def wrapper():
        if os.name == "nt":
            print(f"  {function.__name__}: skipped on Windows (POSIX packaging only)")
            return
        return function()
    return wrapper


def _linux_only(function):
    """Skip packaging checks that need the GNU/Linux install flow.

    macOS installs through the app bundle that ``scripts/build_macos_app.sh``
    produces; the Makefile install recipe uses GNU ``install -D``.
    """
    def wrapper():
        if sys.platform != "linux":
            print(f"  {function.__name__}: skipped off Linux (GNU install flow only)")
            return
        return function()
    return wrapper


def _repo_root() -> Path:
    candidate = Path(__file__).resolve().parent
    if (candidate / "runtime_modules.txt").is_file():
        return candidate
    if (candidate.parent / "runtime_modules.txt").is_file():
        return candidate.parent
    return candidate

ROOT = _repo_root()
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))
PYTHON_MODULES = [line.strip() for line in (ROOT / "runtime_modules.txt").read_text(encoding="utf-8").splitlines() if line.strip() and not line.lstrip().startswith("#")]
DATA_FILES = ["index.html", "openbox.svg"] + [f"static/{p.name}" for p in sorted((ROOT / "static").glob("*.js"))] + [f"static/{p.name}" for p in sorted((ROOT / "static").glob("*.css"))] + [f"locales/{p.name}" for p in sorted((ROOT / "locales").glob("*.json"))]

def _doc_path(name: str) -> Path:
    # Support both flat (docs at root) and docs/ layouts after reorg
    direct = ROOT / name
    if direct.is_file():
        return direct
    docs_path = ROOT / "docs" / name
    if docs_path.is_file():
        return docs_path
    # Fallback for adr etc. already in docs/ but name may include subpath
    return docs_path
STOCK_THEMES = [
    "Midnight Circuit.css",
    "Phosphor Terminal.css",
    "Harbor Light.css",
    "Cinema Marquee.css",
    "Nordic Mist.css",
]


def test_appdir_structure():
    appimage_path = os.environ.get("OPENBOX_APPIMAGE")
    appimage = Path(appimage_path or ROOT / "OpenBox-x86_64.AppImage").expanduser()
    if not appimage.exists():
        if appimage_path or os.environ.get("OPENBOX_REQUIRE_ARTIFACTS"):
            raise AssertionError(f"AppImage artifact not found: {appimage}")
        print("  skipping AppImage test (not built)")
        return
    if not appimage_path:
        source_mtime = max((ROOT / module).stat().st_mtime for module in PYTHON_MODULES)
        if appimage.stat().st_mtime < source_mtime:
            if os.environ.get("OPENBOX_REQUIRE_ARTIFACTS"):
                raise AssertionError("Bundled AppImage is older than the runtime source manifest")
            print("  skipping stale bundled AppImage; set OPENBOX_APPIMAGE to validate a rebuilt artifact")
            return
    appdir = ROOT / "squashfs-root"
    try:
        subprocess.run(
            [str(appimage), "--appimage-extract"],
            cwd=ROOT, capture_output=True, text=True, timeout=30,
            check=False,
        )
        assert appdir.is_dir(), "AppDir not extracted"
        assert (appdir / "AppRun").is_file(), "missing AppRun"
        assert (appdir / "usr" / "bin" / "openbox-server").exists(), "missing bundled openbox-server symlink"
        share = appdir / "usr" / "share" / "openbox"
        assert share.is_dir(), "missing openbox data dir"
        assert (share / "openbox-server").is_file(), "missing bundled openbox-server binary"
        assert (share / "app/plugin_runner_v2.py").is_file(), "missing plugin_runner_v2.py"
        assert not (appdir / "usr" / "bin" / "python3").exists(), "unexpected bundled python3 in Rust AppImage"
        assert (share / "openbox-launcher.sh").is_file(), "missing keyboard launcher"
        for data in DATA_FILES:
            assert (share / data).is_file(), f"missing {data} in AppImage"
        themes = share / "themes"
        assert themes.is_dir(), "missing themes dir in AppImage"
        for name in STOCK_THEMES:
            assert (themes / name).is_file(), f"missing stock theme {name}"
        desktop = appdir / "usr" / "share" / "applications" / "io.openbox.GameLauncher.desktop"
        assert desktop.is_file(), "missing desktop file"
        if appimage_path:
            content = desktop.read_text(encoding="utf-8")
            assert "Exec=AppRun %u" in content, "AppImage desktop entry must launch AppRun"
            assert "Icon=io.openbox.GameLauncher" in content, "AppImage desktop icon id must be unique"
            assert "X-AppImage-Version=" in content, "AppImage desktop entry must expose version"
        svg = appdir / "usr" / "share" / "icons" / "hicolor" / "scalable" / "apps" / "io.openbox.GameLauncher.svg"
        assert svg.is_file(), "missing icon"
        # AppStream requires the file name to match the component id, or
        # strict validation and AppImageHub ingestion fail (IN-29).
        metainfo = appdir / "usr" / "share" / "metainfo" / "io.openbox.GameLauncher.metainfo.xml"
        assert metainfo.is_file(), "missing metainfo"
        assert metainfo.read_text(encoding="utf-8").count("<id>io.openbox.GameLauncher</id>") == 1
        stale = appdir / "usr" / "share" / "metainfo" / "openbox.appdata.xml"
        assert not stale.exists(), "the AppImage must not install a mismatched metainfo name"
    finally:
        import shutil
        if appdir.is_dir():
            shutil.rmtree(appdir)
    print("  AppImage structure: ok")


def test_makefile_install():
    for name in ("openbox.sh", "openbox-native.sh"):
        script = ROOT / name
        assert script.exists(), f"missing {name}"
        assert os.access(script, os.X_OK), f"{name} not executable"
    print("  Makefile scripts: ok")


@_posix_only
def test_shell_launchers_route_headless_flags_past_the_native_host():
    """IN-26: ``openbox --help``/``--backup`` must not open the native window.

    The native host ignores every flag it does not parse and boots a plain
    window, so routing a server-side command to it silently did the wrong
    thing. Each launcher has to send these to openbox-server / web_app.py.
    """
    headless = [
        "--help",
        "--backup",
        "--restore-backup",
        "--launcher",
        "--game-mode",
        "--dump-contracts",
        "--check-library",
    ]
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        share = root / "share"
        share.mkdir()
        # The launchers resolve their share dir beside themselves, so both are
        # copied into the scratch share dir; otherwise openbox.sh would find
        # the real web_app.py and the assertions below would prove nothing.
        for launcher in ("openbox.sh", "openbox-native.sh"):
            copy = share / launcher
            copy.write_text((ROOT / launcher).read_text(encoding="utf-8"), encoding="utf-8")
            copy.chmod(0o755)
        # A stand-in web app records the arguments it was handed.
        (share / "web_app.py").write_text(
            "import os, pathlib, sys\n"
            "pathlib.Path(os.environ['OPENBOX_TEST_BACKEND']).write_text("
            "' '.join(sys.argv[1:]), encoding='utf-8')\n",
            encoding="utf-8",
        )
        # A stand-in native host proves when the GUI path was taken instead.
        fake_host = share / "native_host"
        fake_host.write_text(
            "#!/bin/sh\n: > \"$OPENBOX_TEST_HOST\"\n", encoding="utf-8"
        )
        fake_host.chmod(0o755)

        for launcher in ("openbox.sh", "openbox-native.sh"):
            for flag in headless:
                backend = root / f"{launcher}-{flag.lstrip('-')}.backend"
                host = root / f"{launcher}-{flag.lstrip('-')}.host"
                env = os.environ.copy()
                env.update(
                    {
                        "OPENBOX_BACKEND": "python",
                        "OPENBOX_NATIVE_HOST": str(fake_host),
                        "OPENBOX_SHARE": str(share),
                        "OPENBOX_TEST_BACKEND": str(backend),
                        "OPENBOX_TEST_HOST": str(host),
                    }
                )
                subprocess.run(
                    [str(share / launcher), flag],
                    env=env,
                    check=True,
                    timeout=60,
                    cwd=share,
                )
                assert backend.is_file(), f"{launcher} {flag} did not reach the backend"
                assert not host.exists(), f"{launcher} {flag} opened the native host"
                assert flag in backend.read_text(encoding="utf-8"), launcher
    print("  Launcher headless routing: ok")


@_posix_only
def test_openbox_sh_honours_openbox_python():
    """IN-26: openbox.sh ignored OPENBOX_PYTHON while the other launchers honoured it."""
    launcher = (ROOT / "openbox.sh").read_text(encoding="utf-8")
    # Structural check first: no bare interpreter call may survive, or a user
    # who pointed OpenBox at a specific Python gets a different one here.
    assert 'PYTHON="${OPENBOX_PYTHON:-python3}"' in launcher
    for line in launcher.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        assert not stripped.startswith("exec python3"), line
        assert " python3 -B " not in line, line

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        share = root / "share"
        share.mkdir()
        launcher_copy = share / "openbox.sh"
        launcher_copy.write_text(launcher, encoding="utf-8")
        launcher_copy.chmod(0o755)
        (share / "web_app.py").write_text("import sys\n", encoding="utf-8")
        marker = root / "interpreter"
        fake_python = root / "fake-python"
        fake_python.write_text(
            "#!/bin/sh\n"
            ': > "$OPENBOX_TEST_PYTHON"\n'
            'printf "%s\\n" "$*" > "$OPENBOX_TEST_PYTHON_ARGS"\n',
            encoding="utf-8",
        )
        fake_python.chmod(0o755)
        env = os.environ.copy()
        env.update(
            {
                "OPENBOX_BACKEND": "python",
                "OPENBOX_PYTHON": str(fake_python),
                "OPENBOX_SHARE": str(share),
                "OPENBOX_TEST_PYTHON": str(marker),
                "OPENBOX_TEST_PYTHON_ARGS": str(root / "interpreter-args"),
            }
        )
        subprocess.run(
            [str(launcher_copy), "--help"],
            env=env,
            check=True,
            timeout=60,
            cwd=share,
        )
        assert marker.is_file(), "openbox.sh did not use OPENBOX_PYTHON"
    print("  OPENBOX_PYTHON in openbox.sh: ok")


@_posix_only
def test_macos_path_is_prepended_before_anything_resolves_a_tool():
    """IN-26: the Homebrew PATH prepend ran after the server/python lookups."""
    for name in ("openbox.sh", "openbox-native.sh"):
        launcher = (ROOT / name).read_text(encoding="utf-8")
        path_block = launcher.index('if [ "$(uname -s)" = "Darwin" ]; then')
        assert path_block < launcher.index("SERVER_BIN=") or name == "openbox.sh", name
        assert path_block < launcher.index("is_headless_flag"), name
        if name == "openbox.sh":
            assert path_block < launcher.index("SERVER_BIN="), name
            assert path_block < launcher.index('PYTHON="${OPENBOX_PYTHON:-python3}"'), name
    print("  macOS PATH ordering: ok")


def test_windows_launchers_reject_the_store_python_alias():
    """IN-26: the Microsoft Store alias must never be chosen as the interpreter."""
    for name in ("openbox.ps1", "openbox-native.ps1", "scripts/install.ps1"):
        script = (ROOT / name).read_text(encoding="utf-8")
        assert "Microsoft\\WindowsApps\\" in script, f"{name} must reject the Store alias"
        assert "Test-PythonInterpreter" in script, f"{name} must verify the interpreter"
        assert "sys.version_info >= (3, 11)" in script, f"{name} must check the version"
    print("  Windows Store Python alias: ok")


@_posix_only
@_linux_only
def test_staged_install_locale_endpoints():
    """A staged Makefile install must serve every public locale endpoint."""
    locales = sorted((ROOT / "locales").glob("*.json"))
    assert locales, "expected source locale files"
    with tempfile.TemporaryDirectory() as directory:
        stage = Path(directory) / "stage"
        data_dir = Path(directory) / "data"
        # Skip the native-host compile while exercising the install recipe. The
        # web server is launched with --no-browser, so /bin/true is sufficient
        # as an install-time stand-in for the native binary.
        subprocess.run(
            [
                "make", "-o", "native-host", "install",
                f"DESTDIR={stage}", "PREFIX=/usr", "NATIVE_HOST=/bin/true",
            ],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        share = stage / "usr" / "share" / "openbox"
        for locale in locales:
            installed = share / "locales" / locale.name
            assert installed.is_file(), f"missing staged locale {locale.name}"
            assert installed.read_bytes() == locale.read_bytes()

        env = os.environ.copy()
        env["OPENBOX_DATA_DIR"] = str(data_dir)
        server = subprocess.Popen(
            [sys.executable, str(share / "web_app.py"), "--no-browser"],
            cwd=share,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            port_file = data_dir / "server.port"
            deadline = time.monotonic() + 15
            while not port_file.is_file() and time.monotonic() < deadline:
                if server.poll() is not None:
                    break
                time.sleep(0.05)
            assert port_file.is_file(), "staged web server did not publish a port"
            port = int(port_file.read_text(encoding="utf-8"))
            for locale in locales:
                with urlopen(f"http://127.0.0.1:{port}/locales/{locale.name}", timeout=5) as response:
                    assert response.status == 200
                    assert response.headers["Content-Type"].startswith("application/json")
                    assert json.loads(response.read()) == json.loads(locale.read_text(encoding="utf-8"))
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=10)
            stdout, stderr = server.communicate()
            if server.returncode and not (port_file.is_file() if "port_file" in locals() else False):
                raise AssertionError(f"staged web server failed: {stderr or stdout}")
    print("  Staged locale endpoints: ok")


def test_runtime_manifest():
    manifest = ROOT / "runtime_modules.txt"
    modules = [line.strip() for line in manifest.read_text(encoding="utf-8").splitlines() if line.strip() and not line.lstrip().startswith("#")]
    assert len(modules) == len(set(modules)), "runtime module manifest contains duplicates"
    missing = [module for module in modules if not (ROOT / module).is_file()]
    assert not missing, f"runtime module manifest has missing files: {missing}"
    assert "pkg/__init__.py" in modules, "missing pkg/__init__.py in runtime manifest"
    assert "pkg/parity/__init__.py" in modules, "missing pkg/parity/__init__.py in runtime manifest"
    for mod in modules:
        assert not mod.endswith(".pyc"), f"manifest should not contain pyc files: {mod}"
        assert not mod.startswith("build/"), f"manifest should not contain build files: {mod}"
    build_script = (ROOT / "scripts" / "build_appimage.sh").read_text(encoding="utf-8")
    flatpak = (ROOT / "packaging/io.openbox.GameLauncher.yml").read_text(encoding="utf-8")
    assert "openbox-server" in build_script
    assert "plugin_runner_v2.py" in build_script
    assert "runtime_modules.txt" in flatpak
    print("  Runtime module manifest: ok")


def test_runtime_import_closure():
    manifest = {
        line.strip() for line in (ROOT / "runtime_modules.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    # Support both flat (parity_*.py at root) and packaged (pkg/parity/) layouts
    local_stems = {}
    for path in [*ROOT.glob("*.py"), *ROOT.glob("pkg/parity/*.py")]:
        local_stems.setdefault(path.stem, path.name)
    # Also map pkg/parity names to their manifest paths for closure check
    manifest_names = {Path(m).stem: m for m in manifest if m.endswith(".py")}
    missing = set()
    for filename in manifest:
        if not filename.endswith(".py"):
            continue
        tree = ast.parse((ROOT / filename).read_text(encoding="utf-8"), filename=filename)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name.split(".", 1)[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module.split(".", 1)[0]]
            else:
                continue
            for name in names:
                if name in local_stems and name not in manifest_names:
                    missing.add(local_stems[name])
    assert not missing, f"runtime import closure is missing: {sorted(missing)}"
    print("  Runtime import closure: ok")


def test_sbom_artifact_inventory():
    from scripts.gen_sbom import build_sbom

    with tempfile.TemporaryDirectory() as directory:
        appdir = Path(directory) / "OpenBox.AppDir"
        (appdir / "usr" / "bin").mkdir(parents=True)
        artifact = appdir / "usr" / "bin" / "native_host"
        artifact.write_bytes(b"native host")
        (appdir / "current").symlink_to("usr/bin/native_host")
        components = build_sbom("1.1.0", include_stdlib=False, appdir=appdir)["components"]
        by_name = {component["name"]: component for component in components}
        assert by_name["usr/bin/native_host"]["hashes"][0]["content"] == hashlib.sha256(b"native host").hexdigest()
        assert by_name["current"]["properties"][-1]["value"] == "usr/bin/native_host"
        try:
            build_sbom("1.1.0", appdir=appdir / "missing")
            raise AssertionError("missing AppDir should fail")
        except ValueError:
            pass
    print("  SBOM AppDir inventory: ok")


def test_sbom_deterministic_output():
    with tempfile.TemporaryDirectory() as directory:
        out_path = Path(directory) / "sbom.json"
        cmd = [sys.executable, str(ROOT / "scripts" / "gen_sbom.py"), str(out_path)]
        subprocess.run(cmd, capture_output=True, text=True, check=True)
        assert out_path.is_file(), f"gen_sbom did not create {out_path}"
        content = out_path.read_text(encoding="utf-8")
        data = json.loads(content)
        # Verify deterministic sorted keys at top level
        assert list(data.keys()) == sorted(data.keys()), "top-level keys not sorted"
        assert "components" in data
        # Verify every component has sorted keys
        for comp in data["components"]:
            assert list(comp.keys()) == sorted(comp.keys()), f"component keys not sorted in {comp.get('name')}"
        # Also verify build/sbom.json path execution
        build_sbom_path = ROOT / "build" / "sbom.json"
        cmd_build = [sys.executable, str(ROOT / "scripts" / "gen_sbom.py"), str(build_sbom_path)]
        subprocess.run(cmd_build, capture_output=True, text=True, check=True)
        assert build_sbom_path.is_file()
        build_data = json.loads(build_sbom_path.read_text(encoding="utf-8"))
        assert list(build_data.keys()) == sorted(build_data.keys())
    print("  SBOM deterministic output: ok")

def test_sbom_hash_verification():
    from scripts.gen_sbom import build_sbom
    from updates import VERSION
    sbom = build_sbom(VERSION, include_stdlib=False)
    for comp in sbom["components"]:
        if comp.get("type") in ("library", "file") and "hashes" in comp:
            file_path = ROOT / comp["name"]
            if file_path.is_file():
                expected_hash = hashlib.sha256(file_path.read_bytes()).hexdigest()
                actual_hash = comp["hashes"][0]["content"]
                assert actual_hash == expected_hash, f"Hash mismatch for {comp['name']}: {actual_hash} != {expected_hash}"
    print("  SBOM hash verification: ok")


def _windows_powershell():
    """The Windows PowerShell host, when this machine has one."""
    return shutil.which("powershell") or shutil.which("pwsh")


def _run_launcher(launcher, arguments, share_dir, local_app_data=None):
    """Run a Windows launcher against a stand-in web app and return the result."""
    env = dict(os.environ)
    env["OPENBOX_SHARE"] = str(share_dir)
    env["OPENBOX_PYTHON"] = sys.executable
    env["PYTHONPATH"] = str(ROOT / "app") + os.pathsep + str(ROOT)
    if local_app_data is not None:
        # Keeps the install-dir candidate from reaching a real %LOCALAPPDATA%
        # install while the launcher resolves its share dir.
        env["LOCALAPPDATA"] = str(local_app_data)
    return subprocess.run(
        [_windows_powershell(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(launcher), *arguments],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=120, check=False,
    )


def test_windows_launchers():
    """Each Windows entry point resolves the share dir and forwards its flags."""
    if os.name != "nt" or not _windows_powershell():
        print("  Windows launchers: skipped (needs Windows PowerShell)")
        return
    for name in ("openbox.cmd", "openbox.ps1", "openbox-native.ps1"):
        assert (ROOT / name).is_file(), f"missing Windows launcher: {name}"

    with tempfile.TemporaryDirectory() as directory:
        share = Path(directory) / "share"
        share.mkdir()
        marker = Path(directory) / "argv.txt"
        # The stand-in records the flags it was handed, so a launcher that
        # resolved the wrong share dir or dropped arguments cannot pass.
        (share / "web_app.py").write_text(
            "import pathlib, sys\n"
            f"pathlib.Path({str(marker)!r}).write_text(' '.join(sys.argv[1:]), encoding='utf-8')\n",
            encoding="utf-8",
        )

        # ``--web`` opts out of the native host and forwards the rest verbatim.
        result = _run_launcher(ROOT / "openbox.ps1", ["--web", "--no-browser", "--width", "1024"], share)
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.read_text(encoding="utf-8") == "--no-browser --width 1024"

        # Without a native host the native launcher falls back to the web app
        # instead of failing.
        marker.unlink()
        result = _run_launcher(ROOT / "openbox-native.ps1", ["--no-browser", "--width", "1024"], share)
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.read_text(encoding="utf-8") == "--no-browser --width 1024"
        # Write-Warning lands on stdout when PowerShell's streams are redirected.
        assert "falling back" in result.stdout + result.stderr

        # The native host is started with Start-Process, which joins arguments
        # verbatim, so the launcher quotes them itself. A quoted value ending
        # in a backslash used to escape its own closing quote and swallow the
        # next argument. A python stand-in host records exactly what it got.
        recorded = Path(directory) / "host argv.txt"
        host_script = Path(directory) / "host.py"
        host_script.write_text(
            "import pathlib, sys\n"
            "pathlib.Path(sys.argv[1]).write_text('\\n'.join(sys.argv[2:]), encoding='utf-8')\n",
            encoding="utf-8",
        )
        os.environ["OPENBOX_NATIVE_HOST"] = sys.executable
        try:
            result = _run_launcher(
                ROOT / "openbox-native.ps1",
                [str(host_script), str(recorded), "C:\\My Games\\", "--width", "1024"],
                share,
            )
        finally:
            os.environ.pop("OPENBOX_NATIVE_HOST", None)
        assert result.returncode == 0, result.stdout + result.stderr
        assert recorded.read_text(encoding="utf-8").split("\n") == ["C:\\My Games\\", "--width", "1024"]

        # A launcher that cannot find web_app.py must fail loudly rather than
        # start something arbitrary. Its own directory is a candidate, so this
        # needs a copy outside the repo with every candidate pointed elsewhere.
        elsewhere = Path(directory) / "elsewhere"
        elsewhere.mkdir()
        shutil.copy2(ROOT / "openbox.ps1", elsewhere / "openbox.ps1")
        result = _run_launcher(elsewhere / "openbox.ps1", ["--web"], elsewhere, local_app_data=elsewhere)
        assert result.returncode != 0
        output = result.stdout + result.stderr
        assert "OpenBox share files" in output or "web_app.py" in output, output
    print("  Windows launchers: ok")


def test_windows_installer_contract():
    """scripts/install.ps1 pins the committed release key and parses."""
    installer = (ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")
    # The bootstrap anchor is the only thing standing between a download and an
    # install, so it must track the committed public key exactly.
    anchor = hashlib.sha256((ROOT / "openbox-release.pub").read_bytes()).hexdigest()
    assert anchor in installer, "install.ps1 must pin the committed release public key"
    pinned = re.search(r"\$ReleaseKeySha256 = '([0-9a-fA-F]{64})'", installer)
    assert pinned, "install.ps1 must pin the trust anchor as a 64-hex SHA-256"
    assert pinned.group(1).lower() == anchor, "install.ps1 anchor must equal sha256(openbox-release.pub)"
    assert "share\\openbox" in installer, "install.ps1 must install into the share dir the launchers resolve"
    assert "updates.py" in installer, "install.ps1 must verify signatures with the in-repo verifier"

    if os.name != "nt" or not _windows_powershell():
        print("  Windows installer: contract ok (parse check needs Windows PowerShell)")
        return
    env = dict(os.environ)
    for name in ("scripts/install.ps1", "openbox.ps1", "openbox-native.ps1"):
        env["OPENBOX_SCRIPT_UNDER_TEST"] = str(ROOT / name)
        result = subprocess.run(
            [_windows_powershell(), "-NoProfile", "-Command",
             "$null = [scriptblock]::Create((Get-Content -Raw -LiteralPath $env:OPENBOX_SCRIPT_UNDER_TEST))"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=120, check=False,
        )
        assert result.returncode == 0, f"{name} does not parse: {result.stderr}"
    print("  Windows installer: ok")


def test_windows_installer_rollback():
    """install.ps1 must restore the previous tree when desktop registration fails.

    The script is PowerShell, so this is a structural tripwire rather than an
    execution test: it pins that a backup is taken before the new tree
    replaces the old one, that the rollback hook is registered immediately
    after the replace, and that a simulated post-replace desktop-entry failure
    invokes the hook — removing the broken tree and moving the backup back —
    before the installer dies.
    """
    installer = (ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")
    backup_move = "Move-Item -LiteralPath $target -Destination $previous"
    replace_move = "Move-Item -LiteralPath $tree -Destination $target"
    hook = "$RestorePreviousInstall"
    assert backup_move in installer, "install.ps1 must back up the old tree before replacing it"
    assert replace_move in installer, "install.ps1 must move the new tree into place"
    assert installer.index(backup_move) < installer.index(replace_move), \
        "the backup must be taken before the new tree replaces the old one"
    assert hook in installer, "install.ps1 must register a rollback hook"
    assert installer.index(replace_move) < installer.index(hook), \
        "the rollback hook must be registered immediately after the replace"
    desktop_entry = "install-desktop-entry (Join-Path $target 'openbox.cmd')"
    assert desktop_entry in installer
    assert installer.index(hook) < installer.index(desktop_entry), \
        "the rollback hook must be registered before desktop-entry registration"
    # The hook body itself must remove the broken new tree and move the
    # previous tree back into place.
    hook_def = "$RestorePreviousInstall = {"
    assert hook_def in installer
    hook_body = installer.split(hook_def, 1)[1].split(desktop_entry, 1)[0]
    assert "Remove-Item -LiteralPath $target -Recurse -Force" in hook_body, \
        "rollback must remove the broken new tree"
    assert "Move-Item -LiteralPath $previous -Destination $target" in hook_body, \
        "rollback must restore the previous tree"
    # A simulated post-replace failure: everything after the desktop-entry
    # invocation is the failure path under test. It must invoke the rollback
    # hook before the installer dies.
    failure_path = installer.split(desktop_entry, 1)[1]
    assert "$LASTEXITCODE" in failure_path, "desktop-entry failure must be detected via $LASTEXITCODE"
    invoke = "& $RestorePreviousInstall"
    assert invoke in failure_path, "a post-replace failure must invoke the rollback hook"
    die = "Die 'Could not register the desktop integration.'"
    assert die in failure_path
    assert failure_path.index(invoke) < failure_path.index(die), \
        "the previous tree must be restored before the installer dies"
    print("  Windows installer rollback: ok")


def test_build_appimage_validation():
    build_script = (ROOT / "scripts" / "build_appimage.sh").read_text(encoding="utf-8")
    assert "openbox-server" in build_script
    assert "missing openbox-server binary" in build_script
    assert "sbom-manifest.json" in build_script
    assert "gen_sbom.py" in build_script
    print("  Build AppImage validation: ok")


def test_macos_sbom_inventories_the_bundled_binaries():
    """IN-33: the macOS SBOM started below the bundle and lost both Mach-O files.

    ``--appdir "$share"`` inventoried ``Contents/Resources/openbox`` only, so
    ``OpenBox-<ver>-macos-sbom.json`` named neither ``Contents/MacOS/OpenBox``
    (native host) nor ``Contents/MacOS/openbox-server`` (Rust server).
    """
    from scripts.verify_sbom_artifacts import inventory_problems, main as verify_main
    from scripts.gen_sbom import build_sbom

    build_script = (ROOT / "scripts" / "build_macos_app.sh").read_text(encoding="utf-8")
    assert '--appdir "$bundle"' in build_script, "the macOS SBOM must inventory the whole .app"
    assert '--appdir "$share"' not in build_script
    assert "verify_sbom_artifacts.py" in build_script, \
        "the packager must check that the SBOM names the bundled binaries"

    with tempfile.TemporaryDirectory() as directory:
        bundle = Path(directory) / "OpenBox.app"
        (bundle / "Contents" / "MacOS").mkdir(parents=True)
        (bundle / "Contents" / "MacOS" / "OpenBox").write_bytes(b"native host")
        (bundle / "Contents" / "MacOS" / "openbox-server").write_bytes(b"rust server")
        (bundle / "Contents" / "Resources" / "openbox").mkdir(parents=True)
        (bundle / "Contents" / "Resources" / "openbox" / "index.html").write_text("ok", encoding="utf-8")
        required = ["Contents/MacOS/OpenBox", "Contents/MacOS/openbox-server"]

        whole = build_sbom("1.1.0", include_stdlib=False, appdir=bundle)
        assert inventory_problems(whole, required) == []

        # The pre-fix inventory root: the same bundle minus every Mach-O file.
        resources_only = build_sbom(
            "1.1.0", include_stdlib=False, appdir=bundle / "Contents" / "Resources" / "openbox"
        )
        assert inventory_problems(resources_only, required) == [
            "Contents/MacOS/OpenBox: not in the SBOM inventory",
            "Contents/MacOS/openbox-server: not in the SBOM inventory",
        ]

        sbom_path = Path(directory) / "sbom.json"
        sbom_path.write_text(json.dumps(whole), encoding="utf-8")
        assert verify_main([str(sbom_path), *required]) == 0
        sbom_path.write_text(json.dumps(resources_only), encoding="utf-8")
        assert verify_main([str(sbom_path), *required]) == 1

    # A binary listed without a hash is still an unverifiable claim.
    assert inventory_problems(
        {"components": [{"type": "file", "name": "Contents/MacOS/OpenBox"}]},
        ["Contents/MacOS/OpenBox"],
    ) == ["Contents/MacOS/OpenBox: inventoried without a SHA-256 hash"]
    print("  macOS SBOM binary inventory: ok")


def test_macos_closing_message_does_not_claim_ad_hoc_for_a_developer_id_build():
    """IN-33: the ad-hoc "Open Anyway" line printed for notarized builds too."""
    build_script = (ROOT / "scripts" / "build_macos_app.sh").read_text(encoding="utf-8")
    message_tail = build_script[build_script.index('say "Built $output"'):]
    ad_hoc = 'say "The bundle is ad-hoc signed: the first launch needs Privacy & Security > Open Anyway."'
    assert ad_hoc in message_tail, "the ad-hoc build must keep the Gatekeeper hint"
    assert message_tail.index('if [ -n "$identity" ]; then') < message_tail.index(ad_hoc), (
        "the ad-hoc hint must sit in the no-Developer-ID branch"
    )
    assert "It is notarized and stapled" in message_tail
    print("  macOS signing message: ok")


def _ci_job_block(job_name: str) -> str:
    content = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert f"{job_name}:" in content, f"missing CI job {job_name}"
    block = content.split(f"{job_name}:", 1)[1]
    next_job = re.search(r"\n  [a-z0-9-]+:\n", block)
    if next_job:
        block = block[: next_job.start()]
    assert "continue-on-error: true" not in block, f"{job_name} must not use continue-on-error"
    return block


def test_desktop_and_appstream_validate_subprocess():
    if shutil.which("desktop-file-validate") is None or shutil.which("appstreamcli") is None:
        print("  Desktop/AppStream validators: skipped (tools not installed)")
        return
    subprocess.run(["desktop-file-validate", str(ROOT / "packaging/openbox.desktop")], check=True)
    subprocess.run(
        ["appstreamcli", "validate", "--no-net", str(ROOT / "packaging/openbox.metainfo.xml")],
        check=True,
    )
    print("  Desktop/AppStream validators: ok")


def test_ci_desktop_appstream_job():
    block = _ci_job_block("desktop-appstream")
    assert "desktop-file-validate packaging/openbox.desktop" in block
    assert "appstreamcli validate --no-net packaging/openbox.metainfo.xml" in block
    print("  CI desktop-appstream job: ok")


def _flatpak_dry_run_supported() -> bool:
    if shutil.which("flatpak-builder") is None:
        return False
    probe = subprocess.run(
        ["flatpak-builder", "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    return probe.returncode != 1 or "Unknown option" not in (probe.stderr or "")


def test_flatpak_validate_subprocess():
    if _flatpak_dry_run_supported():
        subprocess.run(
            [
                "flatpak-builder",
                "--dry-run",
                "--force-clean",
                "/tmp/ob-flatpak-dry",
                str(ROOT / "packaging/io.openbox.GameLauncher.yml"),
            ],
            check=True,
        )
    else:
        print("  Flatpak dry-run: skipped locally (unsupported; CI flatpak-validate is required gate)")
        subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts" / "validate_flatpak_manifest.py")],
            check=True,
        )
    if shutil.which("appstreamcli") is None:
        print("  Flatpak dry-run validator: skipped (appstreamcli not installed)")
        return
    subprocess.run(
        ["appstreamcli", "validate", "--no-net", str(ROOT / "packaging/openbox.metainfo.xml")],
        check=True,
    )
    print("  Flatpak dry-run validator: ok")


def test_ci_flatpak_validate_job():
    block = _ci_job_block("flatpak-validate")
    assert "flatpak-builder --dry-run --force-clean /tmp/ob-flatpak-dry packaging/io.openbox.GameLauncher.yml" in block
    print("  CI flatpak-validate job: ok")


def test_flatpak_manifest():
    manifest = ROOT / "packaging/io.openbox.GameLauncher.yml"
    assert manifest.exists(), "missing Flatpak manifest"
    content = manifest.read_text(encoding="utf-8")
    assert "app-id: io.openbox.GameLauncher" in content
    assert "runtime: org.gnome.Platform" in content
    assert "runtime-version: '51'" in content
    assert "command: openbox" in content
    assert "openbox.sh" in content
    runtime_modules = (ROOT / "runtime_modules.txt").read_text(encoding="utf-8")
    assert "openbox_logging.py" in runtime_modules
    assert "openbox-release.pub" in runtime_modules
    assert "runtime_modules.txt" in content
    assert "openbox.svg" in content
    print("  Flatpak manifest: ok")


def test_flatpak_icon_is_square():
    root = ElementTree.parse(ROOT / "openbox.svg").getroot()
    view_box = [float(value) for value in (root.get("viewBox") or "").split()]
    assert len(view_box) == 4, "openbox.svg must declare a four-value viewBox"
    assert view_box[2] == view_box[3], "Flatpak app icons must use a square viewBox"
    assert float(root.get("width", "0")) == float(root.get("height", "-1"))
    print("  Flatpak icon geometry: square")


def test_release_flatpak_workflow():
    workflow = ROOT / ".github" / "workflows" / "release-flatpak.yml"
    assert workflow.is_file(), "missing release Flatpak workflow"
    content = workflow.read_text(encoding="utf-8")
    assert "ubuntu-24.04" in content
    assert "io.openbox.GameLauncher.yml" in content
    assert "flatpak build-bundle" in content
    assert "group: release-publish-${{ github.ref_name }}" in content
    assert "body_path: docs/RELEASE_NOTES.md" in content
    appimage = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "group: release-publish-${{ github.ref_name }}" in appimage
    print("  Release Flatpak workflow: ok")


def test_desktop_entry():
    desktop = ROOT / "packaging/openbox.desktop"
    content = desktop.read_text(encoding="utf-8")
    assert "Name=OpenBox Game Launcher" in content
    assert "Icon=io.openbox.GameLauncher" in content
    assert "Categories=Game" in content
    assert "Type=Application" in content
    assert "x-scheme-handler/openbox" in content
    print("  Desktop entry: ok")


def test_metainfo():
    xml = ROOT / "packaging/openbox.metainfo.xml"
    content = xml.read_text(encoding="utf-8")
    # The file must parse. appstreamcli and flatpak-builder are the CI gates
    # that catch malformed markup, but they only run on Linux runners, so the
    # well-formedness check lives here too.
    try:
        ElementTree.fromstring(content)
    except ElementTree.ParseError as exc:
        raise AssertionError(f"openbox.metainfo.xml is not well-formed XML: {exc}") from exc
    assert "io.openbox.GameLauncher" in content
    assert '<launchable type="desktop-id">io.openbox.GameLauncher.desktop</launchable>' in content
    assert "<name>OpenBox Game Launcher</name>" in content
    assert "unrelated to the Openbox Linux window manager" in content
    assert "AGPL-3.0" in content
    assert "release version" in content
    print("  Metainfo XML: ok")


def test_legal_policy():
    from updates import VERSION

    disclaimer = (_doc_path("DISCLAIMER.md")).read_text(encoding="utf-8")
    trademarks = (_doc_path("TRADEMARKS.md")).read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    security = (_doc_path("SECURITY.md")).read_text(encoding="utf-8")
    assert "https://github.com/contact/dmca" in disclaimer
    assert "github-trademark-policy" in disclaimer
    assert "security/advisories/new" in disclaimer
    assert "TRADEMARKS.md" in disclaimer and "TRADEMARKS.md" in readme
    assert "clean-room" not in disclaimer
    assert "15 U.S.C." not in disclaimer
    assert "Openbox window manager" in trademarks
    assert "| 0.8.x | No — upgrade required |" in security
    assert "| 1.0.x | No — upgrade required |" in security
    # The supported-versions table must mark the minor line of the declared
    # version as current, so a release only has to bump updates.py.
    supported = ".".join(VERSION.split(".")[:2])
    assert f"| {supported}.x | Yes (current) |" in security, f"SECURITY.md should mark {supported}.x current"
    assert "| 1.11.x | No — upgrade required |" in security
    assert "| < 0.4.0 | No |" in security
    print("  Legal policy: ok")


def test_version_consistency():
    from updates import VERSION
    metainfo = ROOT / "packaging/openbox.metainfo.xml"
    content = metainfo.read_text(encoding="utf-8")
    assert f'version="{VERSION}"' in content, f"Version mismatch: updates={VERSION}"
    parity = (_doc_path("PARITY.md")).read_text(encoding="utf-8")
    assert f"**v{VERSION}**" in parity, f"PARITY.md latest release should be v{VERSION}"
    bug_report = (ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml").read_text(encoding="utf-8")
    assert f"v{VERSION}" in bug_report, f"bug_report.yml should mention v{VERSION}"
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"Release-v{VERSION}" in readme, f"README release badge should be v{VERSION}"
    assert "cd OpenBoxGL" in readme, "README clone steps should cd into OpenBoxGL"
    print("  Version consistency: ok")


def test_update_verification():
    from updates import version_tuple
    assert version_tuple("0.1.0") < version_tuple("0.2.0")
    assert version_tuple("1.0.0") > version_tuple("0.9.9")
    assert version_tuple("1.2.3") == version_tuple("1.2.3")
    installer = (ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")
    assert "RELEASE_KEY_SHA256" in installer
    assert "openssl pkeyutl -verify" in installer
    assert "SIG_ASSET" in installer
    assert 'OPENBOX_ARCH' in installer
    assert 'OpenBox-${arch}.AppImage' in installer
    assert 'aarch64|arm64' in installer
    pinned = re.search(r'RELEASE_KEY_SHA256="([0-9a-f]{64})"', installer)
    assert pinned, "installer must pin a SHA-256 trust anchor"
    assert pinned.group(1) == hashlib.sha256((ROOT / "openbox-release.pub").read_bytes()).hexdigest()
    print("  Update version logic: ok")


def test_appimage_update_info():
    build_script = ROOT / "scripts" / "build_appimage.sh"
    content = build_script.read_text(encoding="utf-8")
    assert "OPENBOX_UPDATE_INFORMATION" in content
    assert "gh-releases-zsync|vindeckyy|OpenBoxGL|latest" in content
    assert "OPENBOX_APPDIR" in content
    assert "tool_sha256" in content
    print("  AppImage update info: ok")


@_posix_only
@_linux_only
def test_appimage_library_scope():
    build_script = (ROOT / "scripts" / "build_appimage.sh").read_text(encoding="utf-8")
    app_run = build_script.split('install -m 755 /dev/stdin "$appdir/AppRun" <<\'EOF\'', 1)[1].split("\nEOF\n", 1)[0]
    native_launcher = (ROOT / "openbox-native.sh").read_text(encoding="utf-8")
    assert "OPENBOX_BUNDLED_LIB_PATH" in app_run
    assert "unset LD_LIBRARY_PATH" in app_run
    assert "export LD_LIBRARY_PATH" not in app_run
    assert "env LD_LIBRARY_PATH=\"$OPENBOX_BUNDLED_LIB_PATH\" \"$HOST_BIN\"" in native_launcher
    assert "env LD_LIBRARY_PATH=\"$OPENBOX_BUNDLED_LIB_PATH\" \"${OPENBOX_PYTHON:-python3}\"" in native_launcher
    assert "export LD_LIBRARY_PATH" not in native_launcher
    # The shell launcher itself runs without the bundled library path. Only
    # the native binary receives it, so host shell commands cannot resolve
    # AppImage-provided readline or ncurses symbols.
    assert app_run.index("unset LD_LIBRARY_PATH") < app_run.index("openbox-native.sh")

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        share = root / "usr" / "share" / "openbox"
        (root / "usr" / "bin").mkdir(parents=True)
        share.mkdir(parents=True)
        app_run_path = root / "AppRun"
        app_run_path.write_text("#!/bin/bash\n" + app_run + "\n", encoding="utf-8")
        app_run_path.chmod(0o755)
        (share / "openbox-native.sh").write_text((ROOT / "openbox-native.sh").read_text(encoding="utf-8"))
        (share / "openbox-native.sh").chmod(0o755)
        marker = root / "native-env"
        native = share / "native_host"
        native.write_text("#!/bin/sh\nprintf '%s' \"$LD_LIBRARY_PATH\" > \"$OPENBOX_TEST_ENV\"\n", encoding="utf-8")
        native.chmod(0o755)
        env = os.environ.copy()
        env.update({
            "HOME": str(root),
            "OPENBOX_DATA_DIR": str(root / "data"),
            "OPENBOX_TEST_ENV": str(marker),
            "LD_LIBRARY_PATH": "/host/incompatible/readline",
        })
        subprocess.run([str(app_run_path)], env=env, check=True, timeout=10)
        assert marker.read_text(encoding="utf-8") == f"{root / 'usr' / 'lib'}:{root / 'usr' / 'lib64'}"

        marker.unlink()
        native.unlink()
        server_bin = share / "openbox-server"
        server_bin.write_text("#!/bin/sh\nprintf '%s' \"$LD_LIBRARY_PATH\" > \"$OPENBOX_TEST_ENV\"\n", encoding="utf-8")
        server_bin.chmod(0o755)
        subprocess.run([str(app_run_path)], env=env, check=True, timeout=10)
        assert marker.read_text(encoding="utf-8") == f"{root / 'usr' / 'lib'}:{root / 'usr' / 'lib64'}"
    print("  AppImage library scope: ok")


def test_release_workflow():
    workflow = ROOT / ".github" / "workflows" / "release.yml"
    assert workflow.is_file(), "missing release workflow"
    content = workflow.read_text(encoding="utf-8")
    assert "ubuntu-22.04" in content
    assert "ubuntu-latest" not in content
    assert "tags:" in content and '"v*"' in content
    assert "scripts/build_appimage.sh" in content
    assert "target_commitish: ${{ github.sha }}" in content
    # Two-arch build matrix (ADR 0024): x86_64 on ubuntu-22.04, aarch64 on
    # ubuntu-24.04-arm (ubuntu-22.04-arm deprecates 2026-09-17).
    assert "matrix.arch" in content
    assert "ubuntu-24.04-arm" in content
    assert "OPENBOX_ARCH:" in content
    assert 'sha256sum "OpenBox-${{ matrix.arch }}.AppImage"' in content
    # Both arches are published as signed release assets.
    assert "OpenBox-x86_64.AppImage" in content
    assert "OpenBox-x86_64.AppImage.zsync" in content
    assert "OpenBox-x86_64.AppImage.sha256" in content
    assert "OpenBox-x86_64.AppImage.sig" in content
    assert "OpenBox-aarch64.AppImage" in content
    assert "OpenBox-aarch64.AppImage.zsync" in content
    assert "OpenBox-aarch64.AppImage.sha256" in content
    assert "OpenBox-aarch64.AppImage.sig" in content
    assert "openbox-release.pub" in content
    assert "OPENBOX_SIGNING_KEY is required" in content
    assert "persist-credentials: false" in content
    assert "actions/upload-artifact@" in content
    assert "overwrite_files: false" in content
    assert "softprops/action-gh-release@" in content
    assert "contents: write" in content
    # The Windows portable channel is built, attested and signed by the same
    # release (ADR 0048).
    assert "windows-latest" in content
    assert "openbox-release-assets-windows" in content
    assert "OpenBox-x86_64-windows.zip" in content
    assert "OpenBox-x86_64-windows.zip.sig" in content
    # The compiled host ships twice: inside the zip, and as its own signed and
    # attested asset for source checkouts.
    assert "OpenBox-x86_64-windows-native-host.exe" in content
    assert "OpenBox-x86_64-windows-native-host.exe.sha256" in content
    # The ARM64 lane mirrors x86_64: windows-11-arm builds the same zip and
    # host under arm64 names, attests both, and the publish job signs and
    # uploads them (ADR 0095, W5-03/W5-07).
    assert "windows-11-arm" in content
    assert "build-windows-arm64" in content
    assert "attest-windows-arm64" in content
    assert "openbox-release-assets-windows-arm64" in content
    assert "OpenBox-arm64-windows.zip" in content
    assert "OpenBox-arm64-windows.zip.sha256" in content
    assert "OpenBox-arm64-windows.zip.sig" in content
    assert "OpenBox-arm64-windows-native-host.exe" in content
    assert "OpenBox-arm64-windows-native-host.exe.sha256" in content
    assert "OpenBox-arm64-windows-native-host.exe.sig" in content
    assert "arm64-windows-sbom" in content
    assert "scripts/install.ps1" in content
    print("  Release workflow: ok")


def test_macos_installer_verifier_pin():
    """scripts/install-macos.sh hashes the downloaded verifier before running it.

    The verifier arrives over the same untrusted release URL as the bundle, so
    executing it unchecked is remote code execution that also bypasses the
    pinned key anchor and the Ed25519 check. The pin must be the SHA-256 of the
    scripts/verify_release.py the release workflow ships beside the installer.
    """
    installer = (ROOT / "scripts" / "install-macos.sh").read_text(encoding="utf-8")
    digest = hashlib.sha256((ROOT / "scripts" / "verify_release.py").read_bytes()).hexdigest()
    pinned = re.search(r'^VERIFIER_SHA256="([0-9a-f]{64})"$', installer, re.MULTILINE)
    assert pinned, "install-macos.sh must pin the release verifier's SHA-256"
    assert pinned.group(1) == digest, "VERIFIER_SHA256 must equal sha256(scripts/verify_release.py)"
    hash_check = 'shasum -a 256 "$TMP_DIR/$VERIFIER_ASSET"'
    assert hash_check in installer, "install-macos.sh must hash the downloaded verifier"
    assert "actual_verifier_hash" in installer and "$VERIFIER_SHA256" in installer, \
        "install-macos.sh must compare the verifier hash to the pin"
    run = re.search(r'^python3 "\$TMP_DIR/\$VERIFIER_ASSET"', installer, re.MULTILINE)
    assert run, "install-macos.sh must run the downloaded verifier"
    assert installer.index(hash_check) < run.start(), \
        "the verifier hash check must happen before python3 executes the download"
    fetch = installer.index('fetch "$BASE/$VERIFIER_ASSET"')
    assert fetch < installer.index(hash_check), "the verifier must be hashed after it is downloaded"
    assert installer.count('python3 "$TMP_DIR/') == 1, \
        "the downloaded verifier may only be executed once, behind the hash check"
    key_pin = re.search(r'^RELEASE_KEY_SHA256="([0-9a-f]{64})"$', installer, re.MULTILINE)
    assert key_pin, "install-macos.sh must keep the pinned release key"
    assert key_pin.group(1) == hashlib.sha256((ROOT / "openbox-release.pub").read_bytes()).hexdigest()
    print("  macOS installer verifier pin: ok")


def _macos_cli_shim_source() -> str:
    """The CLI shim scripts/build_macos_app.sh writes into the bundle."""
    build = (ROOT / "scripts" / "build_macos_app.sh").read_text(encoding="utf-8")
    marker = "<<'SHIM'\n"
    start = build.index(marker) + len(marker)
    end = build.index("\nSHIM\n", start)
    return build[start:end] + "\n"


def test_windows_launcher_positional_binding_contract():
    """openbox.ps1 must not bind Position 0 to the share dir.

    With the default ``PositionalBinding``, PowerShell reserved position 0 for
    ``$Share``, so `openbox.cmd --web`, `openbox.cmd --play 42` and every
    `openbox://...` protocol activation bound the flag or URL to the share dir
    and left ``$Arguments`` empty. The launcher also has to export
    OPENBOX_SHARE, because openbox-native.ps1 reads the share dir from that
    variable and nothing else.
    """
    launcher = (ROOT / "openbox.ps1").read_text(encoding="utf-8")
    header = launcher[:launcher.index("param(")]
    assert "CmdletBinding(PositionalBinding = $false)" in header, \
        "openbox.ps1 must disable positional binding so flags reach $Arguments"
    assert "ValueFromRemainingArguments" in launcher
    share_export = "$env:OPENBOX_SHARE = $script:ShareDir"
    assert share_export in launcher, "openbox.ps1 must export OPENBOX_SHARE"
    assert launcher.index(share_export) < launcher.index("Find-NativeHost\n"), \
        "OPENBOX_SHARE must be exported before the native launcher is resolved"
    # `-Share C:\custom` still works: the parameter itself remains.
    assert re.search(r"\[string\] \$Share", launcher), "openbox.ps1 must keep -Share"
    print("  Windows launcher positional binding: ok")


def _write_recording_native_launcher(directory: Path) -> Path:
    """A stand-in openbox-native.ps1 that records the arguments it was handed."""
    launcher = directory / "openbox-native.ps1"
    launcher.write_text(
        "$target = $env:OPENBOX_TEST_ARGV_FILE\n"
        "Set-Content -LiteralPath $target -NoNewline -Value ($args -join \"`n\")\n"
        "exit 0\n",
        encoding="utf-8",
    )
    return launcher


def test_windows_launcher_forwards_flags_and_deeplinks():
    """A flag or `openbox://` URL must reach the launcher, not `$Share`.

    Runs the real openbox.ps1 beside a stand-in native launcher, so the only
    thing under test is the parameter binding: `--web` must skip the native
    launcher, and a protocol URL must arrive as an argument.
    """
    if os.name != "nt" or not _windows_powershell():
        print("  Windows launcher flags and deeplinks: skipped (needs Windows PowerShell)")
        return
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        local_app_data = root / "appdata"
        share = local_app_data / "OpenBox" / "share" / "openbox"
        share.mkdir(parents=True)
        marker = root / "web-argv.txt"
        (share / "web_app.py").write_text(
            "import pathlib, sys\n"
            f"pathlib.Path({str(marker)!r}).write_text(' '.join(sys.argv[1:]), encoding='utf-8')\n",
            encoding="utf-8",
        )

        launcher_dir = root / "bin"
        launcher_dir.mkdir()
        shutil.copy2(ROOT / "openbox.ps1", launcher_dir / "openbox.ps1")
        _write_recording_native_launcher(launcher_dir)
        argv_file = root / "native-argv.txt"
        os.environ["OPENBOX_TEST_ARGV_FILE"] = str(argv_file)

        def run(arguments):
            env = dict(os.environ)
            env.pop("OPENBOX_SHARE", None)  # resolution must not need the env var
            env["OPENBOX_PYTHON"] = sys.executable
            env["LOCALAPPDATA"] = str(local_app_data)
            env["OPENBOX_TEST_ARGV_FILE"] = str(argv_file)
            return subprocess.run(
                [_windows_powershell(), "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-File", str(launcher_dir / "openbox.ps1"), *arguments],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=env, timeout=120, check=False,
            )

        # `openbox.cmd --web --no-browser --width 1024`: --web is positional and
        # must reach $Arguments so the native launcher is skipped. Before the
        # fix it bound to $Share and the native launcher ran instead.
        result = run(["--web", "--no-browser", "--width", "1024"])
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.is_file(), " --web must run the web app, not the native launcher"
        assert marker.read_text(encoding="utf-8") == "--no-browser --width 1024", \
            marker.read_text(encoding="utf-8")

        # `openbox://launch/42`: the protocol URL is an argument, not the share
        # dir, so the native launcher receives it verbatim.
        marker.unlink()
        result = run(["openbox://launch/42"])
        assert result.returncode == 0, result.stdout + result.stderr
        assert argv_file.is_file(), "the native launcher must be invoked for a deeplink"
        assert argv_file.read_text(encoding="utf-8") == "openbox://launch/42", \
            argv_file.read_text(encoding="utf-8")

        # `-Share <dir>` still works as a named parameter and is handed on
        # through OPENBOX_SHARE.
        argv_file.unlink()
        result = run(["-Share", str(share), "openbox://launch/7"])
        assert result.returncode == 0, result.stdout + result.stderr
        assert argv_file.read_text(encoding="utf-8") == "openbox://launch/7"
    print("  Windows launcher flags and deeplinks: ok")


def _write_stub(path: Path, label: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/bash\n"
        f'echo "{label}:$*"\n'
        'echo "root:${OPENBOX_ROOT:-}"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


@_posix_only
def test_macos_cli_shim_resolves_through_a_symlink():
    """`openbox` must work through the ~/.local/bin link install-macos.sh makes.

    The shim locates the bundle by walking up from its own path, so resolving
    the link is the difference between "/Contents/MacOS/OpenBox" and the real
    bundle. install-macos.sh:81 creates exactly this link, which made every
    installed CLI invocation fail with "No such file or directory".
    """
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        bundle = root / "Applications" / "OpenBox.app"
        shim = bundle / "Contents" / "Resources" / "bin" / "openbox"
        shim.parent.mkdir(parents=True)
        shim.write_text(_macos_cli_shim_source(), encoding="utf-8")
        shim.chmod(0o755)
        share = bundle / "Contents" / "Resources" / "openbox"
        share.mkdir(parents=True)
        _write_stub(bundle / "Contents" / "MacOS" / "openbox-server", "server")
        _write_stub(bundle / "Contents" / "MacOS" / "OpenBox", "gui")

        expected_root = f"root:{share.resolve()}"

        # The installer's link is absolute, in a directory three levels deep.
        absolute_link = root / "local" / "bin" / "openbox"
        absolute_link.parent.mkdir(parents=True)
        absolute_link.symlink_to(shim)

        # A headless command execs the server and never the GUI host.
        result = subprocess.run(
            [str(absolute_link), "--dump-contracts"], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines()[:2] == ["server:--dump-contracts", expected_root], \
            f"the symlinked shim resolved the wrong bundle: {result.stdout!r}"

        # --web strips itself and forwards the rest to the server.
        result = subprocess.run(
            [str(absolute_link), "--web", "--no-browser"], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines()[:2] == ["server:--no-browser", expected_root]

        # Everything else reaches the native host with its arguments intact.
        result = subprocess.run(
            [str(absolute_link), "openbox://launch/42"], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines()[:2] == ["gui:openbox://launch/42", expected_root]

        # A relative link, and a link to a link, resolve the same way.
        relative_dir = root / "relative" / "bin"
        relative_dir.mkdir(parents=True)
        relative_link = relative_dir / "openbox"
        relative_link.symlink_to(os.path.relpath(shim, relative_dir))
        chained_link = root / "chained"
        chained_link.symlink_to(relative_link)
        result = subprocess.run(
            [str(chained_link), "--dump-contracts"], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines()[:2] == ["server:--dump-contracts", expected_root]

        # The unlinked bundle copy still works: the loop must not need a link.
        result = subprocess.run(
            [str(shim), "--dump-contracts"], capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines()[:2] == ["server:--dump-contracts", expected_root]
    print("  macOS CLI shim symlink: ok")


def test_macos_bundle_smoke_probes_the_symlinked_shim():
    """The bundle smoke test must exercise the installed CLI path too."""
    smoke = (ROOT / "scripts" / "macos_bundle_smoke.py").read_text(encoding="utf-8")
    assert "def check_cli_symlink(" in smoke, "the smoke test must check the symlinked CLI shim"
    assert "symlink_to(" in smoke, "the smoke test must invoke the shim through a symlink"
    assert "check_cli_symlink(bundle)" in smoke, "the smoke test must call the shim check"
    print("  macOS bundle smoke symlink probe: ok")


def test_markdown_locations():
    root_md = {p.name for p in ROOT.glob("*.md")}
    approved_root_md = {"README.md", "AGENTS.md", "CLAUDE.md", "ARCHITECTURE.md"}
    assert root_md.issubset(approved_root_md), f"unexpected root markdown files: {root_md - approved_root_md}"
    assert "RELEASE_NOTES.md" not in root_md, "RELEASE_NOTES.md must live in docs/ not at root"
    assert (ROOT / "docs" / "RELEASE_NOTES.md").is_file(), "missing docs/RELEASE_NOTES.md"
    print("  Markdown locations: ok")


def main():
    print("packaging self-test:")
    test_desktop_entry()
    test_metainfo()
    test_desktop_and_appstream_validate_subprocess()
    test_ci_desktop_appstream_job()
    test_flatpak_validate_subprocess()
    test_ci_flatpak_validate_job()
    test_release_flatpak_workflow()
    test_legal_policy()
    test_flatpak_manifest()
    test_flatpak_icon_is_square()
    test_makefile_install()
    test_shell_launchers_route_headless_flags_past_the_native_host()
    test_openbox_sh_honours_openbox_python()
    test_macos_path_is_prepended_before_anything_resolves_a_tool()
    test_windows_launchers_reject_the_store_python_alias()
    test_staged_install_locale_endpoints()
    test_runtime_manifest()
    test_runtime_import_closure()
    test_sbom_artifact_inventory()
    test_sbom_deterministic_output()
    test_appdir_structure()
    test_version_consistency()
    test_update_verification()
    test_appimage_update_info()
    test_appimage_library_scope()
    test_release_workflow()
    test_windows_launchers()
    test_windows_launcher_positional_binding_contract()
    test_windows_launcher_forwards_flags_and_deeplinks()
    test_windows_installer_contract()
    test_windows_installer_rollback()
    test_macos_installer_verifier_pin()
    test_macos_cli_shim_resolves_through_a_symlink()
    test_macos_bundle_smoke_probes_the_symlinked_shim()
    test_markdown_locations()
    test_sbom_hash_verification()
    test_build_appimage_validation()
    test_macos_sbom_inventories_the_bundled_binaries()
    test_macos_closing_message_does_not_claim_ad_hoc_for_a_developer_id_build()
    print("packaging self-test: ok")


if __name__ == "__main__":
    main()
