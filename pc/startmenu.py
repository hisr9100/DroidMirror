"""Keeps a DroidMirror shortcut in the Start menu, so Windows search (Win key,
then type "DroidMirror") finds and launches the receiver.

Only autostart's VBScript in the Startup folder existed before, and Windows
search does not list that as an app.
"""

import os
import subprocess
import sys
import winreg
from pathlib import Path

import autostart

LNK_NAME = "DroidMirror.lnk"
DESCRIPTION = "Android の画面を PC にミラーリング"


def _programs_folder() -> Path:
    # Query the shell folder rather than assuming %APPDATA%\...\Programs,
    # since it can be redirected (same approach as autostart's Startup).
    key = winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
    )
    with key:
        path, _ = winreg.QueryValueEx(key, "Programs")
    return Path(path)


def shortcut_path() -> Path:
    return _programs_folder() / LNK_NAME


def launch_command() -> tuple[str, str, str]:
    """(target, arguments, working dir) that start this copy of the receiver
    with its control window shown."""
    if getattr(sys, "frozen", False):
        # PyInstaller build: the exe itself.
        exe = Path(sys.executable).resolve()
        return str(exe), "", str(exe.parent)
    receiver = Path(__file__).with_name("receiver.py").resolve()
    return str(autostart._pythonw_path()), f'"{receiver}"', str(receiver.parent)


def ensure(icon_image, recorded: str | None) -> str:
    """Create or refresh the shortcut if it is missing or was made for another
    location of the app. recorded is the value this returned last time (kept
    in the settings), so the usual launch skips the PowerShell call. Returns
    the value to record. Raises on failure."""
    target, args, workdir = launch_command()
    signature = f"{target}|{args}"
    lnk = shortcut_path()
    if recorded == signature and lnk.exists():
        return signature
    _create_shortcut(lnk, target, args, workdir, _write_icon(icon_image))
    return signature


def _write_icon(icon_image) -> str | None:
    """Save the tray glyph as an .ico for the shortcut (and search results)."""
    try:
        folder = Path(os.environ["LOCALAPPDATA"]) / "DroidMirror"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "DroidMirror.ico"
        icon_image.save(path, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64)])
        return str(path)
    except (OSError, KeyError, ValueError):
        return None  # fall back to the target's own icon


def _create_shortcut(lnk: Path, target: str, args: str, workdir: str, icon: str | None) -> None:
    # Python has no built-in .lnk writer; WScript.Shell via PowerShell does it
    # without extra dependencies. Values go in through environment variables
    # so paths with spaces or quotes need no escaping.
    script = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:DM_LNK);"
        "$s.TargetPath = $env:DM_TARGET;"
        "$s.Arguments = $env:DM_ARGS;"
        "$s.WorkingDirectory = $env:DM_WORKDIR;"
        "if ($env:DM_ICON) { $s.IconLocation = $env:DM_ICON + ',0' };"
        "$s.Description = $env:DM_DESC;"
        "$s.Save()"
    )
    env = dict(
        os.environ,
        DM_LNK=str(lnk),
        DM_TARGET=target,
        DM_ARGS=args,
        DM_WORKDIR=workdir,
        DM_ICON=icon or "",
        DM_DESC=DESCRIPTION,
    )
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        env=env,
        check=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        # Runs under pythonw / the windowed exe: no console window flash.
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
