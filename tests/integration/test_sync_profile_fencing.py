"""Every manager path is fenced without starting a browser."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from camoufox_pm.core.profile_operations import profile_operation
from camoufox_pm.core.sync_guard import SyncBlocked, mark_synchronized
from camoufox_pm.sync.engine import Binding, Checkpoint
from camoufox_pm.sync.identity import bootstrap, digest
from camoufox_pm.sync.service import Enrollment, SyncService


@pytest.fixture
async def synchronized(profile_manager):
    manager = profile_manager
    profile = await manager.create_profile("Synchronized")
    await manager.storage.create_user("stable-owner", "owner", "unused", "administrator")
    root, _, membership = bootstrap("https://relay.example")
    device_id = membership.membership.devices[0].device_id
    service = SyncService(Path(manager.storage.db.db_path).resolve().parent / "sync-control")
    enrollment = Enrollment(
        local_user_id="stable-owner",
        device_label="Owner",
        root=root,
        membership=membership,
        membership_digest=digest(membership),
        device_id=device_id,
        vault_kind="native",
        phase="ready",
    )
    service.control.create("installation", enrollment.model_dump(mode="json"))
    remote = str(uuid4())
    state = Binding(
        local_id=profile.id,
        checkpoint=Checkpoint(
            owner_id=root.owner_id,
            profile_id=remote,
            membership_epoch=1,
            checkout_generation=1,
            revision_id=None,
            holder_device_id=device_id,
        ),
        phase="held",
        installed_generation=1,
    )
    service.control.create("profile/" + profile.id, state.model_dump(mode="json"))
    service.control.create("mapping/" + remote, {"local_id": profile.id})
    mark_synchronized(manager, profile, root.owner_id, remote)
    return manager, profile, service


def blocked(service, profile):
    record = service.control.get("profile/" + profile.id)
    service.control.update(record.key, {**record.payload, "phase": "handoff"}, record.revision)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    [
        "update",
        "fingerprint",
        "refresh",
        "reconcile",
        "tags",
        "geography",
        "trash",
        "clone",
        "export",
    ],
)
async def test_all_manager_mutations_reject_handoff(synchronized, operation, tmp_path):
    manager, profile, service = synchronized
    blocked(service, profile)
    operations = {
        "update": lambda: manager.update_profile(profile.id, {"name": "changed"}),
        "fingerprint": lambda: manager.rotate_profile_fingerprint(profile.id),
        "refresh": lambda: manager.refresh_browser_version(profile.id),
        "reconcile": lambda: manager.reconcile_os(profile.id, True),
        "tags": lambda: manager.bulk_update_tags(
            [{"id": profile.id, "row_version": profile.row_version}], ["changed"], []
        ),
        "geography": lambda: manager.clear_geography([profile.id]),
        "trash": lambda: manager.delete_profile(profile.id),
        "clone": lambda: manager.clone_profile(profile.id, "copy"),
        "export": lambda: manager.export_profile(profile.id, tmp_path / "export.zip"),
    }
    with pytest.raises(SyncBlocked):
        await operations[operation]()
    assert (await manager.storage.get_profile(profile.id)).name == "Synchronized"
    assert (await manager.storage.get_lease(profile.id))[0] is None


@pytest.mark.asyncio
async def test_held_edits_take_and_release_local_lease(synchronized, monkeypatch):
    manager, profile, _ = synchronized
    original = manager.storage.update_profile
    observed = []

    async def checked(*args, **kwargs):
        observed.append((await manager.storage.get_lease(profile.id))[0])
        return await original(*args, **kwargs)

    monkeypatch.setattr(manager.storage, "update_profile", checked)
    await manager.update_profile(profile.id, {"name": "edited"})
    assert observed and observed[0]
    assert (await manager.storage.get_lease(profile.id))[0] is None
    with pytest.raises(SyncBlocked):
        await manager.update_profile(
            profile.id, {"storage_path": str(manager.profiles_dir / "other")}
        )


@pytest.mark.asyncio
async def test_launch_blocked_after_lease_before_browser_start(synchronized, monkeypatch):
    manager, profile, service = synchronized
    blocked(service, profile)
    launch = AsyncMock(side_effect=AssertionError("browser must not start"))
    monkeypatch.setattr(manager.browser_sessions, "launch", launch)
    with pytest.raises(SyncBlocked):
        await manager.launch_browser(profile.id)
    launch.assert_not_called()
    assert (await manager.storage.get_lease(profile.id))[0] is None


@pytest.mark.asyncio
async def test_only_internal_sync_operation_bypasses_remote_hold(synchronized):
    manager, profile, service = synchronized
    blocked(service, profile)
    with pytest.raises(SyncBlocked):
        async with profile_operation(manager, profile.id):
            pytest.fail("ordinary operation must be blocked")
    async with profile_operation(manager, profile.id, sync_operation=True) as found:
        assert found.id == profile.id
        assert (await manager.storage.get_lease(profile.id))[0]


@pytest.mark.asyncio
async def test_unbound_edit_serializes_against_first_sync_enrollment(profile_manager, monkeypatch):
    import asyncio

    from camoufox_pm.core.leases import ProfileLocked

    manager = profile_manager
    profile = await manager.create_profile("Local only")
    entered, resume = asyncio.Event(), asyncio.Event()
    original = manager.storage.update_profile

    async def delayed(*args, **kwargs):
        entered.set()
        await resume.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(manager.storage, "update_profile", delayed)
    edit = asyncio.create_task(manager.update_profile(profile.id, {"name": "edited"}))
    await entered.wait()
    try:
        with pytest.raises(ProfileLocked):
            async with profile_operation(manager, profile.id, sync_operation=True):
                pytest.fail("enrollment must wait for the preexisting ordinary edit")
    finally:
        resume.set()
        await edit


@pytest.mark.asyncio
async def test_child_task_cannot_inherit_profile_admission(profile_manager):
    import asyncio

    from camoufox_pm.core.leases import ProfileLocked
    from camoufox_pm.core.sync_admission import profile_admission

    manager = profile_manager
    profile = await manager.create_profile("Local only")

    async def contender():
        with pytest.raises(ProfileLocked):
            async with profile_admission(manager, profile.id):
                pytest.fail("inherited context must not grant admission")

    async with profile_admission(manager, profile.id):
        async with profile_admission(manager, profile.id):
            await asyncio.create_task(contender())


@pytest.mark.asyncio
async def test_windows_admission_existing_create_race(profile_manager, monkeypatch):
    from pathlib import Path

    from camoufox_pm.core import sync_admission
    from camoufox_pm.core.update_permissions import PermissionProtectionError

    manager = profile_manager
    profile = await manager.create_profile("Local")
    async with sync_admission.profile_admission(manager, profile.id):
        pass
    original_exists = Path.exists
    target = manager.data_dir / "profile-admission" / (profile.id + ".lock")
    observed = False

    def raced_exists(path):
        nonlocal observed
        if path == target and not observed:
            observed = True
            return False
        return original_exists(path)

    def windows_existing(_path):
        raise PermissionProtectionError("Windows CREATE_NEW already exists")

    monkeypatch.setattr(Path, "exists", raced_exists)
    monkeypatch.setattr(sync_admission, "create_private_file", windows_existing)
    async with sync_admission.profile_admission(manager, profile.id):
        assert observed


async def test_bound_profile_requires_the_managed_browser(synchronized, tmp_path, monkeypatch):
    manager, profile, _ = synchronized
    executable = tmp_path / "custom.exe"
    executable.touch(mode=0o755)
    (tmp_path / "application.ini").write_text("[App]\nVersion=158.0\n")
    monkeypatch.setattr("camoufox.multiversion.get_active_path", lambda: None)
    with pytest.raises(SyncBlocked, match="managed browser"):
        await manager.update_profile(
            profile.id, {"browser_settings": {"executable_path": str(executable)}}
        )
    assert (await manager.get_profile(profile.id)).browser_settings.executable_path is None


@pytest.mark.parametrize("override", ["browser", "from_options", "executable_path", "environment"])
async def test_bound_launch_selects_only_managed_browser(
    synchronized, monkeypatch, tmp_path, override
):
    from types import SimpleNamespace

    from camoufox_pm.core.browser_session import BrowserLaunchError

    manager, profile, _ = synchronized
    managed = tmp_path / "managed.exe"
    managed.touch(mode=0o755)
    monkeypatch.setattr("camoufox_pm.core.browser_install.managed_executable", lambda: managed)
    monkeypatch.setattr("camoufox_pm.core.fingerprint_store.resolve", lambda *_: {})
    monkeypatch.setattr(
        manager.browser_sessions, "launch", AsyncMock(return_value=SimpleNamespace(process_id=123))
    )
    if override == "environment":
        monkeypatch.setenv("CAMOUFOX_EXECUTABLE_PATH", "/alternate")
        result = await manager.launch_browser(profile.id)
        assert result["camoufox_options"]["options"]["executable_path"] == str(managed)
    else:
        value = {"executable_path": "/alternate"} if override == "from_options" else "/alternate"
        with pytest.raises(BrowserLaunchError, match="managed browser"):
            await manager.launch_browser(profile.id, **{override: value})


@pytest.mark.parametrize("operation", ["refresh", "reconcile"])
async def test_synchronized_fingerprint_updates_use_managed_browser(
    synchronized, tmp_path, monkeypatch, operation
):
    from camoufox_pm.core import browser_install, fingerprint_store

    manager, profile, _ = synchronized
    local = tmp_path / "local" / "camoufox.exe"
    managed = tmp_path / "managed" / "camoufox.exe"
    monkeypatch.setattr(browser_install, "selected_browser", lambda: str(local))
    monkeypatch.setattr(browser_install, "managed_executable", lambda: managed)
    monkeypatch.setenv("CAMOUFOX_EXECUTABLE_PATH", str(local))
    profile.browser_settings.os = "linux"
    profile.fingerprint = {
        "navigator.platform": "Win32",
        "navigator.userAgent": "Mozilla/5.0 (Windows NT 10.0; rv:157.0) Gecko/20100101 Firefox/157.0",
    }
    await manager.storage.update_profile(profile, expected_row_version=profile.row_version)

    def resolve(options):
        version = "159.0" if options.get("executable_path") == str(managed) else "158.0"
        return {
            "navigator.platform": "Linux x86_64",
            "navigator.userAgent": f"Mozilla/5.0 (X11; Linux x86_64; rv:{version}) Gecko/20100101 Firefox/{version}",
        }

    monkeypatch.setattr(fingerprint_store, "resolve", resolve)
    if operation == "refresh":
        updated = await manager.refresh_browser_version(profile.id)
    else:
        updated = await manager.reconcile_os(profile.id, keep_machine=False)

    assert fingerprint_store.browser_major(updated.fingerprint) == 159
