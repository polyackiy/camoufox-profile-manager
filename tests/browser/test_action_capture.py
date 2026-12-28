"""Developer gate: actual upstream extension/native host, two disposable browsers."""

import asyncio
import json
import os
import platform
import queue
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from camoufox import AsyncCamoufox
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from scripts.action_sync_probe import capture_probe

from camoufox_pm.core.action_capture import encode_message
from camoufox_pm.core.action_sync import Scroll
from camoufox_pm.core.action_sync_tabs import ReviewedTab
from camoufox_pm.core.models import BrowserSettings, Profile
from tests.browser.support import offline_launch


async def hover_scroll_region(source):
    # The button acknowledgement can precede compositor hit testing
    # for the list. Confirm a stable hover in the actual leader document.
    await source.locator("#scroll-region").hover()
    await source.wait_for_function(
        """() => {
            const region = document.querySelector('#scroll-region');
            if (document.visibilityState !== 'visible' || !region.querySelector('em:hover')) {
                delete region.dataset.hoverSince;
                return false;
            }
            region.dataset.hoverSince ??= String(performance.now());
            return performance.now() - Number(region.dataset.hoverSince) >= 250;
        }""",
        timeout=5000,
    )


ADD_SCROLL_REGION = """() => {
    const region = document.createElement('section');
    region.id = 'scroll-region';
    region.style = 'position:fixed;left:380px;top:230px;width:230px;height:130px;' +
      'overflow:auto;scrollbar-width:none';
    // Keep room for 65 full notches even without intermediate frames.
    region.innerHTML = Array.from({length: 2000}, (_, i) =>
      `<em style="display:block;height:50px">Ordinary page region · ${i + 1}</em>`).join('');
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
                    while True:
                        matched = abs(previous - goal) <= 0.5
                        try:
                            wheel = await asyncio.to_thread(
                                broker.events.get, True, 0.3 if matched else 2
                            )
                        except queue.Empty:
                            if matched:
                                break
                            raise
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
            # All packets for the settled wheel gesture were delivered before
            # navigation, including a possible final subpixel adjustment.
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


PHYSICAL_DEVICE = os.environ.get("CPM_ACTION_PHYSICAL_DEVICE")
PHYSICAL_SCROLL_TIMEOUT = 25_000
PHYSICAL_SCROLL_COUNTS = """() => {
    const region = document.querySelector('#scroll-region');
    return [Number(region.dataset.wheels), Number(region.dataset.scrolls),
            Number(region.dataset.outerScrolls)];
}"""


async def label_physical_window(page, role):
    await page.evaluate(
        """role => {
            document.title = role;
            const heading = document.createElement('h1');
            heading.textContent = role;
            const prompt = document.createElement('p');
            prompt.id = 'scroll-prompt';
            prompt.textContent = role === 'LEADER'
                ? 'Wait for the Start test button.' : 'Watch this window. Use the wheel in LEADER only.';
            document.querySelector('#go').remove();
            document.body.prepend(heading, prompt);
            document.body.style.minHeight = '2300px';
            const region = document.querySelector('#scroll-region');
            Object.assign(region.dataset, {wheels: 0, scrolls: 0, outerScrolls: 0});
            window.addEventListener('wheel', (event) => {
                if (event.isTrusted) {
                    region.dataset.wheels++;
                    region.dataset.wheelUnit = event.deltaMode;
                    region.dataset.mixedAxes = Boolean(event.deltaX && event.deltaY);
                }
            }, true);
            region.addEventListener('scroll', () => region.dataset.scrolls++);
            document.addEventListener('scroll', (event) => {
                if (event.target === document) region.dataset.outerScrolls++;
            }, true);
            Object.assign(region.style, {
                left: '32px', top: '220px', width: '450px', height: '230px',
                outline: role === 'LEADER' ? 'solid 3px #145cac' : 'solid 3px #92400e',
                background: role === 'LEADER' ? '#eaf3ff' : '#fef3c7',
            });
            region.innerHTML = Array.from({length: 200}, (_, i) =>
                `<em style="display:block;padding:18px;border-bottom:1px solid #aeb9ca">
                 Scroll here · ${i + 1}</em>`).join('');
        }""",
        role,
    )


async def confirm_physical_leader(page):
    await page.bring_to_front()
    await page.evaluate("""() => {
        const start = document.createElement('button');
        start.id = 'start-physical';
        start.textContent = 'Start test / Начать проверку';
        start.style.cssText = 'padding:12px 20px; font-size:18px';
        start.addEventListener('click', (event) => {
            if (!event.isTrusted) return;
            document.body.dataset.physicalReady = '1';
            start.remove();
        });
        document.body.insertBefore(start, document.querySelector('#scroll-region'));
    }""")
    print("Click Start test in LEADER before using the wheel.", flush=True)
    await page.wait_for_function("document.body.dataset.physicalReady === '1'", timeout=35_000)


async def observe_physical_scroll(page, prompt, direction):
    # Publish the prompt and sample both counters in one event-loop turn.
    previous, wheels = await page.evaluate(
        """text => {
            const region = document.querySelector('#scroll-region');
            document.querySelector('#scroll-prompt').textContent = text;
            return [region.scrollTop, Number(region.dataset.wheels)];
        }""",
        prompt,
    )
    print(prompt, flush=True)
    await page.wait_for_function(
        """({previous, direction, wheels}) => {
            const region = document.querySelector('#scroll-region');
            return Number(region.dataset.wheels) > wheels &&
              (region.scrollTop - previous) * direction > 1 &&
              performance.now() - Number(region.dataset.movedAt) > 400;
        }""",
        arg={"previous": previous, "direction": direction, "wheels": wheels},
        timeout=PHYSICAL_SCROLL_TIMEOUT,
    )
    return await page.evaluate(SCROLL_REGION_POSITION)


async def exercise_physical_scroll(source, target, status):
    for page in (source, target):
        assert await page.evaluate("document.scrollingElement.scrollHeight > innerHeight")
    steps = [("Scroll down a little in the blue area, then stop and wait.", 1)]
    if PHYSICAL_DEVICE == "trackpad":
        steps.append(
            (
                "Quickly scroll farther down the list with the trackpad. Lift your fingers and wait.",
                1,
            )
        )
    steps.append(("Scroll up in the blue area, then wait.", -1))
    for prompt, direction in steps:
        try:
            position = await observe_physical_scroll(source, prompt, direction)
            await target.wait_for_function(
                """goal => {
                    const region = document.querySelector('#scroll-region');
                    return Math.abs(region.scrollTop - goal) <= 0.5 &&
                      performance.now() - Number(region.dataset.movedAt) > 250;
                }""",
                arg=position,
                timeout=8_000,
            )
        except PlaywrightTimeoutError:
            evidence = """() => {
                const region = document.querySelector('#scroll-region');
                const {wheelUnit, mixedAxes, wheels, scrolls} = region.dataset;
                return {position: region.scrollTop, outer: scrollY, visibility: document.visibilityState,
                        wheelUnit, mixedAxes, wheels, scrolls};
            }"""
            report = await status()
            print(
                f"Scroll diagnostic: phase={report.phase if report else 'unavailable'} "
                f"reason={report.reason if report else 'unknown'} "
                f"leader={await source.evaluate(evidence)} follower={await target.evaluate(evidence)}",
                flush=True,
            )
            pytest.fail(
                "The two test scroll regions did not settle at the same position", pytrace=False
            )
        assert await source.evaluate("scrollY") == 0
        assert await target.evaluate("scrollY") == 0
        wheels, _, outer_scrolls = await target.evaluate(PHYSICAL_SCROLL_COUNTS)
        assert wheels == outer_scrolls == 0
        print("Follower matched the leader.", flush=True)
    return await target.evaluate(SCROLL_REGION_POSITION)


class CaptureArchiveEvidence:
    """Retain the canaries in memory without exposing them in failure diagnostics."""

    COOKIE = "closed-profile-acceptance-canary"

    def __init__(self):
        self._markers = set()
        self._kinds = set()

    def remember_channel(self, channel):
        if not channel._key or not channel._challenge:
            pytest.fail("The native channel lacks validation canaries", pytrace=False)
        self._markers.update(
            (channel._key, channel._key.hex().encode(), channel._challenge.encode())
        )

    def remember_submit(self, action, proof):
        self._kinds.add(action["kind"])
        self._markers.update((encode_message(action), json.dumps(action).encode(), proof.encode()))

    def check_archive(self, path):
        if self._kinds != {"click", "scroll"}:
            pytest.fail("The channel did not submit both test action types", pytrace=False)
        cookie_found = False
        try:
            with zipfile.ZipFile(path) as archive:
                for name in archive.namelist():
                    content = archive.read(name)
                    if any(
                        marker in content or marker in name.encode() for marker in self._markers
                    ):
                        pytest.fail(
                            "A closed-profile archive included native capture data", pytrace=False
                        )
                    if name.endswith("/cookies.sqlite") and self.COOKIE.encode() in content:
                        cookie_found = True
        except (OSError, RuntimeError, zipfile.BadZipFile):
            pytest.fail("Could not inspect a closed-profile archive", pytrace=False)
        if not cookie_found:
            pytest.fail(
                "A closed-profile archive lacked the test's persistent cookie", pytrace=False
            )


async def verify_closed_profile_archives(manager, profile_id, evidence, root):
    from camoufox_pm.core.backups import ProfileBackupManager
    from camoufox_pm.core.profile_operations import (
        profile_data_path,
        profile_operation,
        run_file_operation,
    )
    from camoufox_pm.core.update_permissions import create_private_directory
    from camoufox_pm.sync.runtime import installed_compatibility
    from camoufox_pm.sync.snapshots import build_snapshot

    create_private_directory(root)
    exported = await manager.export_profile(profile_id, root / "export.zip")
    manager_backups = ProfileBackupManager(manager)
    backups = await manager_backups.create_backups([profile_id])
    assert not backups["skipped"]
    [backup] = backups["backups"]
    snapshot = root / "snapshot.zip"
    async with profile_operation(manager, profile_id) as profile:
        await run_file_operation(
            build_snapshot,
            profile,
            profile_data_path(manager, profile),
            snapshot,
            installed_compatibility(),
        )
    for path in (exported, manager_backups.directory / f"{backup['id']}.zip", snapshot):
        evidence.check_archive(path)


@pytest.mark.browser
@pytest.mark.parametrize(
    "scenario",
    [
        "logout",
        "recovery",
        "controller",
        "controller-fast",
        pytest.param(
            "physical",
            marks=pytest.mark.skipif(
                PHYSICAL_DEVICE not in ("mouse", "trackpad"),
                reason="Explicit operator-run test with a mouse or trackpad",
            ),
        ),
    ],
)
async def test_manager_routes_reviewed_actions_and_ends_the_session(
    profile_manager, local_sites, monkeypatch, scenario
):
    """Use the production channel and lifecycle with a frozen console host."""
    from camoufox_pm.api.principal import Principal
    from camoufox_pm.core import action_sync_service, auth
    from camoufox_pm.core.action_capture_channel import CaptureChannel
    from camoufox_pm.core.profile_manager import ProfileManager

    host = os.environ.get("CPM_CAPTURE_FROZEN_HOST")
    if not host:
        pytest.skip("Run the manager integration with the frozen console host")
    image = Path(host).resolve(strict=True)
    monkeypatch.setattr(action_sync_service, "_console_host", lambda _root: (image, image))
    launch = ProfileManager._launch_browser
    physical = scenario == "physical"

    async def launch_offline(self, *args, overrides=None, **kwargs):
        public = offline_launch({"geoip": True, **(overrides or {})})
        public["viewport"] = (
            {"width": 650, "height": 570} if physical else {"width": 900, "height": 700}
        )
        public["humanize"] = False
        return await launch(self, *args, overrides=public, **kwargs)

    monkeypatch.setattr(ProfileManager, "_launch_browser", launch_offline)
    manager = profile_manager
    evidence = CaptureArchiveEvidence()
    scroll_submissions = 0
    previous_endpoint = None
    contiguous = True
    if scenario in ("controller", "controller-fast", "recovery"):
        read_event = CaptureChannel.read_event

        async def record_action(self, submit=None):
            if submit is None:
                return await read_event(self)

            def record_submission(action, proof):
                nonlocal scroll_submissions, previous_endpoint, contiguous
                if not submit(action, proof):
                    return False
                if action["kind"] == "scroll":
                    scroll_submissions += 1
                    if previous_endpoint is not None:
                        contiguous &= previous_endpoint == action["scroll_before"]
                    previous_endpoint = action["scroll_after"]
                if scenario == "recovery":
                    evidence.remember_submit(action, proof)
                return True

            return await read_event(self, record_submission)

        monkeypatch.setattr(CaptureChannel, "read_event", record_action)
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
        if physical:
            await label_physical_window(page, "LEADER")
        ready.set_result(page)

    async def exercise_actions(source, target):
        await source.bring_to_front()
        # On cold Linux and Mac runners the extension can acknowledge arming
        # while delivery of the first isolated input is still stalled. Give
        # browser startup time to settle before sending any test input.
        if platform.system() in ("Darwin", "Linux"):
            await asyncio.sleep(12)
        await source.locator("#go").click()
        await target.wait_for_function("document.body.dataset.clicks === '1'", timeout=8_000)
        await hover_scroll_region(source)
        if scenario == "controller-fast":
            # Preserve the unpaced load probe separately from channel lifetime.
            for index in range(180):
                await source.mouse.wheel((0, 2, -2)[index % 3], 9)
                await asyncio.sleep(0.060)
                if index >= 89 and scroll_submissions > 64:
                    break
            snapshot = await status()
            assert snapshot is not None
            if snapshot.phase != "running":
                pytest.fail(
                    f"Rapid scroll stopped: reason={snapshot.reason} "
                    f"admitted={scroll_submissions} contiguous={contiguous} "
                    f"acked={snapshot.followers[0].last_acknowledged} "
                    f"uncertain={snapshot.uncertain}",
                    pytrace=False,
                )
        elif scenario == "controller":
            # One Gecko 159 notch can produce several smooth-scroll packets.
            # Exercise channel lifetime with separate completed gestures. A
            # full queue must still stop the group in the overflow tests.
            await source.evaluate("""() => {
                const region = document.querySelector('#scroll-region');
                region.dataset.ends = '0';
                region.dataset.wheels = '0';
                region.addEventListener('wheel', event => {
                    if (event.isTrusted) region.dataset.wheels++;
                }, {capture: true, passive: true});
                region.addEventListener('scrollend', () => region.dataset.ends++);
            }""")
            for index in range(65):
                # A notch may produce multiple native scrollend events. Sample
                # the actual baseline instead of comparing to the loop index.
                before, ends = await source.evaluate("""() => {
                    const region = document.querySelector('#scroll-region');
                    return [region.scrollTop, Number(region.dataset.ends)];
                }""")
                previous = scroll_submissions
                await source.mouse.wheel((0, 2, -2)[index % 3], 100)
                try:
                    await source.wait_for_function(
                        """([before, ends]) => {
                            const region = document.querySelector('#scroll-region');
                            return Number(region.dataset.ends) > ends &&
                                region.scrollTop > before &&
                                performance.now() - Number(region.dataset.movedAt) > 250;
                        }""",
                        arg=[before, ends],
                        timeout=5000,
                    )
                    goal = await source.evaluate(SCROLL_REGION_POSITION)
                    await target.wait_for_function(
                        f"goal => Math.abs({SCROLL_REGION_POSITION} - goal) <= 0.5",
                        arg=goal,
                        timeout=5000,
                    )
                except PlaywrightTimeoutError:
                    snapshot = await status()
                    assert snapshot is not None
                    observed = await source.evaluate("""() => {
                        const region = document.querySelector('#scroll-region');
                        return [Number(region.dataset.wheels), Number(region.dataset.ends),
                                region.scrollTop > 0, region.matches(':hover')];
                    }""")
                    pytest.fail(
                        f"Gesture {index + 1} timed out: phase={snapshot.phase} "
                        f"wheels={observed[0]} ends={observed[1]} "
                        f"moved={observed[2]} hovered={observed[3]} "
                        f"reason={snapshot.reason} admitted={scroll_submissions} "
                        f"acked={snapshot.followers[0].last_acknowledged} "
                        f"contiguous={contiguous} uncertain={snapshot.uncertain}",
                        pytrace=False,
                    )
                assert scroll_submissions > previous
                if scroll_submissions > 64:
                    break
        else:
            await source.mouse.wheel(0, 100)
        await source.wait_for_function(SCROLL_REGION_SETTLED, timeout=8_000)
        position = await source.evaluate(SCROLL_REGION_POSITION)
        assert position > 0
        try:
            await target.wait_for_function(
                f"goal => Math.abs({SCROLL_REGION_POSITION} - goal) <= 0.5",
                arg=position,
                timeout=8_000,
            )
        except PlaywrightTimeoutError:
            if scenario != "controller-fast":
                raise
            snapshot = await status()
            assert snapshot is not None
            captured = previous_endpoint is not None and abs(previous_endpoint[1] - position) <= 0.5
            pytest.fail(
                f"Rapid scroll mismatch: phase={snapshot.phase} reason={snapshot.reason} "
                f"admitted={scroll_submissions} contiguous={contiguous} captured={captured} "
                f"acked={snapshot.followers[0].last_acknowledged} uncertain={snapshot.uncertain}",
                pytrace=False,
            )
        return position

    navigation = asyncio.create_task(navigate_leader())
    try:
        receipt = await manager.launch_browser(follower.id, headless=not physical)
        assert receipt["status"] == "launched"
        assert "CPM_ACTION_CAPTURE_PROBE" not in str(receipt)
        follower_session = manager.browser_sessions.active_sessions[follower.id]
        target = next(iter(follower_session.context.pages), None)
        if target is None:
            target = await follower_session.context.new_page()
        await target.goto(local_sites.first)
        await target.evaluate(script)
        await target.evaluate(ADD_SCROLL_REGION)
        if physical:
            await label_physical_window(target, "FOLLOWER")
        if scenario in ("controller", "controller-fast", "physical"):
            controller = manager.action_controller
            session_id = await controller.prepare(
                actor,
                session_hash,
                leader_id=leader.id,
                origin=origin,
                followers=((follower_session, target),),
                headless=not physical,
            )
            assert session_id is not None
            source = await asyncio.wait_for(ready, timeout=150)

            async def status():
                return await controller.status(actor, session_hash, session_id)

            async def phase(expected):
                while True:
                    snapshot = await status()
                    assert snapshot is not None
                    assert snapshot.phase != "failed"
                    if snapshot.phase == expected:
                        return snapshot
                    await asyncio.sleep(0.05)

            review = await asyncio.wait_for(phase("paused"), 20)
            assert review.binding is not None and review.binding.origin == origin
            assert await target.locator("body").get_attribute("data-clicks") == "0"
            if physical:
                await confirm_physical_leader(source)
            assert await controller.start(actor, session_hash, session_id, binding=review.binding)
            await asyncio.wait_for(phase("running"), 35 if platform.system() == "Darwin" else 10)
            if physical:
                position = await exercise_physical_scroll(source, target, status)
            else:
                await exercise_actions(source, target)
                assert scroll_submissions > 64
            assert await controller.stop(actor, session_hash, session_id, pause=not physical)
            result = await asyncio.wait_for(phase("stopped"), 12)
            assert result.reason == ("requested" if physical else "paused")
            assert not result.partial
            assert len(result.followers) == 1
            outcome = result.followers[0]
            assert outcome.profile_id == follower.id
            assert outcome.last_acknowledged > 0
            assert outcome.in_flight is None and not outcome.uncertain
            if physical:
                previous_counts = await target.evaluate(PHYSICAL_SCROLL_COUNTS)
                await observe_physical_scroll(
                    source, "Stopped. Scroll down once more inside the blue area.", 1
                )
                await asyncio.sleep(0.8)
                assert await target.evaluate(PHYSICAL_SCROLL_COUNTS) == previous_counts
                assert await target.evaluate(SCROLL_REGION_POSITION) == pytest.approx(
                    position, abs=0.5
                )
                print("Follower stayed still after Stop.", flush=True)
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
            if scenario == "recovery":
                evidence.remember_channel(prepared._channel)
                await source.context.add_cookies(
                    [
                        {
                            "name": "acceptance_cookie",
                            "value": evidence.COOKIE,
                            "url": local_sites.first,
                            "expires": time.time() + 3600,
                        }
                    ]
                )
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
        if scenario == "recovery":
            await verify_closed_profile_archives(
                manager, leader.id, evidence, manager.data_dir / "capture-archives"
            )
    finally:
        navigation.cancel()
        await asyncio.gather(navigation, return_exceptions=True)
        manager.action_controller.begin_shutdown()
        await manager.close_all_browsers()
        await manager.action_controller.shutdown()
