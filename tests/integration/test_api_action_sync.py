"""Real administrator cookies and the real controller, with disposable page handles."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from camoufox_pm.api import dependencies
from camoufox_pm.core import action_sync_controller, auth
from camoufox_pm.core.action_capture_channel import CaptureBinding
from camoufox_pm.core.action_sync import FollowerStatus
from camoufox_pm.core.browser_session import BrowserSession

BASE = "/api/v1/action-sync/"
UI = "http://127.0.0.1:9700"
SITE = "http://localhost:8211"
LOGIN = {"username": "reviewer", "password": "test-only-password"}


@pytest.fixture
async def board(client, monkeypatch, request):
    site = getattr(request, "param", SITE)
    client.base_url = UI
    client.headers["origin"] = UI
    manager = dependencies.get_profile_manager()
    await manager.storage.create_user(
        auth.new_user_id(), LOGIN["username"], auth.hash_password(LOGIN["password"])
    )
    assert (await client.post("/api/v1/auth/login", json=LOGIN)).status_code == 200
    leader = await manager.create_profile("leader", generate_fingerprint=False)
    follower = await manager.create_profile("follower", generate_fingerprint=False)
    page = SimpleNamespace(url=site + "/private?secret=hidden", is_closed=lambda: False)
    session = BrowserSession(follower.id, None)
    session.context = SimpleNamespace(pages=[page])
    manager.browser_sessions.active_sessions[follower.id] = session
    stop = asyncio.Event()
    started = asyncio.Event()
    binding = CaptureBinding(7, site, 900, 700)
    run = SimpleNamespace(
        stopped=stop,
        draining=stop,
        reason=None,
        followers=(FollowerStatus(follower.id),),
        uncertain=False,
        stop_accepting=stop.set,
    )

    @asynccontextmanager
    async def prepared(actor, token, **options):
        assert options == {"origin": site, "profile_id": leader.id, "headless": False}

        async def prepare(review, followers):
            assert binding == review and followers == ((session, page),)
            return run

        async def start():
            started.set()
            return True

        yield SimpleNamespace(binding=binding, prepare=prepare, start=start)

    monkeypatch.setattr(manager, "prepare_action_capture", prepared)
    try:
        yield SimpleNamespace(
            body={"leader_id": leader.id, "follower_ids": [follower.id]},
            site=site,
            page=page,
            session=session,
            started=started,
            stop=stop,
        )
    finally:
        await manager.action_controller.shutdown()
        manager.browser_sessions.active_sessions.clear()


async def paused(client, board):
    reply = await client.post(BASE + "prepare", json=board.body)
    assert reply.status_code == 200, reply.text
    data = reply.json()
    assert (
        data["origin"] == board.site and "hidden" not in reply.text and "/private" not in reply.text
    )
    token = {"id": data["id"]}
    async with asyncio.timeout(2):
        while True:
            status = (await client.post(BASE + "status", json=token)).json()
            if status["phase"] == "paused":
                return token, {**board.body, **token, "binding": status["binding"]}
            assert status["phase"] == "preparing"


@pytest.mark.parametrize("board", [SITE, "https://docs.python.org"], indirect=True)
async def test_live_review_start_pause_and_no_replay(client, board):
    token, review = await paused(client, board)
    assert not board.started.is_set()
    for change in (
        {"binding": {**review["binding"], "width": 901}},
        {"leader_id": "aaaaaaaa"},
        {"follower_ids": ["bbbbbbbb"]},
    ):
        assert (await client.post(BASE + "start", json={**review, **change})).status_code == 409
    assert not board.started.is_set()
    assert (await client.post(BASE + "start", json=review)).json() == {"ok": True}
    await asyncio.wait_for(board.started.wait(), 1)
    assert (await client.post(BASE + "pause", json=token)).json() == {"ok": True}
    await asyncio.wait_for(board.stop.wait(), 1)
    assert (await client.post(BASE + "start", json=review)).status_code == 409


async def test_other_cookie_cannot_control_or_keep_alive(client, board, monkeypatch):
    monkeypatch.setattr(action_sync_controller, "PANEL_TIMEOUT", 0.6)
    token, review = await paused(client, board)
    assert (await client.post(BASE + "start", json=review)).status_code == 200
    await asyncio.wait_for(board.started.wait(), 1)
    assert (await client.post("/api/v1/auth/login", json=LOGIN)).status_code == 200
    for cmd in ("status", "stop", "pause"):
        assert (await client.post(BASE + cmd, json=token)).status_code == 404
    await asyncio.wait_for(board.stop.wait(), 2)


async def test_prepare_requires_one_eligible_tab_and_same_origin_admin(client, board):
    for origin in ("null", "https://example.test", "http://localhost:9700"):
        assert (
            await client.post(BASE + "prepare", json=board.body, headers={"origin": origin})
        ).status_code == 403
    for url in (
        UI + "/profiles",
        "http://localhost:9700/",
        "https://example.test/path",
        "http://docs.python.org/",
        "https://user:pass@docs.python.org/",
        "https://docs.python.org:8443/",
        "about:blank",
        "http://user:pass@localhost:8091/",
    ):
        board.page.url = url
        assert (await client.post(BASE + "prepare", json=board.body)).status_code == 409
    board.page.url = SITE
    board.session.context.pages.append(board.page)
    assert (await client.post(BASE + "prepare", json=board.body)).status_code == 409
    response = await client.post(BASE + "prepare", json={**board.body, "url": "do-not-echo-this"})
    assert response.status_code == 422 and "do-not-echo-this" not in response.text
    client.cookies.clear()
    assert (await client.post(BASE + "prepare", json=board.body)).status_code == 401


async def test_anonymous_mode_cannot_prepare(client):
    client.base_url = UI
    response = await client.post(
        BASE + "prepare",
        json={"leader_id": "aaaaaaaa", "follower_ids": ["bbbbbbbb"]},
        headers={"origin": UI},
    )
    assert response.status_code == 403


@pytest.mark.parametrize("role", ["operator", "viewer"])
async def test_profile_grants_cannot_enable_capture(client, board, role):
    storage = dependencies.get_storage_manager()
    login = {**LOGIN, "username": "member"}
    await storage.create_user(
        auth.new_user_id(), "member", auth.hash_password(login["password"]), role=role
    )
    for profile_id in [board.body["leader_id"], *board.body["follower_ids"]]:
        await storage.set_profile_grant("member", profile_id)
    assert (await client.post("/api/v1/auth/login", json=login)).status_code == 200
    assert (await client.post(BASE + "prepare", json=board.body)).status_code == 403
    assert not board.started.is_set()


async def test_prepare_rejects_mixed_origins_and_repeated_profiles(client, board):
    body = board.body
    for extra in [body["leader_id"], *body["follower_ids"]]:
        response = await client.post(
            BASE + "prepare", json={**body, "follower_ids": [*body["follower_ids"], extra]}
        )
        assert response.status_code == 409
    session = BrowserSession("newother", None)
    session.context = SimpleNamespace(
        pages=[SimpleNamespace(url=SITE + "0", is_closed=lambda: False)]
    )
    dependencies.get_profile_manager().browser_sessions.active_sessions["newother"] = session
    response = await client.post(
        BASE + "prepare", json={**body, "follower_ids": [*body["follower_ids"], "newother"]}
    )
    assert response.status_code == 409
