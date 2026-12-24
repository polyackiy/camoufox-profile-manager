"""A Windows policy is named only from a block tied to the failed launch."""

import asyncio
import sys
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from camoufox.async_api import AsyncCamoufox
from playwright.async_api import BrowserType, Error

from camoufox_pm.core import browser_session as bs
from camoufox_pm.core import windows_browser_launch as windows

EXE = r"C:\Users\测试\Camoufox\camoufox.exe"
IMAGE = r"\Device\HarddiskVolume3\Users\测试\Camoufox\camoufox.exe"
PID = 1234
SAC_GUID = "{0283AC0F-FFF1-49AE-ADA1-8A933130CAD6}"


def event_xml(timestamp, image=IMAGE, pid=PID, event_id=3077, policy_guid=SAC_GUID):
    return f"""<Events>
      <Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event">
        <System>
          <Provider Name="Microsoft-Windows-CodeIntegrity"/>
          <EventID>{event_id}</EventID>
          <TimeCreated SystemTime="{timestamp.isoformat()}"/>
          <Execution ProcessID="{pid}"/>
          <Channel>Microsoft-Windows-CodeIntegrity/Operational</Channel>
        </System>
        <EventData>
          <Data Name="File Name">{image}</Data>
          <Data Name="PolicyGUID">{policy_guid}</Data>
        </EventData>
      </Event>
    </Events>""".encode("utf-16-le")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "event", "reason"),
    [
        ("win32", "sac", "smart_app_control"),
        ("win32", "other_policy", "policy"),
        ("win32", "other_process", None),
        ("win32", "other_browser", None),
        ("win32", "stale", None),
        ("win32", "audit", None),
        ("win32", "missing", None),
        ("win32", "unreadable", None),
        ("linux", "sac", None),
        ("darwin", "sac", None),
    ],
)
async def test_failed_browser_start_uses_only_correlated_enforcement(
    monkeypatch, platform, event, reason
):
    for module in (bs, windows):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform=platform))

    # SAC is enabled in the simulated registry even when the launch fails
    # without enforcement evidence. The classifier must never query its state.
    registry = SimpleNamespace(
        HKEY_LOCAL_MACHINE=object(),
        OpenKey=lambda *_: nullcontext(),
        QueryValueEx=lambda *_: (1, 4),  # VerifiedAndReputablePolicyState, REG_DWORD
    )
    monkeypatch.setitem(sys.modules, "winreg", registry)

    event_time = None
    private_error = Error(f"spawn UNKNOWN, proxy-password, executable={EXE}")

    async def fail_at_browser_type(**_options):
        nonlocal event_time
        event_time = datetime.now(UTC)
        raise private_error

    browser_type = BrowserType(
        SimpleNamespace(_loop=asyncio.get_running_loop(), launch=fail_at_browser_type)
    )
    camoufox = SimpleNamespace(
        start=lambda: browser_type.launch(executable_path=EXE), __aexit__=AsyncMock()
    )
    monkeypatch.setattr(bs, "AsyncCamoufox", lambda **_: camoufox)
    monkeypatch.setattr(bs, "_resolve_process_id", lambda _: PID)

    def nt_image_path(path):
        assert path == EXE
        return IMAGE

    def read_events(pid):
        assert platform == "win32" and pid == PID
        assert event_time is not None
        if event == "missing":
            return b"<Events/>"
        if event == "unreadable":
            raise PermissionError("private event log path")
        return event_xml(
            event_time - timedelta(minutes=1) if event == "stale" else event_time,
            image=IMAGE.replace("Camoufox", "Other") if event == "other_browser" else IMAGE,
            pid=PID + 1 if event == "other_process" else PID,
            event_id=3076 if event == "audit" else 3077,
            policy_guid="" if event == "other_policy" else SAC_GUID,
        )

    monkeypatch.setattr(windows, "_nt_image_path", nt_image_path)
    monkeypatch.setattr(windows, "_read_events", read_events)
    # The test PID stands for a transport identity only. Do not inspect or
    # terminate a real process during teardown.
    create_process_tree = bs._OwnedProcessTree
    monkeypatch.setattr(bs, "_OwnedProcessTree", lambda _pid: create_process_tree(None))

    manager = bs.BrowserSessionManager()
    with pytest.raises(bs.BrowserLaunchError) as caught:
        await manager.launch("profile", {})
    if reason:
        assert isinstance(caught.value, bs.BrowserLaunchBlocked)
        assert caught.value.reason == reason
    else:
        assert type(caught.value) is bs.BrowserLaunchError
        assert caught.value.__cause__ is private_error
    assert "proxy-password" not in str(caught.value)
    assert EXE not in str(caught.value)
    assert not manager.is_live("profile")
    camoufox.__aexit__.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True])
async def test_sdk_failure_retains_the_browser_argument_and_driver_pid(tmp_path, persistent):
    """Use the installed SDK and driver without a browser or Windows policy changes."""
    executable = tmp_path / "nonexistent-browser.exe"
    options = {"executable_path": executable}
    if persistent:
        options["user_data_dir"] = tmp_path / "profile"
    camoufox = AsyncCamoufox(from_options=options, persistent_context=persistent, telemetry=False)

    with pytest.raises(Error) as caught:
        await camoufox.start()

    assert windows._launch_executable(caught.value) == str(executable)
    assert bs._resolve_process_id(camoufox) is not None
    assert getattr(caught.value, "winerror", None) is None
