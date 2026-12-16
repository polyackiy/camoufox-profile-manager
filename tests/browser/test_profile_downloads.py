"""Exercise file persistence with the paired Camoufox browser."""

import asyncio
import os
import sys
from pathlib import Path
from uuid import UUID

import pytest
from camoufox.fingerprints import Screen

from camoufox_pm.core.browser_downloads import default_downloads_dir
from camoufox_pm.core.browser_session import BrowserSessionManager
from camoufox_pm.core.models import Profile

pytestmark = pytest.mark.browser


@pytest.fixture
def relocated_windows_downloads(tmp_path):
    import ctypes

    original = default_downloads_dir()
    assert original is not None
    original.mkdir(parents=True, exist_ok=True)
    redirected = tmp_path / "Перенесённые загрузки"
    redirected.mkdir()
    folder_id = (ctypes.c_ubyte * 16).from_buffer_copy(
        UUID("374de290-123f-4565-9164-39c4925e467b").bytes_le
    )
    set_path = ctypes.windll.shell32.SHSetKnownFolderPath
    set_path.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_wchar_p]
    set_path.restype = ctypes.c_long
    assert set_path(ctypes.byref(folder_id), 0, None, str(redirected)) == 0
    try:
        yield redirected
    finally:
        assert set_path(ctypes.byref(folder_id), 0, None, str(original)) == 0


async def check_downloads(manager, directory: Path, profile_path: Path, origin: str, *, headless):
    options = Profile(name="Downloads").to_camoufox_launch_options()
    options.update(geoip=False, humanize=False, headless=headless, user_data_dir=str(profile_path))
    if not headless:
        # Small runner displays can rule out every Firefox identity in fpgen.
        options["screen"] = Screen()
    session = await manager.launch("downloads", options)
    try:
        page = await session.context.new_page()
        await page.goto(origin)

        async def attachment(route):
            await route.fulfill(
                body=b"downloaded file\n",
                content_type="application/octet-stream",
                headers={"Content-Disposition": 'attachment; filename="report.txt"'},
            )

        await page.route("**/attachment", attachment)
        await page.set_content('<a href="/attachment">Download report</a>')
        for name in ("report.txt", "report (1).txt"):
            async with page.expect_download() as event:
                await page.get_by_role("link", name="Download report").click()
            await (await event.value).path()
            saved = directory / name
            async with asyncio.timeout(5):
                while not saved.exists() or saved.read_bytes() != b"downloaded file\n":
                    await asyncio.sleep(0.05)
    finally:
        await manager.close("downloads")

    assert (directory / "report.txt").read_bytes() == b"downloaded file\n"
    assert (directory / "report (1).txt").read_bytes() == b"downloaded file\n"


async def test_opted_in_server_downloads_survive_profile_close(tmp_path, local_sites):
    directory = tmp_path / "server downloads"
    manager = BrowserSessionManager(downloads_dir=directory)
    await check_downloads(
        manager, directory, tmp_path / "profile", local_sites.first, headless=True
    )


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted",
    reason="Changes the Windows Downloads known folder on a disposable GitHub-hosted runner",
)
async def test_windows_desktop_saves_to_relocated_downloads(
    tmp_path, local_sites, relocated_windows_downloads
):
    assert default_downloads_dir() == relocated_windows_downloads
    manager = BrowserSessionManager(desktop_downloads=True)
    await check_downloads(
        manager,
        relocated_windows_downloads,
        tmp_path / "profile",
        local_sites.first,
        headless=False,
    )
