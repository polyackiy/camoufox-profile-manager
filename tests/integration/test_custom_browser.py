"""Profile build selection through the public profile and archive endpoints."""

import io
import json
import os
from datetime import datetime
from pathlib import Path
from zipfile import ZipFile

import pytest

from camoufox_pm.api import dependencies
from camoufox_pm.core import browser_install
from camoufox_pm.core.browser_install import ensure_browser_ready
from tests.integration.test_profile_authorization import setup_actor


@pytest.fixture
def executable(tmp_path):
    contents = tmp_path / "Camoufox.app/Contents"
    (contents / "MacOS").mkdir(parents=True)
    (contents / "Resources").mkdir()
    path = contents / "MacOS" / ("camoufox.exe" if os.name == "nt" else "camoufox")
    path.touch(mode=0o755)
    (contents / "Resources/application.ini").write_text("[App]\nVersion=158.0-beta.3\n")
    return path


async def create(client, executable):
    response = await client.post(
        "/api/v1/profiles",
        json={
            "name": "Custom",
            "generate_fingerprint": False,
            "browser_settings": {"executable_path": str(executable), "executable_version": "1"},
        },
    )
    assert response.status_code == 201
    return response.json()


async def test_custom_build_can_be_repaired_after_removal(client, executable):
    profile = await create(client, executable)
    url = "/api/v1/profiles/" + profile["id"]
    assert profile["browser_settings"]["executable_version"] == "158.0-beta.3"
    assert profile["browser_settings"]["executable_path"] == str(executable)
    executable.unlink()
    settings = (await client.get(url)).json()["browser_settings"]
    assert settings["executable_version"] is None
    assert settings["executable_path"] == str(executable)
    assert (await client.put(url, json={"notes": "repair pending"})).status_code == 200
    invalid = await client.put(url, json={"browser_settings": {"executable_path": "relative"}})
    assert invalid.status_code == 422
    cleared = await client.put(url, json={"browser_settings": {"executable_path": None}})
    assert cleared.status_code == 200
    assert cleared.json()["browser_settings"].get("executable_path") is None


async def test_default_and_explicit_archive_paths(client, executable):
    profile = await create(client, executable)
    source = Path(profile["storage_path"])
    portable_ini = b"[Compatibility]\nLastVersion=158.0-beta.3_20261201000000/20261201000000\n"
    original_ini = (
        portable_ini + b"LastPlatformDir=/host/browser\nLastAppDir=/host/browser/browser\n"
    )
    (source / "compatibility.ini").write_bytes(original_ini)
    (source / "addonStartup.json.lz4").write_bytes(b"source cache")
    url = "/api/v1/profiles/" + profile["id"] + "/export"
    portable = await client.get(url)
    assert portable.status_code == 200
    with ZipFile(io.BytesIO(portable.content)) as archive:
        assert "executable_path" not in json.loads(archive.read("profile.json"))["browser_settings"]
    local = await client.get(url, params={"include_executable_path": True})
    with ZipFile(io.BytesIO(local.content)) as archive:
        assert json.loads(archive.read("profile.json"))["browser_settings"][
            "executable_path"
        ] == str(executable)
    files = {"file": ("profile.zip", local.content)}
    url = "/api/v1/profiles/import"
    restored = await client.post(url, files=files)
    assert restored.status_code == 201
    assert restored.json()["browser_settings"].get("executable_path") is None
    restored_dir = Path(restored.json()["storage_path"])
    assert (restored_dir / "compatibility.ini").read_bytes() == portable_ini
    assert not (restored_dir / "addonStartup.json.lz4").exists()
    opted_in = await client.post(url, files=files, params={"include_executable_path": True})
    assert opted_in.status_code == 201
    opted_in_dir = Path(opted_in.json()["storage_path"])
    assert (opted_in_dir / "compatibility.ini").read_bytes() == original_ini
    assert (opted_in_dir / "addonStartup.json.lz4").read_bytes() == b"source cache"
    assert opted_in.json()["browser_settings"]["executable_path"] == str(executable)
    executable.unlink()
    invalid = await client.post(url, files=files, params={"include_executable_path": True})
    assert invalid.status_code == 400


async def test_operator_roundtrip_preserves_hidden_build(client, executable, monkeypatch):
    manager, own, _ = await setup_actor(client, "operator", monkeypatch)
    await dependencies.get_storage_manager().set_profile_grant("member", own.id, can_export=True)
    await manager.update_profile(own.id, {"browser_settings": {"executable_path": str(executable)}})
    url = "/api/v1/profiles/" + own.id
    response = await client.get(url)
    assert str(executable) not in response.text
    settings = response.json()["browser_settings"]
    assert settings["executable_version"] == "158.0-beta.3"
    settings["screen"] = "1024x768"
    assert (await client.put(url, json={"browser_settings": settings})).status_code == 200
    assert (await manager.get_profile(own.id)).browser_settings.executable_path == str(executable)
    for change in (
        {"executable_path": None},
        {"executable_path": "/new"},
        {"proxy_auth": "native"},
    ):
        assert (await client.put(url, json={"browser_settings": change})).status_code == 403
    assert (await client.get(url + "/export?include_executable_path=true")).status_code == 403


@pytest.mark.parametrize(
    "invalid", ["relative", "directory", "missing_ini", "bad_version", "missing"]
)
async def test_reject_invalid_build_on_create(client, invalid, tmp_path):
    path = tmp_path / ("browser.exe" if os.name == "nt" else "browser")
    if invalid == "relative":
        path = "relative"
    elif invalid == "directory":
        path.mkdir()
    elif invalid in ("missing_ini", "bad_version"):
        path.touch(mode=0o755)
        if invalid == "bad_version":
            (tmp_path / "application.ini").write_text("[App]\nVersion=unknown\n")
    result = await client.post(
        "/api/v1/profiles",
        json={"name": "Invalid", "browser_settings": {"executable_path": str(path)}},
    )
    assert result.status_code in (400, 422)


async def test_launch_rechecks_selected_binary_without_managed_install(
    profile_manager, executable, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from camoufox_pm.core.browser_session import BrowserLaunchError

    profile = await profile_manager.create_profile(
        "Local", browser_settings={"executable_path": str(executable)}, generate_fingerprint=False
    )
    monkeypatch.setattr(browser_install, "ensure_browser_ready", ensure_browser_ready)
    monkeypatch.setattr(browser_install, "installed_browser", lambda: (False, None))
    monkeypatch.setattr(browser_install, "browser_resources_ready", lambda: True)
    monkeypatch.setattr("camoufox_pm.core.fingerprint_store.resolve", lambda options: {})
    monkeypatch.setattr(
        profile_manager.browser_sessions,
        "launch",
        AsyncMock(return_value=SimpleNamespace(process_id=123)),
    )
    launched = await profile_manager.launch_browser(profile.id)
    assert launched["camoufox_options"]["options"]["executable_path"] == str(executable)
    await profile_manager.storage.release_lease(profile.id, profile_manager.lease_holder)
    executable.unlink()
    with pytest.raises(BrowserLaunchError, match="executable"):
        await profile_manager.launch_browser(profile.id)
    assert (await profile_manager.storage.get_lease(profile.id))[0] is None


async def test_templates_omit_local_executable(profile_manager, executable):
    from camoufox_pm.core.profile_templates import ProfileTemplates

    templates = ProfileTemplates(profile_manager)
    profile = await profile_manager.create_profile(
        "Source", browser_settings={"executable_path": str(executable)}, generate_fingerprint=False
    )
    template = await templates.from_profile(profile.id, profile.row_version, "Portable")
    assert "executable_path" not in template["browser_settings"]
    fresh = await templates.create_profile(template["id"], 0, "New")
    assert fresh.browser_settings.executable_path is None


async def test_action_capture_rejects_different_build_before_host_registration(
    profile_manager, executable, monkeypatch
):
    from unittest.mock import AsyncMock

    from camoufox_pm.core.action_sync_service import ActionSyncAuthority, ActionSyncUnavailable

    selected = await profile_manager.create_profile(
        "Custom", browser_settings={"executable_path": str(executable)}, generate_fingerprint=False
    )
    monkeypatch.setattr(ActionSyncAuthority, "authenticate", AsyncMock(return_value=object()))
    trusted = executable.parent / "managed"
    trusted.touch()
    monkeypatch.setattr("camoufox.multiversion.get_active_path", lambda: trusted.parent)
    monkeypatch.setattr("camoufox.pkgman.launch_path", lambda _: str(trusted))
    with pytest.raises(ActionSyncUnavailable, match="managed browser"):
        async with profile_manager.prepare_action_capture(
            None, None, profile_id=selected.id, origin="http://localhost"
        ):
            pytest.fail("capture started")


async def test_profile_summary_and_refresh_use_selected_build(client, executable, monkeypatch):
    from camoufox_pm.core import fingerprint_store

    profile = await create(client, executable)
    manager = dependencies.get_profile_manager()
    await manager.storage.set_launch_pin(
        profile["id"],
        {"navigator.userAgent": "Mozilla/5.0 (rv:157.0) Gecko/20100101 Firefox/157.0"},
        datetime.now(),
    )
    monkeypatch.setattr(fingerprint_store, "installed_major", lambda: 170)
    url = "/api/v1/profiles/" + profile["id"]
    summary = (await client.get(url)).json()["fingerprint"]
    assert summary["installed_major"] == 158
    assert summary["browser_outdated"]

    def resolve(options):
        assert options["executable_path"] == str(executable)
        return {"navigator.userAgent": "Mozilla/5.0 (rv:158.0) Gecko/20100101 Firefox/158.0"}

    monkeypatch.setattr(fingerprint_store, "resolve", resolve)
    refreshed = await client.post(url + "/refresh-browser")
    assert refreshed.status_code == 200
    assert refreshed.json()["fingerprint"]["browser_outdated"] is False
    executable.unlink()
    summary = (await client.get(url)).json()["fingerprint"]
    assert summary["installed_major"] is None
    assert summary["browser_outdated"] is False


async def test_profile_remains_readable_when_binary_stat_fails(client, executable, monkeypatch):
    from pathlib import Path

    profile = await create(client, executable)
    original = Path.is_file

    def inaccessible(path):
        if path == executable:
            raise PermissionError
        return original(path)

    monkeypatch.setattr(Path, "is_file", inaccessible)
    detail = await client.get("/api/v1/profiles/" + profile["id"])
    assert detail.status_code == 200
    assert detail.json()["browser_settings"]["executable_version"] is None
    listing = await client.get("/api/v1/profiles")
    assert listing.status_code == 200
    assert listing.json()["profiles"][0]["id"] == profile["id"]


async def test_local_default_browser(client, executable, tmp_path, monkeypatch, profile_manager):
    from camoufox_pm.config import get_settings

    monkeypatch.setattr(get_settings(), "db_path", str(tmp_path / "profiles.db"))
    monkeypatch.setattr(browser_install, "installed_browser", lambda: (False, None))
    monkeypatch.setattr(browser_install, "browser_resources_ready", lambda: False)
    properties = executable.parents[1] / "Resources/properties.json"
    valid_properties = '[{"property": "navigator.userAgent", "type": "str"}]'
    properties.write_text(valid_properties, encoding="utf-8")
    url = "/api/v1/system/browser"
    profile = await profile_manager.create_profile("Default", generate_fingerprint=False)
    response = await client.put(url, json={"executable_path": str(executable.parents[2])})
    assert response.status_code == 200
    assert response.json()["data"]["installed"] is False
    assert response.json()["data"]["executable_path"] == str(executable)
    monkeypatch.setattr(browser_install, "browser_resources_ready", lambda: True)
    assert browser_install.BrowserInstaller().status().installed
    assert (await client.put(url, json={"executable_path": "relative"})).status_code == 422
    assert profile.to_camoufox_launch_options()["executable_path"] == str(executable)
    assert "executable_path" not in profile.to_camoufox_launch_options(use_default_browser=False)
    profile.browser_settings.executable_path = "/other"
    assert profile.to_camoufox_launch_options()["executable_path"] == "/other"
    properties.write_text("[", encoding="utf-8")
    corrupted = (await client.get(url)).json()["data"]
    assert corrupted["state"] == "error"
    assert corrupted["installed"] is False
    assert corrupted["executable_path"] == str(executable)
    properties.write_text(valid_properties, encoding="utf-8")
    assert (await client.get(url)).json()["data"]["installed"] is True
    executable.unlink()
    assert (await client.get(url)).json()["data"]["state"] == "error"
    cleared = await client.put(url, json={"executable_path": None})
    assert cleared.json()["data"]["executable_path"] is None
    assert browser_install.selected_browser() is None


@pytest.mark.parametrize(
    "contents", ["[", "{}", "[]", "[{}]", '[{"property": "navigator.userAgent"}]']
)
async def test_local_browser_selection_rejects_invalid_properties(
    client, executable, tmp_path, monkeypatch, contents
):
    from camoufox_pm.config import get_settings

    monkeypatch.setattr(get_settings(), "db_path", str(tmp_path / "profiles.db"))
    monkeypatch.setattr(browser_install, "browser_resources_ready", lambda: True)
    (executable.parents[1] / "Resources/properties.json").write_text(contents, encoding="utf-8")
    response = await client.put("/api/v1/system/browser", json={"executable_path": str(executable)})
    assert response.status_code == 422
    assert browser_install.selected_browser() is None
