"""App version, shared with the phone app through the repository's VERSION file.

The PC receiver and the phone app only work together when their MAJOR.MINOR
match; PATCH may differ. Each side tells the other its version (the phone in
its discovery broadcast, the PC in the first line it sends after connecting)
and refuses the session on a mismatch.
"""

import sys
from pathlib import Path

UNKNOWN = "不明"


def _read_version() -> str:
    candidates = []
    if getattr(sys, "frozen", False):
        # PyInstaller build: bundled next to the code (--add-data VERSION).
        candidates.append(Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "VERSION")
    candidates.append(Path(__file__).resolve().parent.parent / "VERSION")
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text
    return UNKNOWN


__version__ = _read_version()


def major_minor(version: str | None) -> tuple[int, int] | None:
    """(major, minor) of 'MAJOR.MINOR[.PATCH]', or None if it is not one."""
    if not version:
        return None
    parts = version.strip().split(".")
    if len(parts) < 2:
        return None
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return None


def label(version: str | None) -> str:
    """For display: 'v1.4.0', or 不明 when unknown."""
    if not version or version == UNKNOWN:
        return UNKNOWN
    return f"v{version}" if version[0].isdigit() else version


def compatible(a: str | None, b: str | None) -> bool:
    """True when both versions are known and share MAJOR.MINOR."""
    mm_a, mm_b = major_minor(a), major_minor(b)
    return mm_a is not None and mm_a == mm_b
