"""Install and configure supported emulators (native on Windows, Flatpak on Linux)."""

import shlex
import shutil
import subprocess
import threading

from pkg.parity.parity_emulator_defs import EMULATORS, PLATFORM_EMULATORS
from pkg.parity.parity_gamescope import scrubbed_env
from pkg.platform_compat import (
    flatpak_app_installed,
    join_command,
    launch_kwargs,
    resolve_native_executable,
)
from pkg.parity.parity_import import recommend_emulators


def commands_for(app_id, prefix):
    return {
        platform: join_command(prefix + shlex.split(arguments))
        for platform, arguments in EMULATORS[app_id]["profiles"].items()
    }


def emulator_status(run=subprocess.run, which=shutil.which):
    flatpak = which("flatpak")
    result = []
    for app_id, emulator in EMULATORS.items():
        native = resolve_native_executable(emulator["native"], which=which)
        # Native wins the mode below, so the Flatpak probe only runs without one.
        flatpak_installed = bool(flatpak) and not native and flatpak_app_installed(app_id, run=run, flatpak=flatpak)
        mode = "native" if native else "flatpak" if flatpak_installed else ""
        prefix = [native] if native else [flatpak, "run", app_id] if flatpak_installed else []
        result.append({
            "app_id": app_id,
            "name": emulator["name"],
            "platforms": list(emulator["profiles"]),
            "installed": bool(mode),
            "mode": mode,
            "profiles": commands_for(app_id, prefix) if prefix else {},
            "can_install": bool(flatpak),
            "recommendations": PLATFORM_EMULATORS,
        })
    return result


def recommendations_for_platform(platform):
    return recommend_emulators(platform)


def _spawn_reaped(argv, **kwargs):
    """Start the emulator and reap it on a daemon thread.

    Dropping the ``Popen`` handle left a finished emulator as a zombie until some
    later ``Popen`` cleaned it up (RH-133).
    """
    proc = subprocess.Popen(argv, **kwargs)
    threading.Thread(target=proc.wait, name="openbox-reap-emulator", daemon=True).start()
    return proc


def launch_emulator(app_id, which=shutil.which):
    if app_id not in EMULATORS:
        raise ValueError("Unknown emulator.")
    emulator = EMULATORS[app_id]
    native = resolve_native_executable(emulator["native"], which=which)
    flatpak = which("flatpak")
    # RH-07: pass an explicit scrubbed environment so the emulator never inherits
    # OPENBOX_TOKEN or provider credentials from the launcher.
    env = scrubbed_env()
    if native:
        _spawn_reaped([native], env=env, **launch_kwargs())
        return {"mode": "native", "command": native}
    if flatpak and flatpak_app_installed(app_id, flatpak=flatpak):
        _spawn_reaped([flatpak, "run", app_id], env=env, **launch_kwargs())
        return {"mode": "flatpak", "command": f"flatpak run {app_id}"}
    raise FileNotFoundError(f"{emulator['name']} is not installed.")


def install_all_emulators(run=subprocess.run, which=shutil.which):
    installed = []
    errors = []
    # Probe once for the whole batch. `emulator_status()` checks every emulator,
    # so calling it inside the loop ran N probes N times -- a subprocess per
    # emulator per emulator.
    for status in emulator_status(run=run, which=which):
        if status["installed"]:
            continue
        try:
            install_emulator(status["app_id"], run=run, which=which)
            installed.append(status["name"])
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            errors.append(f"{status['name']}: {error}")
    return {"installed": installed, "errors": errors}


def update_emulator(app_id, run=subprocess.run, which=shutil.which):
    if app_id not in EMULATORS:
        raise ValueError("Unknown emulator.")
    flatpak = which("flatpak")
    if not flatpak:
        raise FileNotFoundError("Flatpak is required for emulator updates.")
    run(
        [flatpak, "update", "--user", "--noninteractive", "-y", app_id],
        check=True, capture_output=True, text=True, timeout=1800,
    )
    return {"updated": EMULATORS[app_id]["name"]}


def update_all_emulators(run=subprocess.run, which=shutil.which, skip=()):
    updated, errors = [], []
    skipped = {str(item) for item in skip or []}
    # Probe once for the whole batch; see install_all_emulators().
    for status in emulator_status(run=run, which=which):
        if status["app_id"] in skipped:
            continue
        if not status["installed"] or status["mode"] != "flatpak":
            continue
        try:
            update_emulator(status["app_id"], run=run, which=which)
            updated.append(status["name"])
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            errors.append(f"{status['name']}: {error}")
    return {"updated": updated, "errors": errors}


def install_emulator(app_id, run=subprocess.run, which=shutil.which):
    if app_id not in EMULATORS:
        raise ValueError("Unknown emulator.")
    flatpak = which("flatpak")
    if not flatpak:
        raise FileNotFoundError("Flatpak is required for automatic emulator installation.")
    remotes = run(
        [flatpak, "remotes", "--user"],
        capture_output=True, text=True, timeout=120,
    )
    if "flathub" not in (remotes.stdout + remotes.stderr).lower():
        remote_result = run(
            [flatpak, "remote-add", "--user", "--if-not-exists", "flathub", "https://flathub.org/repo/flathub.flatpakrepo"],
            capture_output=True, text=True, timeout=120,
        )
        if remote_result.returncode != 0:
            detail = (remote_result.stderr or remote_result.stdout or "").strip()
            raise RuntimeError(
                "Could not add the Flathub remote. "
                + (f"flatpak says: {detail}" if detail else "Check network access to flathub.org.")
            )
    install_result = run(
        [flatpak, "install", "--user", "--noninteractive", "-y", "flathub", app_id],
        capture_output=True, text=True, timeout=1800,
    )
    if install_result.returncode != 0:
        detail = (install_result.stderr or install_result.stdout or "").strip()
        raise RuntimeError(
            f"Flatpak could not install {EMULATORS[app_id]['name']}. "
            + (f"flatpak says: {detail}" if detail else "Check network access to flathub.org.")
        )
    return commands_for(app_id, [flatpak, "run", app_id])
