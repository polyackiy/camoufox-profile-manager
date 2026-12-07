"""Developer gate: actual upstream extension/native host, two disposable browsers."""

import asyncio
import os
import queue
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from camoufox import AsyncCamoufox
from scripts.action_sync_probe import capture_probe

from camoufox_pm.core.action_sync import Scroll
from camoufox_pm.core.action_sync_tabs import ReviewedTab
from camoufox_pm.core.models import BrowserSettings, Profile
from tests.browser.support import offline_launch

ADD_SCROLL_REGION = """() => {
    const region = document.createElement('section');
    region.id = 'scroll-region';
    region.style = 'position:fixed;left:380px;top:230px;width:230px;height:130px;' +
      'overflow:auto;scrollbar-width:none';
    region.innerHTML = '<em style="display:block;height:1400px">Ordinary page region</em>';
    region.addEventListener('scroll', () => {region.dataset.movedAt = String(performance.now());});
    document.body.appendChild(region);
}"""
SCROLL_REGION_POSITION = "document.querySelector('#scroll-region').scrollTop"
SCROLL_REGION_SETTLED = """() => {
    const region = document.querySelector('#scroll-region');
    return region.scrollTop > 0 && region.dataset.movedAt !== undefined &&
      performance.now() - Number(region.dataset.movedAt) > 250;
}"""

pytestmark = pytest.mark.skipif(
    os.environ.get("CPM_ACTION_CAPTURE_ACCEPTANCE") != "1",
    reason="Explicit developer capture gate only",
)


@pytest.mark.browser
@pytest.mark.parametrize("humanize, mode", [(False, 0), (True, 1)], ids=["pixels", "lines"])
async def test_native_capture_routes_only_selected_trusted_input(local_sites, humanize, mode):
    origin = local_sites.first.rstrip("/")
    host = os.environ.get("CPM_CAPTURE_FROZEN_HOST")
    with capture_probe(origin, frozen_host=Path(host) if host else None) as (
        root,
        broker,
        prepared,
    ):
        launch_key = broker.key
        options = offline_launch(
            Profile(
                name="Capture proof", browser_settings=BrowserSettings()
            ).to_camoufox_launch_options()
        )
        viewport = {"width": 900, "height": 700}
        options.update(headless=True, viewport=viewport, humanize=humanize)
        # Camoufox 159 dispatches wheel notches in lines for both input engines.
        # Let Gecko expose this trusted event in the units under test.
        options.setdefault("firefox_user_prefs", {})[
            "dom.event.wheel-deltaMode-lines.always-disabled"
        ] = mode == 0
        async with (
            AsyncCamoufox(**{**options, **prepared}) as leader,
            AsyncCamoufox(**{**options, "user_data_dir": str(root / "follower")}) as follower,
        ):
            source = await leader.new_page()
            target = await follower.new_page()
            await source.goto(local_sites.first)
            await target.goto(local_sites.first)
            assert await asyncio.to_thread(broker.armed.wait, 15), broker.phase
            script = """() => {
                document.body.innerHTML='<button id="go" style="width:100px;height:70px">Go</button><input id="password" type="password"><div style="height:5000px"></div>';
                document.body.dataset.clicks='0';
                document.querySelector('#go').onclick=()=>document.body.dataset.clicks=String(Number(document.body.dataset.clicks)+1);
            }"""
            await source.evaluate(script)
            await target.evaluate(script)
            await source.evaluate("""() => {
                const host=document.createElement('div');
                host.id='shadow'; host.style='position:absolute;left:200px;top:100px;width:150px;height:50px';
                const input=document.createElement('input'); input.type='password';
                host.attachShadow({mode:'closed'}).appendChild(input);
                document.body.appendChild(host);
            }""")
            # Hostile page cannot reach extension messaging through ordinary JS.
            await source.add_script_tag(
                content="""(() => {
                window.postMessage({kind:'click',sequence:1,x:10,y:10}, '*');
                document.querySelector('#go').dispatchEvent(new MouseEvent('click',{bubbles:true}));
                document.dispatchEvent(new WheelEvent('wheel',{deltaY:100,bubbles:true}));
            })();"""
            )
            await asyncio.sleep(0.2)
            assert broker.events.empty()
            await source.locator("#password").click()
            await source.locator("#password").fill("not-captured")
            await asyncio.sleep(0.2)
            assert broker.events.empty()
            await source.mouse.click(240, 110)
            await asyncio.sleep(0.2)
            assert broker.events.empty(), "Closed shadow input was captured"
            await source.evaluate("scrollTo(0,0)")
            await source.locator("#go").click()
            try:
                value = await asyncio.to_thread(broker.events.get, True, 10)
            except queue.Empty:
                pytest.fail(
                    "No captured click: "
                    + broker.phase
                    + (" closed" if broker.closed.is_set() else " open")
                )
            assert value["kind"] == "click"
            assert set(value) == {
                "generation",
                "sequence",
                "kind",
                "tab",
                "origin",
                "width",
                "height",
                "x",
                "y",
            }
            # Test-only explicit mapping with the exact same top-level geometry.
            assert await target.evaluate("[innerWidth,innerHeight]") == [
                value["width"],
                value["height"],
            ]
            await target.mouse.click(value["x"], value["y"])
            assert await target.locator("body").get_attribute("data-clicks") == "1"
            await asyncio.sleep(0.2)
            assert broker.events.empty(), "Follower feedback entered the leader stream"
            await source.evaluate(ADD_SCROLL_REGION)
            await target.evaluate(ADD_SCROLL_REGION)
            await source.mouse.move(400, 270)
            await source.mouse.wheel(0, 100)
            await source.wait_for_function(SCROLL_REGION_SETTLED, timeout=6000)
            goal = await source.locator("#scroll-region").evaluate("region => region.scrollTop")
            assert goal > 0
            tab = await ReviewedTab.review(
                SimpleNamespace(context=follower), target, origin=origin, **viewport
            )
            previous = await target.locator("#scroll-region").evaluate("region => region.scrollTop")
            try:
                async with asyncio.timeout(12):
                    while abs(previous - goal) > 0.5:
                        wheel = await asyncio.to_thread(broker.events.get, True, 2)
                        assert wheel["kind"] == "scroll" and wheel["delta_y"] > 0
                        assert wheel["delta_mode"] == mode
                        assert wheel["scroll_before"][1] == pytest.approx(previous, abs=0.5)
                        before = tuple(wheel["scroll_before"])
                        after = tuple(wheel["scroll_after"])
                        size = tuple(wheel["scroll_size"])
                        rect = tuple(wheel["scroll_rect"])
                        send = await tab.prepare_action(
                            Scroll(
                                wheel["sequence"],
                                wheel["x"],
                                wheel["y"],
                                mode,
                                before,
                                after,
                                size,
                                rect,
                                (time.time() + 5) * 1000,
                            )
                        )
                        await send()
                        previous = await target.locator("#scroll-region").evaluate(
                            "region => region.scrollTop"
                        )
                        assert previous == pytest.approx(after[1], abs=0.5)
            finally:
                await tab.close()
            assert await target.evaluate("scrollY") == 0
            # Page navigation ends this generation; it must never silently rearm.
            await source.goto(local_sites.second)
            assert await asyncio.to_thread(broker.closed.wait, 10)
            assert broker.events.empty()
            # No launch capability or capture payload was written in the profile.
            key = launch_key.hex().encode()
            assert all(key not in p.read_bytes() for p in (root / "addon").glob("*"))
        # Closed browser data is the input to backup/export/snapshot code.
        # Neither the native credential nor raw event payloads may live there.
        for path in (root / "leader").rglob("*"):
            if path.is_file() and not path.is_symlink():
                payload = path.read_bytes()
                if launch_key in payload or launch_key.hex().encode() in payload:
                    pytest.fail("A capture credential entered closed-profile storage")


@pytest.mark.browser
async def test_a_copied_extension_and_key_cannot_change_the_bound_profile(local_sites):
    origin = local_sites.first.rstrip("/")
    host = os.environ.get("CPM_CAPTURE_FROZEN_HOST")
    with capture_probe(origin, frozen_host=Path(host) if host else None) as (
        root,
        broker,
        prepared,
    ):
        options = offline_launch(Profile(name="Wrong-profile control").to_camoufox_launch_options())
        options.update(headless=True, viewport={"width": 900, "height": 700})
        prepared["user_data_dir"] = str(root / "different-profile")
        # Even sharing the launch key is insufficient when ancestry/profile differs.
        async with AsyncCamoufox(**{**options, **prepared}) as browser:
            page = await browser.new_page()
            await page.goto(local_sites.first)
            assert await asyncio.to_thread(broker.closed.wait, 15)
            assert not broker.armed.is_set()
            await page.mouse.click(20, 20)
            assert broker.events.empty()


@pytest.mark.browser
@pytest.mark.parametrize("scenario", ["logout", "recovery", "controller"])
async def test_manager_routes_reviewed_actions_and_ends_the_session(
    profile_manager, local_sites, monkeypatch, scenario
):
    """Use the production channel and lifecycle with a frozen console host."""
    from camoufox_pm.api.principal import Principal
    from camoufox_pm.core import action_sync_service, auth
    from camoufox_pm.core.profile_manager import ProfileManager

    host = os.environ.get("CPM_CAPTURE_FROZEN_HOST")
    if not host:
        pytest.skip("Run the manager integration with the frozen console host")
    image = Path(host).resolve(strict=True)
    monkeypatch.setattr(action_sync_service, "_console_host", lambda _root: (image, image))
    launch = ProfileManager._launch_browser

    async def launch_offline(self, *args, overrides=None, **kwargs):
        public = offline_launch({"geoip": True, **(overrides or {})})
        public["viewport"] = {"width": 900, "height": 700}
        public["humanize"] = False
        return await launch(self, *args, overrides=public, **kwargs)

    monkeypatch.setattr(ProfileManager, "_launch_browser", launch_offline)
    manager = profile_manager
    actor = Principal("session", username="capture-admin")
    user_id = auth.new_user_id()
    await manager.storage.create_user(user_id, actor.username, "unused-test-hash")
    session_hash = auth.hash_token(await auth.create_session(manager.storage, user_id))
    leader = await manager.create_profile("Capture leader", generate_fingerprint=False)
    follower = await manager.create_profile("Capture follower", generate_fingerprint=False)
    origin = local_sites.first.rstrip("/")
    script = """() => {
        document.body.innerHTML = '<button id="go" style="width:96px;height:60px">Go</button>';
        document.body.dataset.clicks = '0';
        document.querySelector('#go').onclick = () => {
            document.body.dataset.clicks = String(Number(document.body.dataset.clicks) + 1);
        };
    }"""
    ready = asyncio.Future()

    async def navigate_leader():
        while leader.id not in manager.browser_sessions.active_sessions:
            await asyncio.sleep(0.05)
        browser = manager.browser_sessions.active_sessions[leader.id].context
        page = next(iter(browser.pages), None) or await browser.new_page()
        await page.goto(local_sites.first)
        await page.evaluate(script)
        await page.evaluate(ADD_SCROLL_REGION)
        ready.set_result(page)

    async def exercise_actions(source, target):
        await source.locator("#go").click()
        await target.wait_for_function("document.body.dataset.clicks === '1'", timeout=8_000)
        await source.mouse.move(400, 270)
        await source.mouse.wheel(0, 100)
        await source.wait_for_function(SCROLL_REGION_SETTLED, timeout=8_000)
        position = await source.evaluate(SCROLL_REGION_POSITION)
        assert position > 0
        await target.wait_for_function(
            f"goal => Math.abs({SCROLL_REGION_POSITION} - goal) <= 0.5",
            arg=position,
            timeout=8_000,
        )
        return position

    navigation = asyncio.create_task(navigate_leader())
    try:
        receipt = await manager.launch_browser(follower.id, headless=True)
        assert receipt["status"] == "launched"
        assert "CPM_ACTION_CAPTURE_PROBE" not in str(receipt)
        follower_session = manager.browser_sessions.active_sessions[follower.id]
        target = next(iter(follower_session.context.pages), None)
        if target is None:
            target = await follower_session.context.new_page()
        await target.goto(local_sites.first)
        await target.evaluate(script)
        await target.evaluate(ADD_SCROLL_REGION)
        if scenario == "controller":
            controller = manager.action_controller
            session_id = await controller.prepare(
                actor,
                session_hash,
                leader_id=leader.id,
                origin=origin,
                followers=((follower_session, target),),
                headless=True,
            )
            assert session_id is not None
            source = await ready

            async def phase(expected):
                while True:
                    snapshot = await controller.status(actor, session_hash, session_id)
                    assert snapshot is not None
                    assert snapshot.phase != "failed"
                    if snapshot.phase == expected:
                        return snapshot
                    await asyncio.sleep(0.05)

            review = await asyncio.wait_for(phase("paused"), 20)
            assert review.binding is not None and review.binding.origin == origin
            assert await target.locator("body").get_attribute("data-clicks") == "0"
            assert await controller.start(actor, session_hash, session_id, binding=review.binding)
            await asyncio.wait_for(phase("running"), 10)
            await exercise_actions(source, target)
            assert await controller.stop(actor, session_hash, session_id, pause=True)
            result = await asyncio.wait_for(phase("stopped"), 12)
            assert result.reason == "paused"
            assert not result.uncertain
            assert set(manager.browser_sessions.active_sessions) == {leader.id, follower.id}
            assert not await controller.start(
                actor, session_hash, session_id, binding=review.binding
            )
            return
        async with manager.prepare_action_capture(
            actor, session_hash, profile_id=leader.id, origin=origin, headless=True
        ) as prepared:
            source = await ready
            run = await prepared.prepare(prepared.binding, ((follower_session, target),))
            assert await prepared.start()
            position = await exercise_actions(source, target)
            if scenario == "recovery":
                async with asyncio.timeout(30):
                    while (status := await prepared.recover(actor, session_hash)) == "pending":
                        continue
                assert status == "closed"
                assert run.stopped.is_set()
                assert not manager.browser_sessions.active_sessions
                assert await manager.storage.get_lease(leader.id) == (None, None)
                assert await manager.storage.get_lease(follower.id) == (None, None)
            else:
                assert await manager.storage.delete_session(session_hash)
                await asyncio.wait_for(run.stopped.wait(), 5)
                assert run.reason == "authority_lost"
                assert await prepared.recover(actor, session_hash) == "unavailable"
                await source.locator("#go").click()
                assert await target.locator("body").get_attribute("data-clicks") == "1"
                await source.mouse.move(400, 270)
                await source.mouse.wheel(0, 100)
                await source.wait_for_function(
                    f"previous => {SCROLL_REGION_POSITION} > previous",
                    arg=position,
                    timeout=8_000,
                )
                assert await target.evaluate(SCROLL_REGION_POSITION) == pytest.approx(
                    position, abs=0.5
                )
            assert not await prepared.start()
    finally:
        navigation.cancel()
        await asyncio.gather(navigation, return_exceptions=True)
        manager.action_controller.begin_shutdown()
        await manager.close_all_browsers()
        await manager.action_controller.shutdown()
