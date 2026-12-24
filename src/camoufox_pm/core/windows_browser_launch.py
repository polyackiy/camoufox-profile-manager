"""Correlate a failed Playwright browser launch with Windows Code Integrity."""

import asyncio
import ntpath
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Literal

WindowsLaunchBlock = Literal["policy", "smart_app_control"]

_PROVIDER = "Microsoft-Windows-CodeIntegrity"
_CHANNEL = f"{_PROVIDER}/Operational"
_NS = {"e": "http://schemas.microsoft.com/win/2004/08/events/event"}
# Microsoft's inbox VerifiedAndReputableDesktop enforcement policy.
_SAC_POLICY_GUID = "{0283ac0f-fff1-49ae-ada1-8a933130cad6}"


def _launch_executable(error: Exception) -> str | None:
    """Read just the executable argument from the real Playwright launch frame.

    This is the resolved SDK choice, including overrides and from_options.
    If Playwright changes its frames or arguments, the diagnosis stays unknown.
    """
    try:
        from playwright.async_api import BrowserType

        launch_methods = (
            BrowserType.launch.__code__,
            BrowserType.launch_persistent_context.__code__,
        )
    except (ImportError, AttributeError):
        return None
    frame = error.__traceback__
    while frame is not None:
        if frame.tb_frame.f_code in launch_methods:
            path = frame.tb_frame.f_locals.get("executable_path")
            if isinstance(path, (str, Path)):
                return str(path)
            return None
        frame = frame.tb_next
    return None


def _nt_image_path(executable: str) -> str | None:
    """Resolve the same NT volume path that the Code Integrity provider logs."""
    if sys.platform != "win32":
        return None

    import ctypes
    import msvcrt
    from ctypes import wintypes

    get_path = ctypes.WinDLL("kernel32").GetFinalPathNameByHandleW
    get_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    get_path.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    volume_name_nt = 2
    with open(executable, "rb") as image:
        length = get_path(msvcrt.get_osfhandle(image.fileno()), buffer, len(buffer), volume_name_nt)
    return buffer.value if 0 < length < len(buffer) else None


def _read_events(driver_pid: int) -> bytes:
    query = f"*[System[EventID=3077 and Execution[@ProcessID={driver_pid}]]]"
    result = subprocess.run(
        [
            str(Path(os.environ["SystemRoot"]) / "System32" / "wevtutil.exe"),
            "qe",
            _CHANNEL,
            f"/q:{query}",
            "/rd:true",
            "/c:16",
            "/f:xml",
            "/e:Events",
            "/uni:true",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=True,
        timeout=2,
    )
    return result.stdout


def _matching_block(
    xml: bytes, image_path: str, driver_pid: int, started: datetime, failed: datetime
) -> WindowsLaunchBlock | None:
    reason: WindowsLaunchBlock | None = None
    for event in ET.fromstring(xml).findall("e:Event", _NS):
        if (
            event.findtext("e:System/e:EventID", namespaces=_NS) != "3077"
            or event.findtext("e:System/e:Channel", namespaces=_NS) != _CHANNEL
            or event.find(f"e:System/e:Provider[@Name='{_PROVIDER}']", _NS) is None
            or event.find(f"e:System/e:Execution[@ProcessID='{driver_pid}']", _NS) is None
        ):
            continue
        time_created = event.find("e:System/e:TimeCreated", _NS)
        if time_created is None:
            continue
        try:
            event_time = datetime.fromisoformat(time_created.get("SystemTime", ""))
        except ValueError:
            continue
        if event_time.tzinfo is None or not started <= event_time <= failed:
            continue
        blocked_path = event.findtext("e:EventData/e:Data[@Name='File Name']", "", _NS)
        if ntpath.normcase(blocked_path) != ntpath.normcase(image_path):
            continue
        policy_guid = event.findtext("e:EventData/e:Data[@Name='PolicyGUID']", "", _NS)
        if policy_guid.lower() == _SAC_POLICY_GUID:
            return "smart_app_control"
        reason = "policy"
    return reason


def _read_block(
    executable: str, driver_pid: int, started: datetime, failed: datetime
) -> WindowsLaunchBlock | None:
    try:
        # Windows writes denied executable paths as NT device paths. Never
        # attribute a block by basename, even if it is named camoufox.exe.
        image_path = _nt_image_path(executable)
        if image_path:
            return _matching_block(
                _read_events(driver_pid), image_path, driver_pid, started, failed
            )
    except (OSError, KeyError, ValueError, subprocess.SubprocessError, ET.ParseError):
        pass
    return None


async def windows_launch_block(
    error: Exception, driver_pid: int | None, started: datetime
) -> WindowsLaunchBlock | None:
    if sys.platform != "win32" or not driver_pid:
        return None
    failed = datetime.now(UTC)
    executable = _launch_executable(error)
    if executable is None or not PureWindowsPath(executable).is_absolute():
        return None
    return await asyncio.to_thread(_read_block, executable, driver_pid, started, failed)
