"""Registers/unregisters DroidMirror's receiver to auto-launch (hidden, no
console window) at Windows login, via a VBScript in the Startup folder.
"""

import sys
import winreg
from pathlib import Path

VBS_NAME = "DroidMirror.vbs"


def _pythonw_path() -> Path:
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    if candidate.exists():
        return candidate
    return exe  # fall back to python.exe if pythonw.exe isn't present


def _startup_folder() -> Path:
    # Query the shell folder rather than assuming %APPDATA%\...\Startup, since
    # it can be redirected.
    key = winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
    )
    with key:
        path, _ = winreg.QueryValueEx(key, "Startup")
    return Path(path)


def _vbs_path() -> Path:
    return _startup_folder() / VBS_NAME


def is_installed() -> bool:
    return _vbs_path().exists()


def _vbs_quote(s: str) -> str:
    # VBScript string literals escape an embedded quote by doubling it, not
    # with a backslash (that produced a literal backslash + unterminated
    # string, which is why the generated script failed to parse).
    return '"' + s.replace('"', '""') + '"'


def install() -> None:
    receiver = Path(__file__).with_name("receiver.py").resolve()
    pyw = _pythonw_path()
    # --background: launch straight into the system tray without showing the
    # control window, since login startup should be unobtrusive.
    command_line = (
        f"{_vbs_quote(str(pyw))} {_vbs_quote(str(receiver))} --background"
    )
    vbs_content = (
        'Set objShell = CreateObject("WScript.Shell")\r\n'
        f'objShell.Run {_vbs_quote(command_line)}, 0, False\r\n'
    )
    # newline="" avoids Python's universal-newline translation doubling the
    # \r in our explicit \r\n line endings (which produced \r\r\n).
    _vbs_path().write_text(vbs_content, encoding="utf-8", newline="")


def refresh_if_installed() -> None:
    """If autostart is enabled but the on-disk VBS predates the current format
    (e.g. missing the --background flag), rewrite it. Lets format changes reach
    users who enabled autostart on an older build without them having to toggle
    it off and on again.
    """
    vbs = _vbs_path()
    if not vbs.exists():
        return
    try:
        current = vbs.read_text(encoding="utf-8")
    except OSError:
        return
    if "--background" not in current:
        install()


def uninstall() -> None:
    try:
        _vbs_path().unlink()
    except FileNotFoundError:
        pass
