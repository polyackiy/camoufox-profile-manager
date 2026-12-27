"""A reviewed controller preserves the worker and the originating cookie."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from camoufox_pm.api.principal import Principal
from camoufox_pm.core import auth
from camoufox_pm.core.action_capture_channel import CaptureBinding
from camoufox_pm.core.browser_session import BrowserSession

ORIGIN = "http://127.0.0.1:8000"
ACTOR = Principal("session", "local-admin")
BINDING = CaptureBinding(3, ORIGIN, 900, 700)


async def test_controller_prepares_without_starting_and_requires_the_original_login(
    profile_manager, monkeypatch
):
    storage = profile_manager.storage
    user_id = auth.new_user_id()
    await storage.create_user(user_id, ACTOR.username, "unused")
    session_hash = auth.hash_token(await auth.create_session(storage, user_id))
    other_hash = auth.hash_token(await auth.create_session(storage, user_id))
    follower = BrowserSession("follower", None)
    board = object()
    binding = BINDING
    drain = asyncio.Event()
    entered, closed = asyncio.Event(), asyncio.Event()
    run = SimpleNamespace(stopped=drain, draining=drain, reason=None, uncertain=False, followers=())

    def stop_run():
        drain.set()

    run.stop_accepting = stop_run
    owner = None

    async def prepare(broker_binding, followers):
        assert asyncio.current_task() is owner
        assert broker_binding is binding
        assert followers == ((follower, board),)
        return run

    async def start():
        assert asyncio.current_task() is owner
        entered.set()
        await drain.wait()
        return True

    @asynccontextmanager
    async def prepared(principal, token, **options):
        nonlocal owner
        owner = asyncio.current_task()
        assert (principal, token) == (ACTOR, session_hash)
        assert options == {"profile_id": "leader", "origin": ORIGIN, "headless": True}
        try:
            yield SimpleNamespace(binding=binding, prepare=prepare, start=start)
        finally:
            assert asyncio.current_task() is owner
            closed.set()

    monkeypatch.setattr(profile_manager, "prepare_action_capture", prepared)
    controller = profile_manager.action_controller

    async def request():
        return await controller.prepare(
            ACTOR,
            session_hash,
            leader_id="leader",
            origin=ORIGIN,
            followers=((follower, board),),
            headless=True,
        )

    accepted = [item for item in await asyncio.gather(request(), request()) if item is not None]
    assert len(accepted) == 1
    session_id = accepted[0]
    try:

        async def paused():
            while (await controller.status(ACTOR, session_hash, session_id)).phase != "paused":
                await asyncio.sleep(0)

        await asyncio.wait_for(paused(), 1)
        assert not entered.is_set()
        assert (await controller.status(ACTOR, session_hash, session_id)).binding == BINDING
        assert not await controller.start(
            ACTOR, session_hash, session_id, binding=CaptureBinding(4, ORIGIN, 900, 700)
        )
        assert await controller.status(ACTOR, other_hash, session_id) is None
        assert not await controller.start(ACTOR, other_hash, session_id, binding=BINDING)
        assert await controller.start(ACTOR, session_hash, session_id, binding=BINDING)
        await asyncio.wait_for(entered.wait(), 1)
        assert await controller.stop(ACTOR, session_hash, session_id, pause=True)
        await asyncio.wait_for(closed.wait(), 1)
        report = await controller.status(ACTOR, session_hash, session_id)
        assert report.phase == "stopped"
        assert report.reason == "paused"
        assert not await controller.start(ACTOR, session_hash, session_id, binding=BINDING)
    finally:
        await controller.shutdown()


async def test_controller_logout_during_start_stops_the_run(profile_manager, monkeypatch):
    storage = profile_manager.storage
    user_id = auth.new_user_id()
    await storage.create_user(user_id, ACTOR.username, "unused")
    session_hash = auth.hash_token(await auth.create_session(storage, user_id))
    arming, continue_arm, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()
    closed = asyncio.Event()
    run = SimpleNamespace(
        stopped=drained, draining=drained, reason="authority_lost", uncertain=False, followers=()
    )
    run.stop_accepting = drained.set

    async def start():
        arming.set()
        await continue_arm.wait()
        return True

    @asynccontextmanager
    async def prepared(*_args, **_kwargs):
        try:
            yield SimpleNamespace(binding=BINDING, prepare=AsyncMock(return_value=run), start=start)
        finally:
            closed.set()

    monkeypatch.setattr(profile_manager, "prepare_action_capture", prepared)
    controller = profile_manager.action_controller
    session_id = await controller.prepare(
        ACTOR,
        session_hash,
        leader_id="leader",
        origin=ORIGIN,
        followers=((BrowserSession("follower", None), object()),),
    )
    assert session_id is not None
    try:

        async def request_start():
            while not await controller.start(ACTOR, session_hash, session_id, binding=BINDING):
                await asyncio.sleep(0)

        await asyncio.wait_for(request_start(), 1)
        await asyncio.wait_for(arming.wait(), 1)
        assert await storage.delete_session(session_hash)
        continue_arm.set()
        await asyncio.wait_for(closed.wait(), 1)
        assert drained.is_set()
        assert await controller.status(ACTOR, session_hash, session_id) is None
    finally:
        continue_arm.set()
        await controller.shutdown()


@pytest.mark.parametrize("kind", ["legacy_api_key", "anonymous_local"])
async def test_controller_cannot_be_prepared_without_a_login_session(profile_manager, kind):
    controller = profile_manager.action_controller
    assert (
        await controller.prepare(
            Principal(kind),
            None,
            leader_id="leader",
            origin=ORIGIN,
            followers=((BrowserSession("follower", None), object()),),
        )
        is None
    )


async def test_stop_cancels_preparation_and_cannot_start_afterwards(profile_manager, monkeypatch):
    storage = profile_manager.storage
    user_id = auth.new_user_id()
    await storage.create_user(user_id, ACTOR.username, "unused")
    session_hash = auth.hash_token(await auth.create_session(storage, user_id))
    entering, released = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def prepared(*_args, **_kwargs):
        entering.set()
        try:
            await asyncio.Future()
            yield
        finally:
            released.set()

    monkeypatch.setattr(profile_manager, "prepare_action_capture", prepared)
    controller = profile_manager.action_controller
    session_id = await controller.prepare(
        ACTOR,
        session_hash,
        leader_id="leader",
        origin=ORIGIN,
        followers=((BrowserSession("follower", None), object()),),
    )
    assert session_id is not None
    try:
        await asyncio.wait_for(entering.wait(), 1)
        assert not await controller.start(ACTOR, session_hash, session_id, binding=BINDING)
        assert await controller.stop(ACTOR, session_hash, session_id)
        await asyncio.wait_for(released.wait(), 1)
        assert not await controller.start(ACTOR, session_hash, session_id, binding=BINDING)
    finally:
        await controller.shutdown()


async def test_controller_reports_autonomous_drain_and_joins_a_cancelled_shutdown(
    profile_manager, monkeypatch
):
    storage = profile_manager.storage
    user_id = auth.new_user_id()
    await storage.create_user(user_id, ACTOR.username, "unused")
    session_hash = auth.hash_token(await auth.create_session(storage, user_id))
    draining, stopped, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    run = SimpleNamespace(
        stopped=stopped, draining=draining, reason=None, uncertain=False, followers=()
    )
    run.stop_accepting = draining.set

    @asynccontextmanager
    async def prepared(*_args, **_kwargs):
        try:
            yield SimpleNamespace(
                binding=BINDING,
                prepare=AsyncMock(return_value=run),
                start=AsyncMock(return_value=True),
            )
        finally:
            closed.set()

    monkeypatch.setattr(profile_manager, "prepare_action_capture", prepared)
    controller = profile_manager.action_controller
    session_id = await controller.prepare(
        ACTOR,
        session_hash,
        leader_id="leader",
        origin=ORIGIN,
        followers=((BrowserSession("follower", None), object()),),
    )
    assert session_id is not None

    async def wait_phase(expected):
        while (await controller.status(ACTOR, session_hash, session_id)).phase != expected:
            await asyncio.sleep(0)

    shutdown = None
    try:
        await asyncio.wait_for(wait_phase("paused"), 1)
        assert await controller.start(ACTOR, session_hash, session_id, binding=BINDING)
        await asyncio.wait_for(wait_phase("running"), 1)
        run.reason = "deadline"
        run.uncertain = True
        draining.set()
        snapshot = await controller.status(ACTOR, session_hash, session_id)
        assert (snapshot.phase, snapshot.reason, snapshot.uncertain) == (
            "draining",
            "deadline",
            True,
        )
        shutdown = asyncio.create_task(controller.shutdown())
        await asyncio.sleep(0)
        shutdown.cancel()
        done, _ = await asyncio.wait((shutdown,), timeout=0.01)
        assert not done
        assert not closed.is_set()
        stopped.set()
        with pytest.raises(asyncio.CancelledError):
            await shutdown
        assert closed.is_set()
        snapshot = await controller.status(ACTOR, session_hash, session_id)
        assert (snapshot.phase, snapshot.reason, snapshot.uncertain) == (
            "stopped",
            "deadline",
            True,
        )
    finally:
        stopped.set()
        if shutdown is not None:
            await asyncio.gather(shutdown, return_exceptions=True)
        await controller.shutdown()


@pytest.mark.parametrize("fail", [False, True])
async def test_controller_preserves_per_follower_acknowledgements_after_stop(
    profile_manager, monkeypatch, fail
):
    from camoufox_pm.core.action_sync import FollowerStatus
    from tests.unit.test_action_sync import prepare, submit

    storage = profile_manager.storage
    user_id = auth.new_user_id()
    await storage.create_user(user_id, ACTOR.username, "unused")
    session_hash = auth.hash_token(await auth.create_session(storage, user_id))
    sent, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def first(_item):
        sent.set()

    async def second(_item):
        entered.set()
        await release.wait()
        if fail:
            raise OSError("connection lost")

    _, run, _, leader, followers = prepare(first, second, timeout=5)

    @asynccontextmanager
    async def prepared(*_args, **_kwargs):
        yield SimpleNamespace(binding=BINDING, prepare=AsyncMock(return_value=run), start=run.start)

    monkeypatch.setattr(profile_manager, "prepare_action_capture", prepared)
    controller = profile_manager.action_controller
    session_id = await controller.prepare(
        ACTOR,
        session_hash,
        leader_id=leader.profile_id,
        origin=ORIGIN,
        followers=tuple((session, object()) for session in followers),
    )
    assert session_id is not None

    async def wait_phase(expected):
        while (await controller.status(ACTOR, session_hash, session_id)).phase != expected:
            await asyncio.sleep(0)

    try:
        await asyncio.wait_for(wait_phase("paused"), 1)
        assert await controller.start(ACTOR, session_hash, session_id, binding=BINDING)
        await asyncio.wait_for(wait_phase("running"), 1)
        assert submit(run, 1)
        await asyncio.wait_for(asyncio.gather(sent.wait(), entered.wait()), 1)
        assert await controller.stop(ACTOR, session_hash, session_id)
        draining = await controller.status(ACTOR, session_hash, session_id)
        assert draining.phase == "draining" and not draining.partial
        assert draining.followers == (
            FollowerStatus("follower-0", last_acknowledged=1),
            FollowerStatus("follower-1", in_flight=1),
        )
        release.set()
        await asyncio.wait_for(wait_phase("stopped"), 1)
        final = await controller.status(ACTOR, session_hash, session_id)
        assert final.partial is fail
        assert final.uncertain is fail
        assert final.followers == (
            FollowerStatus("follower-0", last_acknowledged=1),
            FollowerStatus("follower-1", last_acknowledged=0 if fail else 1, uncertain=fail),
        )
        assert draining.followers[1].in_flight == 1
        assert not submit(run, 2)
    finally:
        release.set()
        await controller.shutdown()
