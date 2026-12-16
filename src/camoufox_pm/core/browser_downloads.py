"""Save files downloaded inside a launched profile.

Playwright accepts downloads on a persistent context but keeps each one as a
GUID-named artifact in a temporary folder that is deleted when the browser
closes. Without a handler, a user who clicks a download link in a profile never
gets the file. ``DownloadSaver`` copies every completed download into the
operating system's Downloads folder under the name the site suggested.
"""

import asyncio
import os
import re
import sys
from pathlib import Path
from typing import Any

from loguru import logger

MAX_NAME_LENGTH = 200
_MAX_EXTENSION_LENGTH = 20
_MAX_COLLISIONS = 10_000
_FALLBACK_NAME = "download"
_UNSAFE_CHARACTERS = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')
_XDG_DOWNLOAD_LINE = re.compile(r'\s*XDG_DOWNLOAD_DIR\s*=\s*"((?:[^"\\]|\\.)*)"\s*(?:#.*)?')
_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "123456789¹²³"}
)


def _windows_downloads_dir() -> Path | None:
    """Resolve the Downloads known folder, which users can relocate."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    # FOLDERID_Downloads {374DE290-123F-4565-9164-39C4925E467B}
    folder_id = GUID(
        0x374DE290,
        0x123F,
        0x4565,
        (ctypes.c_ubyte * 8)(0x91, 0x64, 0x39, 0xC4, 0x92, 0x5E, 0x46, 0x7B),
    )
    path = ctypes.c_wchar_p()
    dont_verify = 0x4000  # KF_FLAG_DONT_VERIFY, including a folder not yet created
    try:
        result = ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(folder_id), dont_verify, None, ctypes.byref(path)
        )
    except OSError:
        return None
    try:
        if result != 0 or not path.value:
            return None
        return Path(path.value)
    finally:
        ctypes.windll.ole32.CoTaskMemFree(path)


def _linux_downloads_dir(home: Path) -> Path | None:
    override = os.environ.get("XDG_DOWNLOAD_DIR")
    if override:
        try:
            directory = Path(override).expanduser()
        except RuntimeError:
            pass
        else:
            if directory.is_absolute():
                return directory

    config_dir = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not config_dir.is_absolute():
        config_dir = home / ".config"
    try:
        lines = (config_dir / "user-dirs.dirs").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return home / "Downloads"

    for line in lines:
        entry = _XDG_DOWNLOAD_LINE.fullmatch(line)
        if entry is None:
            continue
        raw_path = entry[1]
        # This is a data file. Unescape quoted paths without executing shell code.
        value = re.sub(r'\\(["\\$`])', r"\1", raw_path)
        if raw_path == "$HOME" or raw_path.startswith("$HOME/"):
            value = str(home) + value.removeprefix("$HOME")
        directory = Path(value)
        if directory.is_absolute():
            # XDG points disabled special folders to the user's home directory.
            return None if directory == home else directory
    return home / "Downloads"


def default_downloads_dir() -> Path | None:
    """Resolve the system Downloads folder unless the user has disabled it."""
    if sys.platform == "win32":
        folder = _windows_downloads_dir()
        if folder is not None:
            return folder
    home = Path.home()
    if sys.platform.startswith("linux"):
        return _linux_downloads_dir(home)
    return home / "Downloads"


def safe_download_name(name: str) -> str:
    """Turn a site-suggested file name into a safe name for the Downloads folder.

    Only the final path component survives, so a name such as ``../../x`` or an
    absolute path cannot write outside the folder. Windows device names are
    prefixed so ``CON.txt`` is a file rather than the console.
    """
    base = re.split(r"[\\/]", name)[-1]
    base = _UNSAFE_CHARACTERS.sub("_", base).strip().rstrip(". ")
    if not base:
        return _FALLBACK_NAME
    if base.split(".", 1)[0].rstrip().upper() in _RESERVED_NAMES:
        base = f"_{base}"
    if len(base) > MAX_NAME_LENGTH:
        stem, extension = os.path.splitext(base)
        if len(extension) > _MAX_EXTENSION_LENGTH:
            extension = ""
        base = stem[: MAX_NAME_LENGTH - len(extension)] + extension
    return base


def reserve_download_path(directory: Path, name: str) -> Path:
    """Create an empty file for ``name`` in ``directory`` without overwriting.

    ``report.pdf`` becomes ``report (1).pdf`` when taken. Creating the file
    exclusively claims the name, so simultaneous downloads cannot collide.
    """
    stem, extension = os.path.splitext(name)
    for index in range(_MAX_COLLISIONS):
        candidate = directory / (name if index == 0 else f"{stem} ({index}){extension}")
        try:
            with open(candidate, "xb"):
                return candidate
        except FileExistsError:
            continue
    raise FileExistsError(f"No free file name for {name}")


def _discard(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(f"Could not remove unfinished download {path.name}: {type(exc).__name__}")


class DownloadSaver:
    """Save every download from a browser context into the Downloads folder."""

    def __init__(self, directory: Path | None = None) -> None:
        self._directory = directory
        # The loop keeps only weak references to tasks; hold them until done.
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    def attach(self, context: Any) -> None:
        """Watch the context's current pages and every page it opens later."""
        for page in list(getattr(context, "pages", None) or ()):
            self._watch(page)
        context.on("page", self._watch)

    def _watch(self, page: Any) -> None:
        page.on("download", self._on_download)

    def _on_download(self, download: Any) -> None:
        if self._closed:
            return
        task = asyncio.get_running_loop().create_task(self._save(download))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _save(self, download: Any) -> None:
        name = safe_download_name(str(getattr(download, "suggested_filename", "") or ""))
        target: Path | None = None
        try:
            # Resolve the desktop folder per download so relocation takes effect.
            directory = self._directory or default_downloads_dir()
            if directory is None:
                return
            directory.mkdir(parents=True, exist_ok=True)
            target = reserve_download_path(directory, name)
            await download.save_as(target)
        except asyncio.CancelledError:
            _discard(target)
            raise
        except Exception as exc:  # noqa: BLE001 - one failed download must not end the session
            logger.warning(f"Could not save download {name}: {type(exc).__name__}")
            _discard(target)
            return
        logger.info(f"Saved download {target.name}")

    async def aclose(self) -> None:
        """Stop accepting downloads and discard any that have not finished."""
        self._closed = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
