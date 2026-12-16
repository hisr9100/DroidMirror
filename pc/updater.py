"""Self-update for the packaged receiver (DroidMirror.exe) from GitHub Releases.

Only the PyInstaller build updates itself; running from source, use git.

1. check_for_update() asks the GitHub API for the latest release and returns
   it when its version is newer than ours.
2. download() fetches its DroidMirror.exe next to the running exe (same
   folder, so the swap below is a plain rename) and checks size and SHA-256.
3. install() swaps it in. Windows will not overwrite a running exe but does
   let it be renamed: the running one moves aside to <name>.old.exe and the
   new one takes its name. Start menu shortcut and login autostart point at
   that name, so they keep working without changes.
4. The caller then starts the new exe (relaunch.spawn) and quits; the new
   process deletes the old exe once this one has exited (cleanup_leftovers).
"""

import hashlib
import json
import logging
import os
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from version import __version__

log = logging.getLogger(__name__)

REPO = "hisr9100/DroidMirror"
LATEST_RELEASE_API = f"https://api.github.com/repos/{REPO}/releases/latest"
ASSET_NAME = "DroidMirror.exe"  # what the release workflow uploads

CHECK_TIMEOUT_S = 15
DOWNLOAD_TIMEOUT_S = 30  # per network read, not for the whole file
_USER_AGENT = f"DroidMirror/{__version__}"


class UpdateError(Exception):
    """An update step failed; str() is a message for the user."""


@dataclass(frozen=True)
class Release:
    version: str        # "1.5.0"
    url: str            # download URL of DroidMirror.exe
    size: int           # bytes, 0 if unknown
    sha256: str | None  # hex digest, if GitHub reported one


def supported() -> bool:
    """True for the packaged exe on Windows, the only build that updates itself."""
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def current_exe() -> Path:
    return Path(sys.executable).resolve()


def parse_version(text: str | None) -> tuple[int, int, int] | None:
    """'v1.4.0' / '1.4.0' / '1.4' -> (1, 4, 0); None for anything else
    (including pre-release tags such as 1.5.0-beta)."""
    if not text:
        return None
    text = text.strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    parts = text.split(".")
    if not 1 <= len(parts) <= 3:
        return None
    try:
        numbers = [int(p) for p in parts]
    except ValueError:
        return None
    return tuple(numbers + [0] * (3 - len(numbers)))


def is_newer(candidate: str | None, current: str | None) -> bool:
    new, cur = parse_version(candidate), parse_version(current)
    return new is not None and cur is not None and new > cur


def fetch_latest(api_url: str = LATEST_RELEASE_API) -> Release | None:
    """The latest published release, or None if it has no usable exe.
    Raises OSError / ValueError when GitHub cannot be reached or answers
    with something unexpected."""
    request = urllib.request.Request(
        api_url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": _USER_AGENT},
    )
    with urllib.request.urlopen(request, timeout=CHECK_TIMEOUT_S) as response:
        data = json.load(response)
    tag = data.get("tag_name") or ""
    found = parse_version(tag)
    if found is None:
        log.info("latest release tag %r is not a version", tag)
        return None
    for asset in data.get("assets") or []:
        if asset.get("name") != ASSET_NAME or not asset.get("browser_download_url"):
            continue
        digest = asset.get("digest") or ""
        sha256 = digest.split(":", 1)[1].lower() if digest.startswith("sha256:") else None
        return Release(
            version=".".join(str(n) for n in found),
            url=asset["browser_download_url"],
            size=int(asset.get("size") or 0),
            sha256=sha256,
        )
    log.info("latest release %s has no %s", tag, ASSET_NAME)
    return None


def check_for_update(api_url: str = LATEST_RELEASE_API) -> Release | None:
    """The latest release if it is newer than this app, else None."""
    release = fetch_latest(api_url)
    if release is not None and is_newer(release.version, __version__):
        return release
    return None


def download_path(exe: Path | None = None) -> Path:
    exe = exe or current_exe()
    return exe.with_name(f"{exe.stem}.update.part")


def download(release: Release, dest: Path, progress=None) -> None:
    """Fetch the release's exe into dest and verify it. progress(done, total)
    is called from this thread as bytes arrive (total 0 if unknown). Raises
    UpdateError; dest is removed on failure."""
    request = urllib.request.Request(
        release.url, headers={"User-Agent": _USER_AGENT, "Accept": "application/octet-stream"}
    )
    digest = hashlib.sha256()
    done = 0
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_S) as response, \
                open(dest, "wb") as out:
            total = release.size or int(response.headers.get("Content-Length") or 0)
            while True:
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if progress is not None:
                    progress(done, total)
        if release.size and done != release.size:
            raise UpdateError(f"ダウンロードが途中で切れました（{done} / {release.size} バイト）")
        if release.sha256 and digest.hexdigest() != release.sha256:
            raise UpdateError("ダウンロードしたファイルが壊れています（ハッシュ不一致）")
        with open(dest, "rb") as f:
            if f.read(2) != b"MZ":
                raise UpdateError("ダウンロードしたファイルが実行ファイルではありません")
    except UpdateError:
        _remove_quietly(dest)
        raise
    except PermissionError as e:
        _remove_quietly(dest)
        raise UpdateError(f"exe のあるフォルダに書き込めません（{dest.parent}）") from e
    except OSError as e:
        _remove_quietly(dest)
        raise UpdateError(f"ダウンロードに失敗しました: {e}") from e


def install(new_file: Path, exe: Path | None = None) -> Path:
    """Put new_file in exe's place (exe may be running). Returns where the
    old exe went; pass it to rollback() if starting the new one fails."""
    exe = exe or current_exe()
    old = _free_old_name(exe)
    try:
        os.replace(exe, old)
    except OSError as e:
        raise UpdateError(f"今の exe を退避できませんでした: {e}") from e
    try:
        os.replace(new_file, exe)
    except OSError as e:
        try:
            os.replace(old, exe)
        except OSError:
            log.exception("could not put the previous exe back")
            raise UpdateError(
                f"新しい exe を置けませんでした。{old.name} を {exe.name} に名前を戻してください: {e}"
            ) from e
        raise UpdateError(f"新しい exe を置けませんでした: {e}") from e
    log.info("installed update: %s (previous moved to %s)", exe, old.name)
    return old


def rollback(old: Path, exe: Path | None = None) -> None:
    """Undo install(): put the previous exe back."""
    exe = exe or current_exe()
    try:
        os.replace(exe, download_path(exe))
        os.replace(old, exe)
        log.info("rolled the update back")
    except OSError:
        log.exception("could not roll the update back")


def cleanup_leftovers(exe: Path | None = None, wait_s: float = 20.0) -> None:
    """Delete what an update left next to the exe: the previous exe and any
    unfinished download. The previous process may still be exiting (or a
    virus scanner may hold the file), so retry for a while. Blocking."""
    exe = exe or current_exe()
    targets = list(exe.parent.glob(f"{exe.stem}.old*{exe.suffix}"))
    part = download_path(exe)
    if part.exists():
        targets.append(part)
    deadline = time.monotonic() + wait_s
    while targets:
        targets = [t for t in targets if not _remove_quietly(t)]
        if not targets or time.monotonic() > deadline:
            break
        time.sleep(0.5)
    for t in targets:
        log.warning("could not delete %s", t)


def _free_old_name(exe: Path) -> Path:
    old = exe.with_name(f"{exe.stem}.old{exe.suffix}")
    if not old.exists() or _remove_quietly(old):
        return old
    # A previous one is still locked: use a fresh name, cleaned up later.
    return exe.with_name(f"{exe.stem}.old-{os.getpid()}{exe.suffix}")


def _remove_quietly(path: Path) -> bool:
    """Delete path; True if it is gone."""
    try:
        path.unlink()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True
