"""Static manager UI and authenticated API driving two real, disposable profiles."""

import asyncio
import os
import socket
import sys
from pathlib import Path

import pytest
import uvicorn
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright, expect

from camoufox_pm.api import dependencies
from camoufox_pm.core import action_sync_service, auth
from camoufox_pm.core.scheduler import TaskScheduler
from tests.browser.support import offline_launch
from tests.browser.test_action_capture import (
    ADD_SCROLL_REGION,
    SCROLL_REGION_POSITION,
    SCROLL_REGION_SETTLED,
    hover_scroll_region,
)


@pytest.mark.browser
@pytest.mark.skipif(
    os.environ.get("CPM_LIVE_PANEL_TEST") != "1", reason="Requires static export and Chromium"
)
async def test_live_panel(profile_manager, local_sites, monkeypatch):
    await run_panel(profile_manager, local_sites.first, monkeypatch, public=False)


@pytest.mark.browser
@pytest.mark.skipif(
    os.environ.get("CPM_PUBLIC_ACTION_CHECK") != "1", reason="Explicit network acceptance only"
)
@pytest.mark.parametrize(
    "site",
    [
        "https://docs.python.org/3/library/asyncio-task.html",
        "https://www.rfc-editor.org/rfc/rfc9110.html",
    ],
    ids=["python", "rfc"],
)
async def test_public_document_scroll(profile_manager, site, monkeypatch, request):
    """External smoke test. Never send clicks or text to a public page."""
    if request.config.getoption("--no-network"):
        pytest.skip("External sites require network access")
    await run_panel(profile_manager, site, monkeypatch, public=True)


async def exercise_public_scroll(source, target, panel, report):
    await source.mouse.move(440, 430)
    await asyncio.sleep(0.4)
    for dy in (9, -9, 9):
        before = await source.evaluate("scrollY")
        for _ in range(24):
            await source.mouse.wheel(0, dy)
            await asyncio.sleep(0.055)
        await asyncio.sleep(0.9)
        position = await source.evaluate("scrollY")
        assert (position - before) * dy > 0
        try:
            await target.wait_for_function(
                "goal => Math.abs(scrollY - goal) <= 0.5", arg=position, timeout=8000
            )
        except PlaywrightTimeoutError:
            metrics = "[scrollY, document.scrollingElement.scrollHeight, innerHeight]"
            pytest.fail(
                f"Public scroll mismatch (offset, document height, viewport height): "
                f"leader={await source.evaluate(metrics)} follower={await target.evaluate(metrics)} "
                f"{report()}",
                pytrace=False,
            )
        await expect(panel.get_by_role("status")).to_have_text("Running")
    await expect(panel.get_by_text("Last acknowledged: —")).to_have_count(0)
    await panel.get_by_role("button", name="Stop").click()
    await expect(panel.get_by_role("status")).to_have_text("Stopped", timeout=15000)
    await source.mouse.wheel(0, 90)
    await source.wait_for_function("goal => scrollY > goal", arg=position, timeout=8000)
    await asyncio.sleep(0.5)
    assert await target.evaluate("scrollY") == pytest.approx(position, abs=0.5)


async def run_panel(profile_manager, site, monkeypatch, *, public):
    from camoufox_pm.core.action_capture_channel import CaptureChannel
    from camoufox_pm.main import app

    manager = profile_manager
    admitted = 0
    last_position = None
    contiguous = True
    read_event = CaptureChannel.read_event

    async def trace_event(channel, submit=None):
        nonlocal admitted, last_position, contiguous
        value = await read_event(channel, submit)
        if value["kind"] == "scroll":
            admitted += 1
            if last_position is not None:
                contiguous &= value["scroll_before"] == last_position
            last_position = value["scroll_after"]
        return value

    monkeypatch.setattr(CaptureChannel, "read_event", trace_event)

    def report():
        attempt = manager.action_controller._attempt
        if attempt is None:
            return "no session"
        return (
            f"phase={attempt.phase} reason={attempt.reason} "
            f"admitted={admitted} contiguous={contiguous} last={last_position}"
        )

    monkeypatch.setattr(dependencies, "_profile_manager", manager)
    monkeypatch.setattr(dependencies, "_storage_manager", manager.storage)
    scheduler = TaskScheduler(manager.storage, manager)
    monkeypatch.setattr(dependencies, "_scheduler", scheduler)
    if host := os.environ.get("CPM_CAPTURE_FROZEN_HOST"):
        image = Path(host).resolve(strict=True)
        monkeypatch.setattr(action_sync_service, "_console_host", lambda _root: (image, image))

    launch = manager._launch_browser

    async def offline(*args, overrides=None, **kwargs):
        options = offline_launch({"geoip": True, **(overrides or {})})
        # Configure equal content viewports on the two disposable profiles.
        # Identical outer window settings alone do not guarantee this.
        options["viewport"] = {"width": 900, "height": 700}
        options["humanize"] = False
        return await launch(*args, overrides=options, **kwargs)

    monkeypatch.setattr(manager, "_launch_browser", offline)
    password = "disposable-test-password"
    await manager.storage.create_user(auth.new_user_id(), "admin", auth.hash_password(password))
    # Match the device preset for external pages. Different font metrics
    # can wrap paragraphs differently even with identical window sizes.
    preset = "windows:0" if public else None
    leader = await manager.create_profile(
        "Panel leader", generate_fingerprint=False, fingerprint_preset=preset
    )
    follower = await manager.create_profile(
        "Panel follower", generate_fingerprint=False, fingerprint_preset=preset
    )

    async def open_site(profile_id):
        async with asyncio.timeout(150):
            while profile_id not in manager.browser_sessions.active_sessions:
                await asyncio.sleep(0.1)
        context = manager.browser_sessions.active_sessions[profile_id].context
        page = next(iter(context.pages), None) or await context.new_page()
        # On cold Intel runners the headed browser can still be starting
        # when its first tab appears. Wait for this document before installing
        # the fixture. The review and all input checks keep their own deadlines.
        response = await page.goto(
            site, wait_until="load" if public else "domcontentloaded", timeout=90_000
        )
        assert response is not None and response.ok
        if public:
            assert page.url == site
            await page.evaluate("document.fonts.ready")
            return page
        await page.evaluate("""() => {
            document.body.innerHTML = '<button style="width:100px;height:60px">Click</button>';
            document.body.dataset.clicks = '0';
            document.querySelector('button').onclick = () => document.body.dataset.clicks++;
        }""")
        await page.evaluate(ADD_SCROLL_REGION)
        return page

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            lifespan="off",
            access_log=False,
            log_level="error",
            ws="none",
            timeout_graceful_shutdown=3,
        )
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.05)
            await manager.launch_browser(follower.id)
            target = await open_site(follower.id)
            async with async_playwright() as pw:
                browser = await pw.chromium.launch()
                ui = await browser.new_page(locale="en-US", viewport={"width": 1440, "height": 920})
                login = await ui.request.post(
                    url + "/api/v1/auth/login", data={"username": "admin", "password": password}
                )
                assert login.ok
                await ui.goto(url)

                def button(name):
                    return ui.get_by_role("button", name=name, exact=True)

                await button("Synchronize actions").click(timeout=15000)
                await ui.get_by_label("Leader", exact=True).select_option(leader.id)
                await ui.locator(f'input[value="{follower.id}"]').check()
                async with ui.expect_response(
                    lambda r: r.url.endswith("/action-sync/prepare")
                ) as preparing:
                    await button("Prepare").click()
                response = await preparing.value
                assert response.ok, response.status
                source = await open_site(leader.id)
                for page in (source, target):
                    assert await page.evaluate("[innerWidth, innerHeight]") == [900, 700]
                panel = ui.get_by_role("region", name="Review synchronized actions")
                await expect(panel.get_by_role("status")).to_have_text("Paused", timeout=20000)
                await expect(panel.get_by_role("button", name="Start")).to_be_disabled()
                await source.bring_to_front()
                await source.wait_for_function(
                    "document.visibilityState === 'visible'", timeout=5000
                )
                if not public:
                    await source.locator("button").click()
                await panel.get_by_role("checkbox").check()
                await panel.get_by_role("button", name="Start").click()
                await expect(panel.get_by_role("status")).to_have_text(
                    "Running", timeout=35000 if sys.platform == "darwin" else 15000
                )
                await source.bring_to_front()
                # Match the controller gate. On cold Linux and Mac hosts the extension can
                # acknowledge arming before the browser can deliver input.
                if sys.platform in ("darwin", "linux"):
                    await asyncio.sleep(12)
                if public:
                    await exercise_public_scroll(source, target, panel, report)
                    await browser.close()
                    return
                clicks = target.locator("body")
                await expect(clicks).to_have_attribute("data-clicks", "0")
                await source.locator("button").click()
                await expect(clicks).to_have_attribute("data-clicks", "1", timeout=8000)
                await hover_scroll_region(source)
                for _ in range(24):
                    await source.mouse.wheel(0, 9)
                    await asyncio.sleep(0.06)
                # A queued final tick can start after a quiet compositor frame.
                # Sample the leader only after the input burst has drained.
                await asyncio.sleep(0.9)
                await source.wait_for_function(SCROLL_REGION_SETTLED, timeout=8000)
                position = await source.evaluate(SCROLL_REGION_POSITION)
                assert position > 0
                try:
                    await target.wait_for_function(
                        f"goal => Math.abs({SCROLL_REGION_POSITION} - goal) <= 0.5",
                        arg=position,
                        timeout=8000,
                    )
                except PlaywrightTimeoutError:
                    pytest.fail(
                        f"Scroll mismatch: expected={position} "
                        f"leader={await source.evaluate(SCROLL_REGION_POSITION)} "
                        f"follower={await target.evaluate(SCROLL_REGION_POSITION)} {report()}",
                        pytrace=False,
                    )
                assert await source.evaluate(SCROLL_REGION_POSITION) == pytest.approx(
                    position, abs=0.5
                )
                await expect(panel.get_by_text("Last acknowledged: —")).to_have_count(0)
                await panel.get_by_role("button", name="Stop").click()
                await expect(panel.get_by_role("status")).to_have_text("Stopped", timeout=15000)
                await source.locator("button").click()
                await source.locator("#scroll-region").hover()
                await source.mouse.wheel(0, 100)
                await source.wait_for_function(
                    f"goal => {SCROLL_REGION_POSITION} > goal", arg=position, timeout=8000
                )
                await asyncio.sleep(0.5)
                assert await target.evaluate(SCROLL_REGION_POSITION) == pytest.approx(
                    position, abs=0.5
                )
                await expect(clicks).to_have_attribute("data-clicks", "1")
                await browser.close()
        finally:
            server.should_exit = True
            await task
            await manager.action_controller.shutdown()
            await manager.close_all_browsers()
            await scheduler.stop()
