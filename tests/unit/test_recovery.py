"""Recovery must preserve existing identities and refuse live browser data."""

import asyncio
import json
import os
import random
import threading
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from camoufox_pm.core import profile_archive
from camoufox_pm.core.backups import ProfileBackupManager
from camoufox_pm.core.cleanup import ProfileCleanupManager
from camoufox_pm.core.database import StorageManager
from camoufox_pm.core.leases import ProfileLocked
from camoufox_pm.core.models import BrowserExitRecord, Schedule, ScheduleAction, ScheduleKind
from camoufox_pm.core.profile_manager import ProfileManager
from camoufox_pm.core.profile_operations import profile_operation
from camoufox_pm.core.scheduler import TaskScheduler


async def seeded(manager):
    profile = await manager.create_profile(
        "account",
        generate_fingerprint=False,
        proxy_config={
            "type": "http",
            "server": "localhost:8080",
            "username": "fixture-user",
            "password": "secret",
        },
    )
    path = Path(profile.storage_path)
    (path / "cookies.sqlite").write_bytes(b"identity")
    profile.fingerprint = {"screen.width": 1920}
    await manager.storage.save_profile(profile)
    return profile, path


@pytest.mark.asyncio
async def test_trash_is_hidden_but_retains_data_and_pauses_schedules(profile_manager):
    profile, path = await seeded(profile_manager)
    schedule = Schedule(
        profile_id=profile.id,
        action=ScheduleAction.LAUNCH,
        kind=ScheduleKind.INTERVAL,
        interval_minutes=5,
    )
    await profile_manager.storage.save_schedule(schedule)
    assert await profile_manager.delete_profile(profile.id)
    assert await profile_manager.list_profiles() == []
    assert await profile_manager.storage.count_profiles() == 0
    assert await profile_manager.storage.get_profile(profile.id) is None
    assert (path / "cookies.sqlite").read_bytes() == b"identity"
    assert not (await profile_manager.storage.get_schedule(schedule.id)).enabled
    scheduler = TaskScheduler(profile_manager.storage, profile_manager)
    profile_manager.launch_browser = AsyncMock()
    await scheduler.run_now(schedule)
    profile_manager.launch_browser.assert_not_called()
    restored = await profile_manager.restore_trashed_profile(profile.id)
    assert restored.id == profile.id and restored.deleted_at is None
    assert not (await profile_manager.storage.get_schedule(schedule.id)).enabled


@pytest.mark.asyncio
async def test_trash_survives_cleanup_even_with_a_stale_orphan_list(profile_manager):
    profile, path = await seeded(profile_manager)
    await profile_manager.delete_profile(profile.id)
    cleanup = ProfileCleanupManager(
        str(profile_manager.data_dir), str(profile_manager.storage.db.db_path)
    )
    await cleanup.initialize()
    try:
        assert await cleanup.find_orphaned_profile_directories() == []
        assert (
            await cleanup.cleanup_orphaned_directories(
                [{"path": path, "profile_id": profile.id, "size_mb": 0}], confirm=False
            )
            == 0
        )
        assert path.exists()
    finally:
        await cleanup.close()


@pytest.mark.asyncio
async def test_permanent_delete_requires_trash_and_rejects_remote_lease(profile_manager):
    profile, path = await seeded(profile_manager)
    assert not await profile_manager.permanently_delete_profile(profile.id)
    await profile_manager.delete_profile(profile.id)
    assert await profile_manager.storage.acquire_lease(
        profile.id, "other", 300, include_deleted=True
    )
    with pytest.raises(ProfileLocked):
        await profile_manager.permanently_delete_profile(profile.id)
    assert path.exists()
    await profile_manager.storage.release_lease(profile.id, "other")
    assert await profile_manager.permanently_delete_profile(profile.id)
    assert not path.exists()
    assert await profile_manager.storage.get_profile(profile.id, include_deleted=True) is None


@pytest.mark.asyncio
async def test_leased_profile_cannot_be_deleted_cloned_exported_or_backed_up(profile_manager):
    profile, path = await seeded(profile_manager)
    await profile_manager.storage.acquire_lease(profile.id, "remote", 300)
    with pytest.raises(ProfileLocked):
        await profile_manager.delete_profile(profile.id)
    with pytest.raises(ProfileLocked):
        await profile_manager.clone_profile(profile.id, "clone")
    with pytest.raises(ProfileLocked):
        await profile_manager.export_profile(profile.id, profile_manager.data_dir / "export.zip")
    result = await ProfileBackupManager(profile_manager).create_backups()
    assert not result["backups"] and result["skipped"][0]["profile_id"] == profile.id
    assert path.exists()


@pytest.mark.asyncio
async def test_operation_lock_blocks_other_instance_launch_and_releases(profile_manager):
    profile, _ = await seeded(profile_manager)
    other = StorageManager(str(profile_manager.storage.db.db_path))
    await other.initialize()
    try:
        async with profile_operation(profile_manager, profile.id):
            assert not await other.acquire_lease(profile.id, "another-instance", 300)
        assert await other.acquire_lease(profile.id, "another-instance", 300)
    finally:
        await other.close()


@pytest.mark.asyncio
async def test_backup_restore_creates_new_identity_and_survives_source_deletion(profile_manager):
    profile, path = await seeded(profile_manager)
    profile.last_used = datetime(2026, 12, 1, 13, 30)
    await profile_manager.storage.save_profile(profile)
    await profile_manager.storage.set_last_browser_exit(
        profile.id,
        BrowserExitRecord(
            ip="192.0.2.1",
            measured_at=profile.last_used,
            proxy_revision=profile.proxy_revision,
        ),
    )
    backups = ProfileBackupManager(profile_manager)
    result = await backups.create_backups()
    backup = result["backups"][0]
    assert backup["size_bytes"] > 0
    (path / "cookies.sqlite").write_bytes(b"newer")
    restored = await backups.restore_backup(backup["id"], name="Recovered account")
    assert restored.id != profile.id and restored.name == "Recovered account"
    assert restored.fingerprint == profile.fingerprint
    assert restored.last_used == profile.last_used
    assert restored.last_browser_exit is None
    assert restored.proxy.password == "secret"
    assert Path(restored.storage_path, "cookies.sqlite").read_bytes() == b"identity"
    assert (path / "cookies.sqlite").read_bytes() == b"newer"
    await profile_manager.delete_profile(profile.id)
    await profile_manager.permanently_delete_profile(profile.id)
    again = await backups.restore_backup(backup["id"])
    assert Path(again.storage_path, "cookies.sqlite").read_bytes() == b"identity"


@pytest.mark.asyncio
async def test_retention_keeps_update_checkpoints_separate_and_backs_up_trash(profile_manager):
    profile, _ = await seeded(profile_manager)
    backups = ProfileBackupManager(profile_manager, retention=1)
    for _ in range(3):
        await backups.create_backups(reason="before_update")
    for _ in range(2):
        await backups.create_backups()
    assert sorted(item["reason"] for item in backups.list_backups()) == [
        "before_update",
        "before_update",
        "manual",
    ]
    assert len(list(backups.directory.glob("*.zip"))) == 1
    assert (await backups.create_due_backups()) == {"backups": [], "skipped": []}
    await profile_manager.delete_profile(profile.id)
    result = await backups.create_backups(reason="before_update")
    assert result["backups"][0]["profile_id"] == profile.id
    restored = await backups.restore_backup(result["backups"][0]["id"])
    assert restored.deleted_at is None


async def test_identical_backups_only_write_one_archive(profile_manager, monkeypatch):
    profile, path = await seeded(profile_manager)
    # Include nested extension data in the measurement and in the content comparison.
    extension = path / "browser-extension-data" / "example" / "state.bin"
    extension.parent.mkdir(parents=True)
    extension.write_bytes(random.Random(0).randbytes(256 * 1024))
    backups = ProfileBackupManager(profile_manager)
    first = (await backups.create_backups([profile.id]))["backups"][0]
    archive = backups.directory / f"{first['id']}.zip"
    original_stat = archive.stat()

    def unexpected_export(*args, **kwargs):
        pytest.fail("An unchanged backup attempted to write a ZIP")

    with monkeypatch.context() as patch:
        patch.setattr(profile_archive, "export_profile", unexpected_export)
        # A save and a touch change bookkeeping and mtime while preserving restored content.
        await profile_manager.storage.save_profile(profile)
        os.utime(extension, None)
        for reason in ("manual", "before_update", "before_cookie_replace", "manual"):
            result = await backups.create_backups([profile.id], reason=reason)
            assert not result["skipped"] and result["backups"][0]["reason"] == reason

    points = backups.list_backups()
    assert len({point["id"] for point in points}) == 5
    assert len({point["created_at"] for point in points}) == 5
    assert list(backups.directory.glob("*.zip")) == [archive]
    after = archive.stat()
    assert (after.st_ino, after.st_mtime_ns, after.st_size) == (
        original_stat.st_ino,
        original_stat.st_mtime_ns,
        original_stat.st_size,
    )
    sizes = [item.stat() for item in backups.directory.iterdir()]
    print(
        f"Backup disk usage: {len(points)} points, 1 ZIP, {after.st_size} ZIP bytes, "
        f"{getattr(after, 'st_blocks', 0) * 512} allocated ZIP bytes, "
        f"{sum(item.st_size for item in sizes)} bytes including metadata, "
        f"{sum(getattr(item, 'st_blocks', 0) * 512 for item in sizes)} allocated in total"
    )

    original = extension.read_bytes()
    timestamps = extension.stat()
    extension.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    os.utime(extension, ns=(timestamps.st_atime_ns, timestamps.st_mtime_ns))
    result = await backups.create_backups([profile.id])
    assert not result["skipped"]
    assert len(list(backups.directory.glob("*.zip"))) == 2
    older = await backups.restore_backup(first["id"])
    newer = await backups.restore_backup(result["backups"][0]["id"])
    relative = extension.relative_to(path)
    assert Path(older.storage_path, relative).read_bytes() == original
    assert Path(newer.storage_path, relative).read_bytes() == extension.read_bytes()

    profile.notes = "changed settings"
    await profile_manager.storage.save_profile(profile)
    changed = (await backups.create_backups([profile.id]))["backups"][0]
    assert len(list(backups.directory.glob("*.zip"))) == 3
    assert (await backups.restore_backup(changed["id"])).notes == "changed settings"


async def test_legacy_backup_can_be_restored_and_shared(profile_manager, monkeypatch):
    profile, path = await seeded(profile_manager)
    backups = ProfileBackupManager(profile_manager)
    backup_id = uuid.uuid4().hex
    archive = backups.directory / f"{backup_id}.zip"
    profile_archive.export_profile(profile, path, archive, strict=True)
    metadata = {
        "id": backup_id,
        "profile_id": profile.id,
        "profile_name": profile.name,
        "created_at": "2025-01-01T00:00:00",
        "reason": "manual",
        "size_bytes": archive.stat().st_size,
    }
    archive.with_suffix(".json").write_text(json.dumps(metadata), encoding="utf-8")
    restored = await backups.restore_backup(backup_id)
    assert Path(restored.storage_path, "cookies.sqlite").read_bytes() == b"identity"
    assert restored.proxy == profile.proxy

    def unexpected_export(*args, **kwargs):
        pytest.fail("The legacy archive should be reused")

    monkeypatch.setattr(profile_archive, "export_profile", unexpected_export)
    point = (await backups.create_backups([profile.id], reason="before_update"))["backups"][0]
    await backups.delete_backup(backup_id)
    restored = await ProfileBackupManager(profile_manager).restore_backup(point["id"])
    assert Path(restored.storage_path, "cookies.sqlite").read_bytes() == b"identity"
    assert list(backups.directory.glob("*.zip")) == [archive]


@pytest.mark.parametrize("damage", ["missing", "bad_crc", "bad_zip"])
async def test_backup_does_not_reuse_invalid_archive(profile_manager, damage):
    profile, _ = await seeded(profile_manager)
    backups = ProfileBackupManager(profile_manager)
    first = (await backups.create_backups())["backups"][0]
    old = backups.directory / f"{first['id']}.zip"
    if damage == "missing":
        old.unlink()
    elif damage == "bad_zip":
        old.write_bytes(b"partial ZIP")
    else:
        # Preserve readable headers and settings, then corrupt a member's payload.
        with zipfile.ZipFile(old) as archive:
            members = {member: archive.read(member) for member in archive.namelist()}
        with zipfile.ZipFile(old, "w", zipfile.ZIP_STORED) as archive:
            for name, payload in members.items():
                archive.writestr(name, payload)
        old.write_bytes(old.read_bytes().replace(b"identity", b"identitY"))
        with zipfile.ZipFile(old) as archive:
            assert archive.testzip() == "data/cookies.sqlite"

    result = await backups.create_backups()
    assert not result["skipped"]
    second = result["backups"][0]
    assert (backups.directory / f"{second['id']}.zip").is_file()
    restored = await backups.restore_backup(second["id"])
    assert Path(restored.storage_path, "cookies.sqlite").read_bytes() == b"identity"
    error = FileNotFoundError if damage == "missing" else ValueError
    with pytest.raises(error):
        await backups.restore_backup(first["id"])
    await backups.delete_backup(first["id"])
    assert [point["id"] for point in backups.list_backups()] == [second["id"]]


async def test_interrupted_publish_discarded_on_next_write(profile_manager):
    await seeded(profile_manager)
    backups = ProfileBackupManager(profile_manager)
    first = (await backups.create_backups())["backups"][0]
    archive = backups.directory / f"{first['id']}.zip"
    interrupted = backups.directory / uuid.uuid4().hex
    interrupted.with_suffix(".pending").write_text("{}", encoding="utf-8")
    interrupted.with_suffix(".zip").write_bytes(b"unpublished ZIP")
    partial = (backups.directory / uuid.uuid4().hex).with_suffix(".partial")
    partial.write_bytes(b"incomplete ZIP")

    assert backups.list_backups() == [first]
    result = await backups.create_backups(reason="before_update")
    assert not result["skipped"]
    assert list(backups.directory.glob("*.zip")) == [archive]
    assert not interrupted.with_suffix(".pending").exists()
    assert not partial.exists()


async def test_failed_point_publish_preserves_shared_archive(profile_manager, monkeypatch):
    profile, path = await seeded(profile_manager)
    backups = ProfileBackupManager(profile_manager)
    first = (await backups.create_backups())["backups"][0]
    archive = backups.directory / f"{first['id']}.zip"
    replace = Path.replace

    def fail_publish(source, destination):
        if source.suffix == ".pending":
            raise OSError("could not publish backup metadata")
        return replace(source, destination)

    monkeypatch.setattr(Path, "replace", fail_publish)
    for data in (b"identity", b"changed"):
        (path / "cookies.sqlite").write_bytes(data)
        result = await backups.create_backups([profile.id])
        assert not result["backups"] and result["skipped"]
        assert backups.list_backups() == [first]
        assert set(backups.directory.iterdir()) == {archive, archive.with_suffix(".json")}

    restored = await backups.restore_backup(first["id"])
    assert Path(restored.storage_path, "cookies.sqlite").read_bytes() == b"identity"


async def test_backup_creation_serializes_across_instances(profile_manager, monkeypatch):
    profile, _ = await seeded(profile_manager)
    backups = ProfileBackupManager(profile_manager)
    storage = StorageManager(str(profile_manager.storage.db.db_path))
    await storage.initialize()
    other = ProfileBackupManager(ProfileManager(storage, str(profile_manager.data_dir)))
    entered, finish = asyncio.Event(), asyncio.Event()
    write_locked = backups._write_locked_profile

    async def hold(*args):
        entered.set()
        await finish.wait()
        return await write_locked(*args)

    monkeypatch.setattr(backups, "_write_locked_profile", hold)
    task = asyncio.create_task(backups.create_backups([profile.id]))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        with pytest.raises(ProfileLocked):
            await other.create_backups([profile.id])
        finish.set()
        first = await asyncio.wait_for(task, timeout=5)
        second = await other.create_backups([profile.id], reason="before_update")
        assert not first["skipped"] and not second["skipped"]
        assert len(other.list_backups()) == 2
        assert len(list(other.directory.glob("*.zip"))) == 1
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)
        await storage.close()


@pytest.mark.asyncio
async def test_failed_archive_does_not_publish_partial_backup(profile_manager, monkeypatch):
    profile, _ = await seeded(profile_manager)
    backups = ProfileBackupManager(profile_manager)

    def broken(profile, data, destination, **kwargs):
        destination.write_bytes(b"incomplete")
        raise OSError("disk full")

    monkeypatch.setattr(profile_archive, "export_profile", broken)
    result = await backups.create_backups()
    assert result["skipped"] and backups.list_backups() == []
    assert list(backups.directory.iterdir()) == []
    assert (await profile_manager.storage.get_lease(profile.id))[0] is None


@pytest.mark.asyncio
async def test_backup_paths_and_symbolic_links_cannot_escape_storage(profile_manager, tmp_path):
    profile, path = await seeded(profile_manager)
    backups = ProfileBackupManager(profile_manager)
    with pytest.raises(ValueError):
        await backups.restore_backup("../../some-file")
    secret = tmp_path / "outside"
    secret.write_text("private")
    (path / "secret").symlink_to(secret)
    result = await backups.create_backups()
    assert result["skipped"] and backups.list_backups() == []
    assert secret.read_text() == "private"


@pytest.mark.asyncio
async def test_backup_delete_preserves_profiles_and_serializes_with_restore(profile_manager):
    profile, path = await seeded(profile_manager)
    backups = ProfileBackupManager(profile_manager)
    first = (await backups.create_backups())["backups"][0]
    second = (await backups.create_backups())["backups"][0]
    archive = backups.directory / f"{first['id']}.zip"
    async with backups._exclusive():
        with pytest.raises(ProfileLocked):
            await ProfileBackupManager(profile_manager).delete_backup(first["id"])
    assert len(backups.list_backups()) == 2
    await backups.delete_backup(first["id"])
    assert archive.is_file()
    assert not (backups.directory / f"{first['id']}.json").exists()
    assert [item["id"] for item in backups.list_backups()] == [second["id"]]
    restored = await backups.restore_backup(second["id"])
    assert Path(restored.storage_path, "cookies.sqlite").read_bytes() == b"identity"
    assert (path / "cookies.sqlite").read_bytes() == b"identity"
    assert await profile_manager.storage.get_profile(profile.id) is not None
    with pytest.raises(FileNotFoundError):
        await backups.delete_backup(first["id"])
    await backups.delete_backup(second["id"])
    assert not archive.exists() and backups.list_backups() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [".zip", ".json"])
async def test_backup_delete_rejects_traversal_and_symlinks(profile_manager, tmp_path, suffix):
    await seeded(profile_manager)
    backups = ProfileBackupManager(profile_manager)
    backup_id = (await backups.create_backups())["backups"][0]["id"]
    with pytest.raises(ValueError):
        await backups.delete_backup("../outside")
    outside = tmp_path / "outside"
    outside.write_bytes(b"private")
    link = backups.directory / (backup_id + suffix)
    link.unlink()
    link.symlink_to(outside)
    with pytest.raises(ValueError):
        await backups.delete_backup(backup_id)
    assert outside.read_bytes() == b"private"
    assert link.is_symlink()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancellations", [1, 3])
async def test_cancelled_backup_keeps_lease_until_io_finishes(
    profile_manager, monkeypatch, cancellations
):
    profile, _ = await seeded(profile_manager)
    backups = ProfileBackupManager(profile_manager)
    started, finish = threading.Event(), threading.Event()
    original = profile_archive.export_profile

    def slow(*args, **kwargs):
        started.set()
        assert finish.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(profile_archive, "export_profile", slow)
    task = asyncio.create_task(backups.create_backups())
    while not started.is_set():
        await asyncio.sleep(0.005)
    for _ in range(cancellations):
        task.cancel()
        await asyncio.sleep(0.01)
        assert not await profile_manager.storage.acquire_lease(profile.id, "racing-launch", 300)
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await profile_manager.storage.get_lease(profile.id))[0] is None
    assert list(backups.directory.iterdir()) == []


@pytest.mark.asyncio
async def test_legacy_relative_profile_path_survives_changed_working_directory(
    profile_manager, monkeypatch, tmp_path
):
    profile, path = await seeded(profile_manager)
    profile.storage_path = f"data/profiles/profile_{profile.id}"
    await profile_manager.storage.save_profile(profile)
    new_cwd = tmp_path / "desktop-shortcut-working-directory"
    new_cwd.mkdir()
    monkeypatch.chdir(new_cwd)
    loaded = await profile_manager.get_profile(profile.id)
    assert Path(loaded.storage_path) == path.resolve()
    backups = ProfileBackupManager(profile_manager)
    result = await backups.create_backups()
    assert result["skipped"] == []
    fresh = await backups.restore_backup(result["backups"][0]["id"])
    assert Path(fresh.storage_path, "cookies.sqlite").read_bytes() == b"identity"
    await profile_manager.delete_profile(profile.id)
    assert await profile_manager.permanently_delete_profile(profile.id)
    assert not path.exists()


@pytest.mark.asyncio
async def test_backup_refuses_unreadable_credentials_and_keeps_previous_checkpoint(
    profile_manager, monkeypatch
):
    from cryptography.fernet import Fernet

    from camoufox_pm.config import get_settings

    monkeypatch.setenv("CPM_SECRET_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    try:
        profile, _ = await seeded(profile_manager)
        backups = ProfileBackupManager(profile_manager)
        good = (await backups.create_backups())["backups"][0]
        monkeypatch.delenv("CPM_SECRET_KEY")
        get_settings.cache_clear()
        result = await backups.create_backups(reason="before_update")
        assert result["backups"] == []
        assert "could not be decrypted" in result["skipped"][0]["reason"]
        assert [backup["id"] for backup in backups.list_backups()] == [good["id"]]
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_kind", ["password_without_username", "socks4_credentials"])
async def test_legacy_unsupported_proxy_still_exports_backs_up_and_restores(
    profile_manager, tmp_path, legacy_kind
):
    from camoufox_pm.core.models import ProxyType

    profile, path = await seeded(profile_manager)
    # Model loading/storage deliberately stay permissive for pre-existing data;
    # only new explicit configuration and launches enforce authentication policy.
    if legacy_kind == "password_without_username":
        profile.proxy.username = None
    else:
        profile.proxy.type = ProxyType.SOCKS4
    await profile_manager.storage.save_profile(profile)
    exported = await profile_manager.export_profile(profile.id, tmp_path / "legacy.camoufox.zip")
    assert exported.is_file() and exported.stat().st_size > 0
    backups = ProfileBackupManager(profile_manager)
    result = await backups.create_backups([profile.id])
    assert not result["skipped"] and len(result["backups"]) == 1
    restored = await backups.restore_backup(result["backups"][0]["id"])
    assert restored.id != profile.id and restored.proxy == profile.proxy
    assert Path(restored.storage_path, "cookies.sqlite").read_bytes() == b"identity"
    assert (path / "cookies.sqlite").read_bytes() == b"identity"
    with pytest.raises(ValueError):
        restored.to_camoufox_launch_options()
