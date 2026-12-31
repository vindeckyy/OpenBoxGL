"""External integrations: RA injection, bezels, EmuMovies, screenshots, OBS, high scores."""

from __future__ import annotations

import configparser
import glob
import json
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from urllib.request import urlopen

from archives import safe_zip_extract
from backend_io import atomic_copy_stream, atomic_write_text, download_file
from pkg.platform_compat import (
    contained_path,
    macos_screenshot_command,
    safe_filename_component,
    user_symlink_component,
)
from state_store import secure_text_write


PLATFORM_BEZEL_REPO = {
    "NES": "thebezelproject/bezelproject-NintendoEntertainmentSystem",
    "SNES": "thebezelproject/bezelproject-SuperNintendoEntertainmentSystem",
    "Nintendo 64": "thebezelproject/bezelproject-Nintendo64",
    "Game Boy Advance": "thebezelproject/bezelproject-GameBoyAdvance",
    "Sega Genesis": "thebezelproject/bezelproject-SegaMegadrive",
    "PlayStation": "thebezelproject/bezelproject-SonyPlayStation",
    "Arcade": "thebezelproject/bezelproject-MAME",
}


CONFIG_INJECTION_CHARS = ("\r", "\n", '"')


def _reject_config_injection(label, value):
    if any(char in value for char in CONFIG_INJECTION_CHARS):
        raise ValueError(f"{label} may not contain line breaks or double quotes.")


def _config_target_present(path: Path):
    """True when the emulator's config file or its config directory exists.

    Injection must not create a config tree for an emulator the user does not
    have: the stub files it leaves behind are what corrupt emulator settings.
    """
    return path.is_file() or path.parent.is_dir()


def _flat_kv_text(existing, mapping, separator=" = "):
    """Rewrite flat `key = value` configs (retroarch.cfg) in place."""
    out, seen = [], set()
    for line in existing.splitlines():
        for key in mapping:
            if re.match(rf"^\s*{re.escape(key)}\s*=", line):
                out.append(f"{key}{separator}{mapping[key]}")
                seen.add(key)
                break
        else:
            out.append(line)
    for key, value in mapping.items():
        if key not in seen:
            out.append(f"{key}{separator}{value}")
    return "\n".join(out) + ("\n" if out else "")


def _ini_section_text(existing, section, mapping, separator=" = "):
    """Rewrite keys inside one INI section and leave every other section alone.

    Dolphin.ini and PCSX2.ini repeat keys such as `Enabled` in dozens of
    unrelated sections, so matching keys file-wide flips features the user never
    asked to change. Keys are updated in place, missing keys are added at the end
    of the section, and a missing section is appended to the file.
    """
    target = section.strip().lower()
    out, seen, insert_at, current = [], set(), None, None
    for line in existing.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current = stripped[1:-1].strip().lower()
            out.append(line)
            if current == target:
                insert_at = len(out)
            continue
        if current != target:
            out.append(line)
            continue
        for key, value in mapping.items():
            if re.match(rf"^\s*{re.escape(key)}\s*=", line, re.IGNORECASE):
                out.append(f"{key}{separator}{value}")
                seen.add(key)
                insert_at = len(out)
                break
        else:
            out.append(line)
            if stripped:
                insert_at = len(out)
    missing = [f"{key}{separator}{value}" for key, value in mapping.items() if key not in seen]
    if missing:
        if insert_at is None:
            while out and not out[-1].strip():
                out.pop()
            if out:
                out.append("")
            out.append(f"[{section}]")
            out.extend(missing)
        else:
            out[insert_at:insert_at] = missing
    return "\n".join(out) + ("\n" if out else "")


def inject_retroachievements(credentials, home=None, *, hardcore=False):
    home = Path(home or Path.home())
    username = str(credentials.get("username") or "").strip()
    api_key = str(credentials.get("api_key") or "").strip()
    if not username or not api_key:
        raise ValueError("RetroAchievements credentials are required.")
    _reject_config_injection("The RetroAchievements username", username)
    _reject_config_injection("The RetroAchievements API key", api_key)
    updated, skipped = [], []

    def write_kv(path: Path, mapping: dict, *, section=None):
        if not _config_target_present(path):
            skipped.append(f"{path}: emulator config not found")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = path.read_text(encoding="utf-8") if path.is_file() else ""
        if section is None:
            text = _flat_kv_text(existing, mapping)
        else:
            text = _ini_section_text(existing, section, mapping)
        atomic_write_text(path, text, mode=0o600)
        updated.append(str(path))

    retro_cfgs = [
        home / ".config/retroarch/retroarch.cfg",
        home / ".var/app/org.libretro.RetroArch/config/retroarch/retroarch.cfg",
    ]
    for cfg in retro_cfgs:
        try:
            write_kv(cfg, {
                "cheevos_enable": "true",
                "cheevos_username": f'"{username}"',
                "cheevos_password": f'"{api_key}"',
                "cheevos_token": f'"{api_key}"',
                "cheevos_hardcore_enabled": "true" if hardcore else "false",
            })
        except OSError as error:
            skipped.append(f"{cfg}: {error}")

    # Dolphin reads RetroAchievements settings from its own RetroAchievements.ini
    # (`ApiToken`), not from Dolphin.ini, whose `Enabled` keys belong to unrelated
    # sections such as [Analytics] and [BluetoothPassthrough].
    dolphin_inis = [
        home / ".config/dolphin-emu/RetroAchievements.ini",
        home / ".var/app/org.DolphinEmu.dolphin-emu/config/dolphin-emu/RetroAchievements.ini",
    ]
    for ini in dolphin_inis:
        try:
            write_kv(ini, {
                "Enabled": "True",
                "Username": username,
                "ApiToken": api_key,
            }, section="Achievements")
        except OSError as error:
            skipped.append(f"{ini}: {error}")

    pcsx2_inis = [
        home / ".config/PCSX2/inis/PCSX2.ini",
        home / ".var/app/net.pcsx2.PCSX2/config/PCSX2/inis/PCSX2.ini",
    ]
    for ini in pcsx2_inis:
        try:
            write_kv(ini, {
                "Enabled": "true",
                "Username": username,
                "Token": api_key,
            }, section="Achievements")
        except OSError as error:
            skipped.append(f"{ini}: {error}")

    return {"updated": updated, "skipped": skipped}


def bezel_project_urls():
    return {
        platform: f"https://codeload.github.com/{repo}/zip/refs/heads/master"
        for platform, repo in PLATFORM_BEZEL_REPO.items()
    }


def download_bezel(platform, dest_dir, opener=urlopen):
    urls = bezel_project_urls()
    if platform not in urls:
        raise ValueError(f"No Bezel Project mapping for {platform}.")
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    archive = dest / f"{platform.replace(' ', '_')}-bezels.zip"
    download_file(
        urls[platform], archive,
        max_bytes=512 * 1024 * 1024,
        timeout=120,
        opener=opener,
    )
    extract_to = dest / platform.replace(" ", "_")
    if extract_to.is_symlink():
        raise ValueError("Bezel extraction destination may not be a symlink.")
    if extract_to.exists() and not extract_to.is_dir():
        raise ValueError(f"Bezel extraction destination {extract_to} is not a directory.")
    # Stage first: a corrupt or unsafe archive must not destroy the working bezel set.
    # `mkdtemp` rather than a fixed name: two concurrent downloads for the same
    # platform used to share one staging dir, and the loser's cleanup deleted the
    # winner's extraction (or `mkdir` raised on a stale/broken-symlink leftover).
    staging = Path(tempfile.mkdtemp(prefix=f".{extract_to.name}.extracting-", dir=dest))
    try:
        safe_zip_extract(archive, staging)
        # Promote atomically, keeping the working set until the rename lands: the
        # old directory moves aside first and is restored if the rename fails.
        previous = None
        if extract_to.exists():
            previous = Path(tempfile.mkdtemp(prefix=f".{extract_to.name}.previous-", dir=dest))
            previous.rmdir()
            extract_to.replace(previous)
        try:
            staging.replace(extract_to)
        except OSError:
            if previous is not None:
                previous.replace(extract_to)
            raise
        if previous is not None:
            shutil.rmtree(previous, ignore_errors=True)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    return str(extract_to)


def _stored_emumovies_credentials(path: Path):
    """The credentials saved in ``emumovies.json`` as a two-key dict, or ``{}``.

    `UnicodeDecodeError` (invalid UTF-8 bytes) and `json.JSONDecodeError` both
    derive from `ValueError`, and only the latter was caught, so a corrupt file
    crashed `/api/state` through `pkg/state/cache.py`. A file holding a username
    with no password is not a usable pair either: EmuMovies authenticates with
    HTTP Basic and needs both halves.
    """
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "").strip()
    if not username or not password:
        return {}
    return {"username": username, "password": password}


def load_emumovies_credentials(data_dir):
    stored = _stored_emumovies_credentials(Path(data_dir) / "emumovies.json")
    if stored:
        return stored
    from env_config import emumovies_from_env
    return emumovies_from_env()


def save_emumovies_credentials(data_dir, username, password):
    path = Path(data_dir) / "emumovies.json"
    secret = str(password or "").strip()
    if not secret:
        # A blank password means "keep the saved one": Settings only sends the
        # password when the user retypes it, and writing `""` used to silently
        # wipe a working EmuMovies account.
        secret = str(_stored_emumovies_credentials(path).get("password") or "")
    secure_text_write(path, json.dumps({
        "username": str(username or "").strip(),
        "password": secret,
    }, indent=2))
    return {"configured": True}


def download_emumovies_media(game, credentials, media_root, media_type="box", **kwargs):
    """Compatibility entry point for the single EmuMovies provider."""
    from pkg.parity.parity_emumovies import download_emumovies_media as provider

    return provider(game, credentials, media_root, media_type, **kwargs)


def capture_screenshot(dest_path, window_hint=""):
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    # window_hint requests the focused/active window instead of the root
    # screen; each tool gets its own window flag. Unsupported tools fall
    # back to their full-screen mode below.
    window = bool(window_hint)
    commands = []
    if macos := macos_screenshot_command(dest):
        commands.append(macos)
    if shutil.which("gnome-screenshot"):
        commands.append(["gnome-screenshot"] + (["-w", "-f", str(dest)] if window else ["-f", str(dest)]))
    if shutil.which("spectacle"):
        # `-b` (background) is independent of the capture mode: without it
        # Spectacle opens its interactive GUI and blocks until the timeout.
        commands.append(["spectacle", "-b"] + (["-a"] if window else ["-f"]) + ["-n", "-o", str(dest)])
    if shutil.which("scrot"):
        commands.append(["scrot", "-u", str(dest)] if window else ["scrot", str(dest)])
    if shutil.which("import"):
        commands.append(["import", "-window", "root", str(dest)])
    last_error = None
    for command in commands:
        try:
            subprocess.run(command, check=True, capture_output=True, timeout=20)
            if dest.is_file():
                return str(dest)
        except (OSError, subprocess.SubprocessError) as error:
            last_error = error
    raise FileNotFoundError(last_error or "No screenshot tool found (gnome-screenshot, spectacle, scrot, or ImageMagick import).")


def mame_highscore_path(home=None):
    home = Path(home or Path.home())
    candidates = [
        home / ".mame/hi",
        home / ".config/mame/hi",
        home / ".var/app/org.mamedev.MAME/config/mame/hi",
    ]
    for path in candidates:
        if path.exists():
            return path
    return candidates[0]


def _highscore_rom_name(game):
    """The ROM name a game's high-score files are keyed by, or ``""``.

    ``game.get("path", "")`` returns ``None`` for a stored ``"path": null``, and
    ``Path(None)`` raised TypeError. A name carrying a separator, ``..`` or a glob
    metacharacter is not a file stem and must never reach ``glob``: a leading `/`
    made ``root.glob(...)`` raise NotImplementedError ("Non-relative patterns are
    unsupported"), and `..` would look outside the MAME folder.
    """
    rom_name = str(game.get("rom_name") or "").strip()
    if not rom_name:
        rom_name = Path(str(game.get("path") or "")).stem
    rom = rom_name.strip()
    if not rom or rom in {".", ".."} or any(char in rom for char in "*?[]"):
        return ""
    if "/" in rom or "\\" in rom or "\0" in rom:
        return ""
    return rom


def read_local_highscores(game, home=None):
    rom = _highscore_rom_name(game)
    if not rom:
        return []
    root = mame_highscore_path(home)
    scores = []
    root_resolved = root.resolve()
    for path in root.glob(glob.escape(rom) + "*"):
        try:
            if path.is_symlink() or not path.is_file():
                # Only regular files: a subdirectory whose name starts with the
                # ROM name was listed as a score and then copied/read as one.
                continue
            if root_resolved not in path.resolve().parents and path.resolve() != root_resolved:
                continue
            size = path.stat().st_size
            scores.append({"file": path.name, "size": size, "label": path.stem})
        except OSError:
            pass
    return scores


def _obs_recording_sections(parser):
    """``(section, key)`` pairs in the order the profile's Output Mode needs.

    OBS writes the recording path to ``AdvOut/RecFilePath`` in Advanced mode and
    to ``SimpleOutput/FilePath`` otherwise. Reading ``SimpleOutput`` first always
    returned the stale Simple path for an Advanced profile.
    """
    try:
        mode = parser.get("Output", "Mode", fallback="").strip().casefold()
    except configparser.Error:
        mode = ""
    if mode == "advanced":
        return (("AdvOut", "RecFilePath"), ("SimpleOutput", "FilePath"))
    return (("SimpleOutput", "FilePath"), ("AdvOut", "RecFilePath"))


def obs_recording_directory(home=None):
    home = Path(home or Path.home())
    profile_roots = (
        home / ".config/obs-studio/basic/profiles",
        home / ".var/app/com.obsproject.Studio/config/obs-studio/basic/profiles",
    )
    for profiles in profile_roots:
        if not profiles.is_dir():
            continue
        try:
            entries = sorted(profiles.iterdir(), reverse=True)
        except OSError:
            continue
        for profile in entries:
            ini = profile / "basic.ini"
            try:
                if not ini.is_file():
                    continue
                # `interpolation=None`: OBS writes `%` tokens into FilePath
                # (`/tmp/%CCYY-recordings`), and configparser's default
                # interpolation raised InterpolationSyntaxError out of the whole
                # settings read. `utf-8-sig`/`errors="replace"` handle the BOM and
                # stray bytes a Windows profile carries.
                parser = configparser.ConfigParser(interpolation=None, strict=False)
                with ini.open("r", encoding="utf-8-sig", errors="replace") as handle:
                    parser.read_file(handle)
            except (configparser.Error, OSError, UnicodeDecodeError):
                continue
            for section, key in _obs_recording_sections(parser):
                try:
                    if not parser.has_option(section, key):
                        continue
                    path = parser.get(section, key).strip()
                except configparser.Error:
                    continue
                if path:
                    return Path(path).expanduser()
    return home / "Videos"


def find_latest_recording(directory, since=None):
    root = Path(directory).expanduser()
    if not root.is_dir():
        return None
    extensions = {".mp4", ".mkv", ".mov", ".flv", ".webm"}
    candidates = []
    for path in root.rglob("*"):
        # `is_file()` raises PermissionError/OSError for some entries (an
        # unreadable directory, a dangling link chain), so the whole probe used to
        # turn into a 500 instead of "no recording found" (PP-249).
        try:
            if not path.is_file():
                continue
            if path.suffix.casefold() not in extensions:
                continue
            modified = path.stat().st_mtime
        except OSError:
            continue
        if since and modified < since.timestamp() - 1:
            continue
        candidates.append((modified, path))
    if not candidates:
        return None
    return str(max(candidates)[1])


def obs_recording_status(home=None):
    directory = obs_recording_directory(home)
    latest = find_latest_recording(directory)
    # The `obs` executable is not on PATH for a Flatpak install (which
    # `obs_recording_directory` explicitly supports), so gating on it reported
    # `running: false` forever. The process is called `obs` either way.
    running = _pgrep("obs")
    return {
        "running": running,
        "recording": running and bool(find_latest_recording(directory, since=_recording_start_margin())),
        "directory": str(directory),
        "latest_recording": latest,
    }


def _recording_start_margin():
    """A recent recording counts as active; OBS exposes no stdout status flag."""
    return datetime.now().astimezone() - timedelta(seconds=120)


def _pgrep(name):
    try:
        result = subprocess.run(["pgrep", "-x", name], capture_output=True, text=True, timeout=5, check=False)
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


RECORDING_EXTENSIONS = frozenset({".mp4", ".mkv", ".mov", ".flv", ".webm"})


def attach_recording(game, video_path):
    """Attach a recording to *game*.

    ``/api/v2/obs/attach`` is reachable over HTTP, so this is the only gate
    between a caller and ``library.json``: any existing file (``/etc/passwd``,
    an SSH key, a symlink to either) used to be accepted, which also made the
    error message a local file-existence oracle.
    """
    text = str(video_path or "").strip()
    if not text or "\0" in text:
        raise ValueError("Recording path is empty or invalid.")
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise ValueError("Recording path must be absolute.")
    if user_symlink_component(path) is not None:
        raise ValueError("Recording path may not contain a symlink.")
    if path.suffix.casefold() not in RECORDING_EXTENSIONS:
        raise ValueError(
            "Recording must be a video file (.mp4, .mkv, .mov, .flv or .webm)."
        )
    if not path.is_file():
        raise FileNotFoundError("Recording file not found.")
    game["video_recording"] = str(path)
    if not game.get("video"):
        game["video"] = str(path)
    return str(path)


def auto_attach_obs_recording(game, started, settings=None, home=None):
    settings = settings or {}
    if settings.get("obs_auto_attach") is False:
        return None
    directory = settings.get("obs_recording_path") or obs_recording_directory(home)
    recording = find_latest_recording(directory, since=started)
    if recording:
        return attach_recording(game, recording)
    return None


def export_highscores(game, export_dir, home=None):
    root = mame_highscore_path(home)
    export = Path(export_dir)
    export.mkdir(parents=True, exist_ok=True)
    copied = []
    for score in read_local_highscores(game, home):
        source = root / score["file"]
        if not source.is_file():
            continue
        destination = export / score["file"]
        shutil.copy2(source, destination)
        # Record the bundle-relative name: an absolute path in the manifest made the
        # bundle un-restorable as soon as it was moved to another folder or machine.
        copied.append(score["file"])
    manifest = export / "highscores.json"
    atomic_write_text(manifest, json.dumps({
        "format": 1,
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "game": game.get("name"),
        "rom": _highscore_rom_name(game),
        "files": copied,
    }, indent=2) + "\n")
    return {"files": copied, "manifest": str(manifest)}


HISCORE_EXTENSIONS = frozenset({".hi"})


def _inside_bundle(path: Path, root: Path) -> bool:
    """Whether *path* resolves inside *root* (the import bundle)."""
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _hiscore_import_folder(import_dir) -> Path:
    """Validate the import folder, refusing the empty path that meant the CWD.

    ``Path("").expanduser()`` is ``.``, so an omitted ``path`` used to resolve
    to the server's own working directory and copy every regular file it found
    into the MAME high-score folder.
    """
    raw = str(import_dir or "").strip()
    if not raw:
        raise ValueError("An import folder is required.")
    folder = Path(raw).expanduser()
    if not folder.is_absolute():
        raise ValueError("The import folder must be an absolute path.")
    if user_symlink_component(folder) is not None:
        raise ValueError("The import folder may not contain symlinks.")
    if not folder.is_dir():
        raise ValueError("The import folder does not exist.")
    return folder


def import_highscores(game, import_dir, home=None):
    raw_input = str(import_dir or "").strip()
    if not raw_input:
        raise ValueError("An import folder is required.")
    candidate = Path(raw_input).expanduser()
    if not candidate.is_absolute():
        raise ValueError("The import folder must be an absolute path.")
    if user_symlink_component(candidate) is not None:
        raise ValueError("The import folder may not contain symlinks.")
    if candidate.is_file() and candidate.suffix.casefold() in HISCORE_EXTENSIONS:
        folder = candidate.parent
        files = [str(candidate)]
    else:
        folder = _hiscore_import_folder(import_dir)
        manifest = folder / "highscores.json"
        if manifest.is_file():
            try:
                payload = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as error:
                raise ValueError("High score bundle is invalid.") from error
            raw_files = payload.get("files") if isinstance(payload, dict) else None
            files = [f for f in (raw_files if isinstance(raw_files, list) else []) if isinstance(f, str)]
        else:
            # A bundle without a manifest is a folder of `.hi` files, nothing more:
            # globbing every regular file copied unrelated documents into the
            # high-score folder.
            files = [
                str(path)
                for path in folder.glob("*")
                if path.is_file() and path.suffix.casefold() in HISCORE_EXTENSIONS
            ]
    # ``source`` is bounded below by relative_to(folder_resolved), but ``rom``
    # was not bounded at all: it reaches the *destination* filename, so a
    # crafted rom_name of "../../../.config/openbox-game-launcher/x" made this
    # a write primitive at an attacker-chosen path rather than a read. The
    # name comes from library metadata, which a DAT import or a provider can
    # set. Validate *before* creating the target directory, so a refused
    # restore does not touch the filesystem at all.
    raw_rom = str(game.get("rom_name") or "").strip()
    if not raw_rom:
        raw_rom = Path(str(game.get("path") or "")).stem
    rom = safe_filename_component(raw_rom or "game", field="rom_name")
    target = mame_highscore_path(home)
    target.mkdir(parents=True, exist_ok=True)
    restored = []
    folder_resolved = folder.resolve()
    for file_path in files:
        source = Path(file_path)
        if not source.is_absolute():
            source = (folder / source).resolve()
        else:
            source = source.resolve()
        if not _inside_bundle(source, folder_resolved):
            # Manifests written by older builds hold the exporter's absolute path. Fall
            # back to the file name inside the bundle so a moved bundle still imports.
            fallback = (folder / source.name).resolve()
            if not _inside_bundle(fallback, folder_resolved):
                continue
            source = fallback
        if not source.is_file():
            continue
        destination = contained_path(
            target, source.name if rom in source.name else f"{rom}-{source.name}"
        )
        with source.open("rb") as stream:
            atomic_copy_stream(stream, destination, mode=0o600, max_bytes=16 * 1024 * 1024)
        restored.append(str(destination))
    if not restored:
        raise FileNotFoundError("No high score files were found in the import bundle.")
    return restored
