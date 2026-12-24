"""Profile-level SOCKS5 authentication selection and the launch boundary."""

from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from camoufox_pm.core import browser_session, fingerprint_store
from camoufox_pm.core.models import BrowserSettings
from tests.unit.test_browser_session import FakeCamoufox


def test_native_proxy_is_opt_in_and_validated():
    assert BrowserSettings().proxy_auth == "relay"
    with pytest.raises(ValidationError):
        BrowserSettings(proxy_auth="unsupported")


async def test_profile_keeps_auth_choice_through_fingerprint_and_launch(
    profile_manager, monkeypatch
):
    profile = await profile_manager.create_profile(
        name="proxy", browser_settings={"proxy_auth": "native"}
    )
    clone = await profile_manager.clone_profile(profile.id, "clone")
    rotated = await profile_manager.rotate_profile_fingerprint(profile.id)
    assert clone.browser_settings.proxy_auth == rotated.browser_settings.proxy_auth == "native"

    prepared = []
    monkeypatch.setattr(
        fingerprint_store, "resolve", lambda options: prepared.append(dict(options)) or {}
    )
    launch = AsyncMock(return_value=browser_session.BrowserSession(profile.id, camoufox=None))
    monkeypatch.setattr(profile_manager.browser_sessions, "launch", launch)
    await profile_manager.launch_browser(profile.id)
    assert launch.await_args.args[1]["proxy_auth"] == "native"
    assert prepared and all("proxy_auth" not in options for options in prepared)


@pytest.mark.parametrize("fail", [False, True])
async def test_native_credentials_reach_only_the_verified_context(fail, monkeypatch):
    options_seen = []
    registered = []
    fake = FakeCamoufox()
    manager = browser_session.BrowserSessionManager()

    async def register(*, script):
        registered.append(True)
        assert not manager.is_running("profile")
        assert "fixture-user" in script and "fixture-secret" in script
        if fail:
            raise RuntimeError(script)

    def launch(**options):
        options_seen.append(options)
        return fake

    # Isolate native code discovery from the SDK/context handoff.
    monkeypatch.setattr(
        browser_session, "_native_socks_executable", lambda options: "/verified/browser"
    )
    monkeypatch.setattr(browser_session, "AsyncCamoufox", launch)
    fake.browser.add_init_script = register
    options = {
        "proxy_auth": "native",
        "persistent_context": True,
        "proxy": {
            "server": "socks5://127.0.0.1:7777",
            "username": "fixture-user",
            "password": "fixture-secret",
        },
    }
    if fail:
        with pytest.raises(browser_session.BrowserLaunchError) as error:
            await manager.launch("profile", options)
        assert "fixture-" not in str(error.value)
        assert fake.exits == 1 and not manager.is_live("profile")
    else:
        session = await manager.launch("profile", options)
        assert session.socks_relay is None
        await manager.close("profile")
    assert registered == [True]
    assert options_seen[0]["proxy"] == {"server": "socks5://127.0.0.1:7777"}
    assert "fixture-" not in repr(options_seen) and "proxy_auth" not in options_seen[0]
    assert options_seen[0]["executable_path"] == "/verified/browser"


def test_unrecognized_juggler_uses_relay_even_with_matching_version(tmp_path):
    import zipfile

    binary = tmp_path / "camoufox"
    binary.touch()
    (tmp_path / "application.ini").write_text("[App]\nVersion=159.0-beta.44\n")
    with zipfile.ZipFile(tmp_path / "omni.ja", "w") as archive:
        archive.writestr("modules/juggler/TargetRegistry.js", "// unrelated build")
    assert (
        browser_session._native_socks_executable(
            {"persistent_context": True, "executable_path": str(binary)}
        )
        is None
    )
