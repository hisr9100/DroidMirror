"""Start a fresh copy of the receiver, for the tray menu 再起動 and for
switching over to a just-installed update.

The caller passes --wait-for-pid <its pid> and quits right after: the new
process waits for it to exit before it claims the single-instance lock,
otherwise it would find the old one still running and just exit.
"""

import logging
import os
import subprocess
import sys
from pathlib import Path

import autostart

log = logging.getLogger(__name__)


def argv() -> list[str]:
    """Command that starts this copy of the receiver again."""
    if getattr(sys, "frozen", False):
        # PyInstaller build: the exe itself. After an update this path names
        # the new exe, which took the old one's place.
        return [sys.executable]
    return [str(autostart._pythonw_path()), str(Path(__file__).resolve().parent / "receiver.py")]


def spawn(flags: list[str]) -> bool:
    """Launch the receiver with these extra arguments. False if it could not
    be started (the caller should then keep running)."""
    command = argv() + flags
    frozen = getattr(sys, "frozen", False)
    cwd = Path(sys.executable).parent if frozen else Path(__file__).resolve().parent
    env = os.environ.copy()
    if frozen:
        # A onefile exe started from inside itself would otherwise reuse this
        # process's unpacked files, which are deleted as soon as this one
        # exits. Make it unpack its own (PyInstaller >= 6.9).
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    log.info("launching: %s", command)
    try:
        subprocess.Popen(
            command,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError:
        log.exception("could not launch a new receiver")
        return False
    return True
