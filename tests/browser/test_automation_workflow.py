"""Real managed workflows behind authenticated proxies, using isolated TLS trust."""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest
from scripts.installed_proxy_acceptance import (
    DNS_NAMES,
    FixtureService,
    has_path,
    workflow_diagnostics,
)

from camoufox_pm.api.principal import Principal
from camoufox_pm.core import workflows
from camoufox_pm.core.workflow_models import WorkflowDefinition, WorkflowStart
from camoufox_pm.core.workflows import WorkflowEngine, workflow_owner
from tests.browser.support import offline_launch
from tests.browser.test_proxy_protocols import trust_test_ca
from tests.support.proxy_protocols import certificates


def startup_diagnostics(error):
    """Only public library code locations/types, never text, locals or paths."""
    for _ in range(4):
        if error.__cause__ is None:
            break
        error = error.__cause__
    kinds = {
        "InvalidPropertyType",
        "InvalidIP",
        "InvalidProxy",
        "UnknownIPLocation",
        "InvalidLocale",
        "ProfileDirectoryError",
        "FpgenModelError",
        "VirtualDisplayError",
        "FileNotFoundError",
        "PermissionError",
        "ConnectionError",
        "ValueError",
        "TypeError",
        "KeyError",
        "TimeoutError",
        "Error",
        "BrowserLaunchError",
        "OSError",
        "RuntimeError",
        "AssertionError",
        "UnsupportedVersion",
        "InvalidOS",
        "NonFirefoxFingerprint",
        "InvalidConstraints",
        "RestrictiveConstraints",
        "WorkflowConflict",
    }
    kind = type(error).__name__
    frames = []
    trace = error.__traceback__
    while trace:
        code = trace.tb_frame.f_code
        path = Path(code.co_filename)
        if {"camoufox", "camoufox_pm", "playwright", "fpgen"}.intersection(path.parts):
            frames.append({"file": path.name, "function": code.co_name, "line": trace.tb_lineno})
        trace = trace.tb_next
    result = {"kind": kind if kind in kinds else "other", "frames": frames[-4:]}
    if isinstance(error, OSError):
        for key in ("errno", "winerror"):
            value = getattr(error, key, None)
            result[key] = value if type(value) is int else None
    return result


@pytest.mark.browser
@pytest.mark.parametrize("protocol", ["https", "socks5"])
@pytest.mark.parametrize("headless", [True, False], ids=["headless", "desktop"])
async def test_workflow_navigation_after_authenticated_launch_readiness(
    profile_manager, tmp_path, monkeypatch, protocol, headless
):
    from playwright.async_api import BrowserContext

    async def timed_out(*_args, **_kwargs):
        raise asyncio.TimeoutError

    monkeypatch.setattr(BrowserContext, "new_page", timed_out)
    certs = certificates(tmp_path, dns_names=DNS_NAMES)
    monkeypatch.setenv("SSL_CERT_FILE", str(certs[0]))
    manager = profile_manager
    launch = manager.browser_sessions.launch
    startup = []
    step_failure = {}
    target_status = []
    original_failure_code = workflows.safe_failure_code

    def observe_failure(error):
        step_failure.update(startup_diagnostics(error))
        return original_failure_code(error)

    def observe_response(response):
        if response.url == target_url and len(target_status) < 4:
            target_status.append(response.status)

    monkeypatch.setattr(workflows, "safe_failure_code", observe_failure)

    async def controlled_launch(profile_id, options, on_exit=None):
        try:
            session = await launch(
                profile_id, {**offline_launch(options), "headless": headless}, on_exit
            )
            session.context.on("response", observe_response)
            return session
        except Exception as error:
            startup.append(startup_diagnostics(error))
            raise

    monkeypatch.setattr(manager.browser_sessions, "launch", controlled_launch)
    engine = WorkflowEngine(manager.storage, manager)
    with FixtureService(protocol, certs, auth=True) as service:
        fixture = service.fixture
        profile = await manager.create_profile(
            "Disposable workflow",
            proxy_config={
                "type": protocol,
                "server": f"127.0.0.1:{fixture.proxy_port}",
                "username": fixture.username,
                "password": fixture.password,
            },
        )
        trust_test_ca(manager.profiles_dir / f"profile_{profile.id}", certs[0], existing=True)
        nonce = uuid4().hex[:24]
        path = f"/proof/{nonce}-https"
        target_url = f"https://cpm-origin.invalid:{fixture.https_port}{path}"
        definition = WorkflowDefinition(
            name="Controlled workflow",
            steps=[
                {"name": "Start", "action": "launch"},
                {
                    "name": "Visit",
                    "action": "navigate",
                    "url": target_url,
                },
                {"name": "Receipt window", "action": "wait", "seconds": 60},
                {"name": "Finish", "action": "close"},
            ],
        )
        value = engine.store.save(
            definition, await workflow_owner(manager.storage, Principal("anonymous_local"))
        )
        try:
            run = await engine.submit(
                value,
                WorkflowStart(
                    request_id=str(uuid4()),
                    revision=1,
                    targets=[{"profile_id": profile.id, "row_version": profile.row_version}],
                ),
            )
            task = engine.tasks[run["id"]]

            async def browser_receipt():
                receipt = path.replace("/proof/", "/receipt/")
                while True:
                    # Page script can signal before goto settles. Only cancel
                    # the wait step after navigation itself has succeeded.
                    if has_path(service.snapshot()[0], receipt):
                        steps = engine.store.run(run["id"])["targets"][0]["steps"]
                        if steps[1]["state"] == "completed" and steps[2]["state"] == "running":
                            return
                    if task.done():
                        events, tls_failures = service.snapshot()
                        pytest.fail(
                            json.dumps(
                                {
                                    "workflow": workflow_diagnostics(engine.store.run(run["id"])),
                                    "startup": startup,
                                    "step_failure": step_failure,
                                    "target_http_status": target_status,
                                    "target_origin_reached": has_path(events, path),
                                    "fixture_tls_failures": tls_failures,
                                }
                            )
                        )
                    await asyncio.sleep(0.05)

            # Observe an actual browser execution signal instead of assuming a
            # one-second sleep is enough on every native CI host. Then exercise
            # real cancellation/cleanup; installed acceptance covers full close.
            await asyncio.wait_for(browser_receipt(), 150)
            engine.cancel(run["id"])
            await asyncio.wait_for(task, 30)
            saved = engine.store.run(run["id"])
            assert saved["state"] == "cancelled", workflow_diagnostics(saved)
            assert [step["state"] for step in saved["targets"][0]["steps"]] == [
                "completed",
                "completed",
                "cancelled",
                "cancelled",
            ]
            assert has_path(service.snapshot()[0], path.replace("/proof/", "/receipt/"))
            assert not manager.browser_sessions.is_live(profile.id)
        finally:
            await engine.stop()
            await manager.close_all_browsers()
    assert not fixture.tasks


@pytest.mark.browser
async def test_declared_desktop_screen_does_not_inherit_restrictive_host_bounds(
    profile_manager, monkeypatch
):
    from camoufox import utils
    from camoufox.fingerprints import Screen
    from fpgen.exceptions import RestrictiveConstraints

    generate = utils.generate_fingerprint

    def restrictive_model(**options):
        screen = options.get("screen")
        if screen is not None and screen.as_conditions():
            raise RestrictiveConstraints("Synthetic monitor/model constraints conflict")
        return generate(**options)

    manager = profile_manager
    launch = manager.browser_sessions.launch

    async def controlled_launch(profile_id, options, on_exit=None):
        return await launch(profile_id, offline_launch(options), on_exit)

    monkeypatch.setattr(manager.browser_sessions, "launch", controlled_launch)
    profile = await manager.create_profile(
        "Synthetic desktop constraints",
        browser_settings={"screen": "1920x1080", "window_width": 1280, "window_height": 720},
    )
    try:
        # Establish an actual saved identity before changing the host-display
        # conditions. BrowserSettings.screen is stored intent; fpgen owns the
        # generated hardware, so the saved pin is the comparison baseline.
        await manager.launch_browser(profile.id, headless=True, args=["-new-tab", "about:blank"])
        pinned = (await manager.get_profile(profile.id)).fingerprint
        session = manager.browser_sessions.active_sessions[profile.id]
        page = await session.context.new_page()
        expected_screen = await page.evaluate("[screen.width, screen.height]")
        assert expected_screen == [pinned["screen.width"], pinned["screen.height"]]
        await manager.close_browser(profile.id)

        # Model the observed public fpgen failure without relying on a random
        # draw or the runner's monitor. Keep real headed browser execution.
        monkeypatch.setattr(utils, "generate_fingerprint", restrictive_model)
        monkeypatch.setattr(utils, "has_display", lambda _env=None: True)
        monkeypatch.setattr(
            utils,
            "get_screen_cons",
            lambda headless: None if headless is True else Screen(max_width=640, max_height=480),
        )
        await manager.launch_browser(profile.id, args=["-new-tab", "about:blank"])
        session = manager.browser_sessions.active_sessions[profile.id]
        page = await session.context.new_page()
        assert await page.evaluate("[screen.width, screen.height]") == expected_screen
        await manager.close_browser(profile.id)
        assert (await manager.get_profile(profile.id)).fingerprint == pinned
    finally:
        await manager.close_all_browsers()
