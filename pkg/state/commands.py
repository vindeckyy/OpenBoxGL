"""Command validation and execution helpers for OpenBox.

Extracted from webapp_state.py to keep that module a thin re-export shim.
"""

import logging
from collections import deque
from pathlib import Path
import subprocess

from openbox import load_state
from pkg.platform_compat import launch_kwargs, split_command

LOGGER = logging.getLogger("openbox")

# Configured commands are detached and nobody waits on them.  CPython only
# reaps a dropped ``Popen`` when the next one is created, so a server that
# launches commands at startup and then sits idle keeps them as zombies.
# Holding a bounded, already-exited-reaped reference list caps that.
_LAUNCHED = deque(maxlen=32)


def _reap_launched():
    for proc in list(_LAUNCHED):
        try:
            if proc.poll() is not None:
                _LAUNCHED.remove(proc)
        except OSError:  # pragma: no cover - already reaped
            _LAUNCHED.remove(proc)


def clean_commands(commands):
    if not isinstance(commands, list) or len(commands) > 25:
        raise ValueError("Application commands must be a list of at most 25 entries.")
    clean = []
    for command in commands:
        command = str(command).strip()
        if command:
            if not split_command(command):
                raise ValueError("Application command is empty.")
            clean.append(command)
    return clean


def run_configured_commands(key):
    _reap_launched()
    for command in load_state().get("settings", {}).get(key, []):
        try:
            args = split_command(command)
            if not args:
                continue
            args[0] = str(Path(args[0]).expanduser())
            _LAUNCHED.append(subprocess.Popen(args, **launch_kwargs()))
        except (OSError, subprocess.SubprocessError, ValueError, IndexError) as e:
            LOGGER.warning("run_configured_commands: %s", e)
