"""Successful launch measurements stay independent of diagnostics and profile edits."""

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.fernet import Fernet

from camoufox_pm.api.dependencies import get_profile_manager
from camoufox_pm.config import get_settings
from camoufox_pm.core import proxy_check
from camoufox_pm.core.browser_session import BrowserLaunchError

PROXY = {
    "type": "http",
    "server": "first.example:8080",
    "username": "proxy-user",
    "password": "proxy-password",
}
ORIGINAL_IP = "198.51.100.10"
NEW_IP = "198.51.100.20"
CHECK_IP = "198.51.100.30"


@pytest.mark.asyncio
async def test_last_browser_exit_changes_only_after_a_measured_success(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "secret_key", Fernet.generate_key().decode())
    manager = get_profile_manager()
    probe = AsyncMock(return_value=(ORIGINAL_IP, 2))
    launch = AsyncMock(return_value=SimpleNamespace(process_id=123))
    monkeypatch.setattr(proxy_check, "resolve_exit_ip", probe)
    monkeypatch.setattr(manager.browser_sessions, "launch", launch)
    monkeypatch.setattr(
        "camoufox_pm.core.fingerprint_store.resolve",
        lambda options: {"navigator.platform": "Win32"},
    )
    created = await client.post("/api/v1/profiles", json={"name": "Source", "proxy_config": PROXY})
    assert created.status_code == 201, created.text
    profile_id = created.json()["id"]
    path = f"/api/v1/profiles/{profile_id}"

    async def get_exit():
        response = await client.get(path)
        response.raise_for_status()
        return response.json()["last_browser_exit"]

    async def run():
        return await client.post(f"{path}/launch", json={"headless": True})

    assert await get_exit() is None
    assert (await run()).status_code == 200
    previous = await get_exit()
    assert previous["ip"] == ORIGINAL_IP and previous["previous_proxy"] is False
    assert datetime.fromisoformat(previous["measured_at"]).utcoffset() is not None
    assert launch.await_args.args[1]["geoip"] == ORIGINAL_IP
    probe.assert_awaited_once()
    await manager.release_all_leases()

    renamed = await client.put(path, json={"name": "Renamed"})
    assert renamed.json()["last_browser_exit"] == previous

    # Bulk inventory assignment has its own SQL write path.
    inventory = await client.post(
        "/api/v1/proxies", json={**PROXY, "name": "Replacement", "server": "second.example:8080"}
    )
    assert inventory.status_code == 201, inventory.text
    replacement = inventory.json()["data"]
    assigned = await client.post(
        f"/api/v1/proxies/{replacement['id']}/assign",
        json={
            "proxy_row_version": replacement["row_version"],
            "profiles": [{"id": profile_id, "row_version": renamed.json()["row_version"]}],
        },
    )
    assert assigned.status_code == 200 and assigned.json()["data"]["assigned"], assigned.text
    previous = {**previous, "previous_proxy": True}
    assert await get_exit() == previous

    probe.return_value = (NEW_IP, 2)
    launch.side_effect = BrowserLaunchError("synthetic startup failure")
    assert (await run()).status_code == 500
    assert await get_exit() == previous
    launch.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await manager.launch_browser(profile_id)
    assert await get_exit() == previous

    launch.side_effect = None
    assert (await run()).status_code == 200
    latest = await get_exit()
    assert latest["ip"] == NEW_IP and latest["previous_proxy"] is False
    assert latest["measured_at"] > previous["measured_at"]
    await manager.release_all_leases()

    monkeypatch.setattr(
        proxy_check,
        "check",
        AsyncMock(
            return_value=proxy_check.ProxyCheckResult(
                reachable=True, location=proxy_check.ProxyLocation(CHECK_IP), latency_ms=3
            )
        ),
    )
    response = await client.post(f"{path}/check-proxy")
    assert response.status_code == 200, response.text
    stored = (await client.get(path)).json()
    assert stored["proxy_check"]["ip"] == CHECK_IP
    assert stored["last_browser_exit"] == latest

    cloned = await client.post(f"{path}/clone", json={"new_name": "Clone"})
    assert cloned.status_code == 201, cloned.text
    assert cloned.json()["last_browser_exit"] is None
    archive = await client.get(f"{path}/export")
    archive.raise_for_status()
    imported = await client.post(
        "/api/v1/profiles/import",
        files={"file": ("profile.zip", archive.content, "application/zip")},
    )
    assert imported.status_code == 201, imported.text
    assert imported.json()["last_browser_exit"] is None


@pytest.mark.asyncio
async def test_direct_launch_reuses_its_geoip_measurement(client, monkeypatch):
    from camoufox_pm.core import browser_session

    probe = AsyncMock(return_value=(ORIGINAL_IP, 2))
    monkeypatch.setattr(proxy_check, "resolve_exit_ip", probe)
    monkeypatch.setattr("camoufox_pm.core.fingerprint_store.resolve", lambda _: {})
    sdk = SimpleNamespace(start=AsyncMock(), __aexit__=AsyncMock())
    sdk.start.return_value = SimpleNamespace()
    launcher = Mock(return_value=sdk)
    monkeypatch.setattr(browser_session, "AsyncCamoufox", launcher)

    created = await client.post("/api/v1/profiles", json={"name": "Direct"})
    created.raise_for_status()
    path = f"/api/v1/profiles/{created.json()['id']}"
    launched = await client.post(f"{path}/launch", json={"headless": True})
    assert launched.status_code == 200, launched.text

    try:
        assert launcher.call_args.kwargs["geoip"] == ORIGINAL_IP
        probe.assert_awaited_once_with(None, timeout=proxy_check.LAUNCH_TIMEOUT)
        stored = (await client.get(path)).json()["last_browser_exit"]
        assert stored["ip"] == ORIGINAL_IP and stored["previous_proxy"] is False
    finally:
        await client.post(f"{path}/close")
