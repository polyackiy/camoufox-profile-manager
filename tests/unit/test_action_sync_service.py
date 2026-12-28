"""Keep the prepared launch callback internal and out of browser receipts."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from camoufox_pm.api.principal import Principal
from camoufox_pm.core.action_sync_service import (
    ActionSyncUnavailable,
    CaptureLaunch,
    PreparedActionLeader,
)
from camoufox_pm.core.browser_session import BrowserSession
from tests.unit.test_action_sync import prepare, submit

RECOVERY_ACTOR = Principal("session", "recovery-admin")
RECOVERY_HASH = "f" * 64


def prepared_controller(manager, run, leader, capture, authorized=True):
    authority = SimpleNamespace(
        is_authenticated=AsyncMock(return_value=authorized),
        matches_request=lambda actor, token: (actor, token) == (RECOVERY_ACTOR, RECOVERY_HASH),
    )
    authorized_cohort = AsyncMock(return_value=authorized)
    channel = SimpleNamespace(stop=capture.stop, close=AsyncMock())
    controller = PreparedActionLeader(
        SimpleNamespace(browser_sessions=manager), leader, authority, None, channel, None, None
    )
    controller._run = run
    controller._bound_authority = SimpleNamespace(authorize=authorized_cohort)
    return controller, authority, authorized_cohort


async def test_recovery_closes_reviewed_cohort_and_discards_waiting_input():
    entered, closed = asyncio.Event(), asyncio.Event()
    sequences = []

    async def dispatch(click):
        sequences.append(click.sequence)
        entered.set()
        await closed.wait()

    manager, run, capture, leader, (follower,) = prepare(dispatch)
    unrelated = BrowserSession("unrelated", SimpleNamespace(__aexit__=AsyncMock()))
    manager.active_sessions[unrelated.profile_id] = unrelated

    async def finish_transport(*_):
        closed.set()

    follower.camoufox = SimpleNamespace(__aexit__=AsyncMock(side_effect=finish_transport))
    controller, _, authorize = prepared_controller(manager, run, leader, capture)
    try:
        assert await run.start()
        assert submit(run, 1)
        await asyncio.wait_for(entered.wait(), 1)
        assert submit(run, 2)
        assert await controller.recover(RECOVERY_ACTOR, RECOVERY_HASH, timeout=1) == "closed"
        authorize.assert_awaited_once_with(run.sessions)
        assert run.stopped.is_set() and run.uncertain
        assert sequences == [1]
        assert manager.active_sessions == {"unrelated": unrelated}
        unrelated.camoufox.__aexit__.assert_not_awaited()
        assert {call.args for call in manager._storage.release_lease.await_args_list} == {
            (leader.profile_id, "owner"),
            (follower.profile_id, "owner"),
        }
    finally:
        closed.set()
        assert await run.stop(timeout=1)


async def test_recovery_timeout_and_cancellation_keep_teardown_and_lease_owned():
    manager, run, capture, leader, (follower,) = prepare(AsyncMock())
    entered, release = asyncio.Event(), asyncio.Event()

    async def shutdown(*_):
        entered.set()
        await release.wait()

    follower.camoufox = SimpleNamespace(__aexit__=AsyncMock(side_effect=shutdown))
    controller, authority, _ = prepared_controller(manager, run, leader, capture)
    closing = None
    try:
        attempts = await asyncio.gather(
            controller.recover(RECOVERY_ACTOR, RECOVERY_HASH, timeout=0.05),
            controller.recover(RECOVERY_ACTOR, RECOVERY_HASH, timeout=0.05),
        )
        assert attempts == ["pending", "pending"]
        assert entered.is_set()
        assert manager.active_sessions[follower.profile_id] is follower
        assert (follower.profile_id, "owner") not in {
            call.args for call in manager._storage.release_lease.await_args_list
        }
        waiter = asyncio.create_task(controller.recover(RECOVERY_ACTOR, RECOVERY_HASH, timeout=1))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert await controller.recover(RECOVERY_ACTOR, RECOVERY_HASH, timeout=0.01) == "pending"
        closing = asyncio.create_task(controller.close())
        done, _ = await asyncio.wait((closing,), timeout=0.01)
        assert not done, "Owner cleanup must keep admission through scoped teardown"
        authority.is_authenticated.return_value = False
        assert (
            await controller.recover(RECOVERY_ACTOR, RECOVERY_HASH, timeout=0.01) == "unavailable"
        )
        follower.camoufox.__aexit__.assert_awaited_once()
    finally:
        release.set()
        authority.is_authenticated.return_value = True
        assert await controller.recover(RECOVERY_ACTOR, RECOVERY_HASH, timeout=1) == "closed"
        if closing is not None:
            await asyncio.wait_for(closing, 1)


async def test_unconfirmed_recovery_keeps_the_browser_and_lease_for_retry():
    manager, run, capture, leader, (follower,) = prepare(AsyncMock())
    follower.camoufox = SimpleNamespace(__aexit__=AsyncMock(side_effect=OSError("SDK close")))
    controller, _, _ = prepared_controller(manager, run, leader, capture)
    assert await controller.recover(RECOVERY_ACTOR, RECOVERY_HASH, timeout=1) == "unconfirmed"
    assert manager.active_sessions == {follower.profile_id: follower}
    manager._storage.release_lease.assert_awaited_once_with(leader.profile_id, "owner")
    assert not run.uncertain

    follower.camoufox.__aexit__.side_effect = None
    assert await manager.close_and_release(follower.profile_id)
    assert not manager.active_sessions


async def test_recovery_keeps_leases_when_a_closed_transport_has_not_settled(monkeypatch):
    from camoufox_pm.core import browser_session

    monkeypatch.setattr(browser_session, "ACTION_SYNC_DRAIN_SECONDS", 0.02)
    entered, finish = asyncio.Event(), asyncio.Event()

    async def dispatch(_click):
        entered.set()
        await finish.wait()

    manager, run, capture, leader, (follower,) = prepare(dispatch)
    controller, _, _ = prepared_controller(manager, run, leader, capture)
    try:
        assert await run.start()
        assert submit(run, 1)
        await asyncio.wait_for(entered.wait(), 1)
        assert await controller.recover(RECOVERY_ACTOR, RECOVERY_HASH, timeout=1) == "unconfirmed"
        assert run.draining.is_set() and not run.stopped.is_set() and run.uncertain
        assert set(manager.active_sessions) == {leader.profile_id, follower.profile_id}
        manager._storage.release_lease.assert_not_awaited()
    finally:
        finish.set()
        assert await run.stop(timeout=1)
        assert await manager.close_all() == 2


@pytest.mark.parametrize("authorized,replaced", [(False, False), (True, True)])
async def test_recovery_refuses_revoked_cookie_or_replaced_browser(authorized, replaced):
    manager, run, capture, leader, (follower,) = prepare(AsyncMock())
    if replaced:
        manager.active_sessions[follower.profile_id] = BrowserSession(follower.profile_id, None)
    controller, _, _ = prepared_controller(manager, run, leader, capture, authorized)
    before = manager.active_sessions.copy()
    try:
        assert await controller.recover(RECOVERY_ACTOR, RECOVERY_HASH, timeout=1) == "unavailable"
        assert manager.active_sessions == before
        manager._storage.release_lease.assert_not_awaited()
    finally:
        assert await run.stop(timeout=1)


async def test_recovery_with_a_different_cookie_never_reaches_cohort_admission():
    manager, run, capture, leader, _ = prepare(AsyncMock())
    controller, _, authorize = prepared_controller(manager, run, leader, capture)
    try:
        assert await controller.recover(RECOVERY_ACTOR, "e" * 64) == "unavailable"
        authorize.assert_not_awaited()
        assert not run.draining.is_set()
        manager._storage.release_lease.assert_not_awaited()
    finally:
        assert await run.stop(timeout=1)


async def test_recovery_refuses_to_close_when_authority_lookup_fails():
    manager, run, capture, leader, _ = prepare(AsyncMock())
    controller, _, authorize = prepared_controller(manager, run, leader, capture)
    authorize.side_effect = OSError("temporary storage failure")
    try:
        assert await controller.recover(RECOVERY_ACTOR, RECOVERY_HASH) == "unavailable"
        assert not run.draining.is_set()
        manager._storage.release_lease.assert_not_awaited()
    finally:
        assert await run.stop(timeout=1)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows requires the bundled console host")
def test_source_console_host_keeps_launch_path_but_binds_os_process_image(tmp_path, monkeypatch):
    from camoufox_pm.core import action_sync_service

    interpreter = tmp_path / "test venv" / "python"
    image = tmp_path / "Python.app" / "Python"
    monkeypatch.setattr(action_sync_service.sys, "executable", str(interpreter))
    monkeypatch.setattr(
        action_sync_service.psutil, "Process", lambda: SimpleNamespace(exe=lambda: str(image))
    )
    launcher, expected_image = action_sync_service._console_host(tmp_path)
    assert f"'{interpreter}' -I -m camoufox_pm.core.action_capture_host" in launcher.read_text()
    assert expected_image == image


@pytest.mark.parametrize("kind", ["legacy_api_key", "anonymous_local", "system", "session"])
async def test_prepared_launch_requires_a_current_cookie(profile_manager, monkeypatch, kind):
    launch = AsyncMock()
    monkeypatch.setattr(profile_manager, "_launch_browser", launch)
    with pytest.raises(ActionSyncUnavailable):
        async with profile_manager.prepare_action_capture(
            Principal(kind, username="owner"),
            "f" * 64,
            profile_id="leader",
            origin="https://example.test",
        ):
            pytest.fail("Invalid authority reached the prepared browser")
    launch.assert_not_awaited()


async def test_private_capture_configuration_never_enters_launch_receipt(
    profile_manager, monkeypatch, tmp_path
):
    selected = await profile_manager.create_profile("Test", generate_fingerprint=False)
    from tests.unit.test_browser_session import FakeCamoufox

    captured = []
    public = []

    class Camoufox(FakeCamoufox):
        def __init__(self, **options):
            super().__init__()
            self.options = options

        async def start(self):
            captured.append(self.options["from_options"]["env"].copy())
            return await super().start()

    def sdk_options(**options):
        assert options["firefox_user_prefs"]["general.smoothScroll.mouseWheel"] is False
        public.append(dict(options.get("env") or {}))
        return {"env": public[-1].copy()}

    monkeypatch.setattr("camoufox.utils.launch_options", sdk_options)
    monkeypatch.setattr("camoufox_pm.core.browser_session.AsyncCamoufox", Camoufox)
    monkeypatch.setattr("camoufox_pm.core.fingerprint_store.resolve", lambda _options: None)
    channel = SimpleNamespace(
        environment=lambda *_a, **_kw: "private-native-token", stop=lambda: None
    )
    capture = CaptureLaunch(
        SimpleNamespace(is_authenticated=AsyncMock(return_value=True)),
        SimpleNamespace(blocked=False),
        channel,
        tmp_path / "browser",
        "native-extension",
        tmp_path / "addon",
        tmp_path / "host",
    )
    try:
        receipt = await profile_manager._launch_browser(selected.id, capture_launch=capture)
        session = profile_manager.browser_sessions.active_sessions[selected.id]
        assert captured[0]["CPM_ACTION_CAPTURE_PROBE"] == "private-native-token"
        assert "CPM_ACTION_CAPTURE_PROBE" not in public[0]
        assert "private-native-token" not in str(receipt)
        assert "CPM_ACTION_CAPTURE_PROBE" not in session.camoufox.options["from_options"]["env"]
        assert session.camoufox.options["telemetry"] is False
        assert session.action_capture is channel
    finally:
        await profile_manager.close_all_browsers()


async def test_prepared_options_refuse_revoked_cookie_before_issuing_capability(tmp_path):
    def refuse_config(*_args, **_kwargs):
        pytest.fail("The revoked session received a launch capability")

    capture = CaptureLaunch(
        SimpleNamespace(is_authenticated=AsyncMock(return_value=False)),
        SimpleNamespace(blocked=False),
        SimpleNamespace(environment=refuse_config),
        tmp_path / "browser",
        "native-extension",
        tmp_path / "addon",
        tmp_path / "host",
    )
    with pytest.raises(ActionSyncUnavailable):
        await capture.options({})


@pytest.mark.parametrize(
    "origin", ["https://example.test", "https://localhost/path", "http://localhost@elsewhere.test"]
)
def test_prepared_playback_rejects_reserved_domains_and_malformed_origins(origin):
    from camoufox_pm.core.action_sync_service import _reviewed_origin

    with pytest.raises(ActionSyncUnavailable):
        _reviewed_origin(origin)
    assert _reviewed_origin("http://127.0.0.1:8080") == "http://127.0.0.1:8080"


@pytest.mark.parametrize(
    "variable,value", [("DEBUGP", ""), ("DEBUG", "pw:protocol"), ("DEBUG", "*")]
)
async def test_prepared_launch_refuses_protocol_logging(monkeypatch, tmp_path, variable, value):
    monkeypatch.setenv(variable, value)
    authority = SimpleNamespace(is_authenticated=AsyncMock(return_value=True))
    capture = CaptureLaunch(
        authority,
        SimpleNamespace(blocked=False),
        SimpleNamespace(),
        tmp_path / "browser",
        "native-extension",
        tmp_path / "addon",
        tmp_path / "host",
    )
    with pytest.raises(ActionSyncUnavailable):
        await capture.options({"persistent_context": True, "headless": False})
    authority.is_authenticated.assert_not_awaited()


@pytest.mark.parametrize(
    "origin",
    [
        "https://docs.python.org",
        "https://www.rfc-editor.org",
        "https://a-b.org",
        "https://localhost:8000",
        "http://127.0.0.1",
    ],
)
def test_review_exact_origins(origin):
    from camoufox_pm.core.action_sync_service import _reviewed_origin

    assert _reviewed_origin(origin) == origin


@pytest.mark.parametrize(
    "origin",
    [
        "http://example.org",
        "https://localhost:0",
        "https://localhost:443",
        "https://user@example.org",
        "https://example.org:8443",
        "https://-example.org",
        "https://example.org/",
        "https://example.org#fragment",
        "https://example.org?p",
        "https://*.example.org",
        "https://exAmple.org",
        "https://a..org",
        "https://example.org.",
        "https://[::1]",
        "https://10.0.0.1",
        "https://example.local",
        "https://foo.localhost",
        "https://127.1",
        "https://example.org\n",
        "https://example.org\\@another.org",
    ],
)
def test_reject_ambiguous_origins(origin):
    from camoufox_pm.core.action_sync_service import _reviewed_origin

    with pytest.raises(ActionSyncUnavailable):
        _reviewed_origin(origin)


def test_same_document_urls_pin_exact_single_tab_and_private_route():
    from camoufox_pm.core.action_sync_service import _same_document_urls

    origin = "https://docs.python.org"
    url = origin + "/path?key=value#part"
    source = SimpleNamespace(url=url, is_closed=lambda: False)
    page = SimpleNamespace(url=url, is_closed=lambda: False)
    leader = SimpleNamespace(context=SimpleNamespace(pages=[source]))
    follower = SimpleNamespace(context=SimpleNamespace(pages=[page]))
    cohort = ((follower, page),)
    assert _same_document_urls(leader, cohort, origin, url)
    for changed in (origin + "/path", url + "2", origin + ".other.org/path"):
        source.url = changed
        assert not _same_document_urls(leader, cohort, origin, url)
    source.url = url
    follower.context.pages = [SimpleNamespace(url=url, is_closed=lambda: False)]
    assert not _same_document_urls(leader, cohort, origin, url)
    follower.context.pages = [page]
    leader.context.pages.append(page)
    assert not _same_document_urls(leader, cohort, origin, url)


def test_reviewed_browser_binds_owned_managed_image_and_profile(tmp_path):
    image = tmp_path / "managed"
    profile = tmp_path / "profile"
    child = SimpleNamespace(
        exe=lambda: str(image),
        cmdline=lambda: ["browser", "-profile", str(profile)],
        is_running=lambda: True,
    )
    children = [child]
    driver = SimpleNamespace(
        exe=lambda: str(tmp_path / "driver"), children=lambda: children, is_running=lambda: True
    )
    session = BrowserSession("follower", None)
    session._owned_processes.root = driver
    assert session.reviewed_browser(image, profile) is None
    session.isolated_actions = True
    assert session.reviewed_browser(image, profile) is child
    assert session.reviewed_browser(tmp_path / "other", profile) is None
    assert session.reviewed_browser(image, tmp_path / "other") is None
    children.append(child)
    assert session.reviewed_browser(image, profile) is None
    children.pop()
    child.cmdline = lambda: ["browser", "-profile", str(profile), "--profile=other"]
    assert session.reviewed_browser(image, profile) is None


def test_reject_unsafe_https_launch_options():
    from camoufox_pm.core.browser_session import supports_isolated_actions

    assert supports_isolated_actions({"config": {"screen.width": 1200}})
    for flag in ("disableWorldIsolation", "allowMainWorld", "forceScopeAccess"):
        assert not supports_isolated_actions({"config": {flag: True}})
    for option in ("main_world_eval", "ignore_https_errors", "from_options"):
        assert not supports_isolated_actions({option: True})
