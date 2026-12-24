"""Closed-profile recovery archives, never a copy/replacement of a live SQLite DB.

Each archive carries a profile record, pinned identity, decrypted proxy credentials
and browser data (without disposable caches). Import re-encrypts credentials with
the current installation key; recovery does not require the old key. Users, login
sessions, schedules and application settings are outside this per-profile scope.
Trash has no automatic expiry. Routine retention is independent of the newest two
before-update checkpoints per profile. Restore always creates a fresh profile.
"""

import asyncio
import json
import os
import uuid
import zipfile
import zlib
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

from loguru import logger

from . import profile_archive
from .leases import ProfileLocked, lease_expired, make_lease_holder
from .models import Profile
from .operation_diagnostics import OperationDiagnostic, operation_diagnostic
from .profile_operations import profile_data_path, profile_operation, run_file_operation

_INVALID_ARCHIVE = (zipfile.BadZipFile, zlib.error, EOFError)


class ProfileBackupManager:
    def __init__(self, manager, retention: int = 7, interval_hours: int = 24):
        self.manager = manager
        self.directory = manager.data_dir / "backups"
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.retention = max(1, retention)
        self.interval_hours = max(1, interval_hours)

    @asynccontextmanager
    async def _exclusive(self):
        """Serialize archive creation/pruning/restoration/deletion across app processes."""
        storage = self.manager.storage
        holder = make_lease_holder()
        if not await storage.acquire_recovery_lock(holder, 300):
            raise ProfileLocked("backups")

        async def renew():
            while True:
                await asyncio.sleep(30)
                if not await storage.acquire_recovery_lock(holder, 300):
                    raise ProfileLocked("backups")

        heartbeat = asyncio.create_task(renew())
        try:
            yield
            if heartbeat.done():
                heartbeat.result()
        finally:
            heartbeat.cancel()
            try:
                # Gather consumes the heartbeat's cancellation while preserving
                # cancellation of this outer operation during its cleanup.
                await asyncio.gather(heartbeat, return_exceptions=True)
            finally:
                await storage.release_recovery_lock(holder)

    @staticmethod
    def _validate_id(backup_id: str) -> None:
        try:
            if uuid.UUID(backup_id).hex != backup_id:
                raise ValueError
        except (ValueError, AttributeError, TypeError):
            raise ValueError("Invalid backup ID") from None

    def _read_metadata(self, path: Path) -> dict:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 64 * 1024:
            raise ValueError("Invalid backup metadata path")
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or record.get("id") != path.stem:
            raise ValueError("Invalid backup metadata")
        self._validate_id(record["id"])
        # A legacy point owns its same-named ZIP.
        record.setdefault("archive_id", record["id"])
        self._validate_id(record["archive_id"])
        return record

    def _available_records(self) -> list[dict]:
        records = []
        archive_sizes: dict[str, int] = {}
        for path in self.directory.glob("*.json"):
            try:
                record = self._read_metadata(path)
                datetime.fromisoformat(record["created_at"])
                if not all(
                    isinstance(record[key], str) for key in ("profile_id", "profile_name", "reason")
                ):
                    raise ValueError("Invalid backup metadata")
                archive_id = record["archive_id"]
                if archive_id not in archive_sizes:
                    archive = self._archive_path(archive_id)
                    if not archive.is_file():
                        continue
                    archive_sizes[archive_id] = archive.stat().st_size
                record["size_bytes"] = archive_sizes[archive_id]
                records.append(record)
            except (ValueError, KeyError, TypeError, OSError):
                logger.warning(f"Unreadable backup metadata: {path.name}")
        return sorted(records, key=lambda item: item["created_at"], reverse=True)

    @staticmethod
    def _backup_info(record: dict) -> dict:
        keys = ("id", "profile_id", "profile_name", "created_at", "reason", "size_bytes")
        return {key: record[key] for key in keys}

    def list_backups(self) -> list[dict]:
        return [self._backup_info(record) for record in self._available_records()]

    def _archive_path(self, backup_id: str) -> Path:
        self._validate_id(backup_id)
        archive = self.directory / f"{backup_id}.zip"
        if archive.is_symlink() or archive.resolve().parent != self.directory.resolve():
            raise ValueError("Invalid backup path")
        return archive

    def _discard_interrupted_writes(self) -> None:
        # An interrupted publication can leave staging files behind. The pending
        # metadata is written before the ZIP is renamed, so it also identifies any
        # unpublished ZIP. Shared ZIPs have a different ID from the pending point.
        for pattern in ("*.pending", "*.partial"):
            for path in self.directory.glob(pattern):
                try:
                    self._validate_id(path.stem)
                    if path.is_symlink() or not path.is_file():
                        continue
                    if path.suffix == ".pending":
                        metadata = path.with_suffix(".json")
                        if not metadata.exists() and not self._has_archive_reference(
                            path.stem, excluding=metadata
                        ):
                            self._archive_path(path.stem).unlink(missing_ok=True)
                    path.unlink(missing_ok=True)
                except (ValueError, OSError) as exc:
                    logger.warning(f"Could not discard interrupted backup {path.name}: {exc}")

    async def create_backups(
        self,
        profile_ids: list[str] | None = None,
        reason: str = "manual",
        *,
        due_only: bool = False,
    ) -> dict:
        """Return {backups, skipped}; partial batches explicitly name failures.

        before_update includes Trash. No archive is published until its complete
        zip and metadata have been written; failures preserve older checkpoints.
        """
        async with self._exclusive():
            self._discard_interrupted_writes()
            profiles = await self.manager.storage.list_profiles({"include_deleted": True})
            if profile_ids is not None:
                requested = set(profile_ids)
                profiles = [profile for profile in profiles if profile.id in requested]
                missing = requested - {profile.id for profile in profiles}
            else:
                missing = set()
            latest = self.list_backups()
            cutoff = datetime.now() - timedelta(hours=self.interval_hours)
            result = {
                "backups": [],
                "skipped": [
                    {
                        "profile_id": item,
                        "reason": "Profile not found",
                        "diagnostic": OperationDiagnostic(
                            version=1,
                            area="backup",
                            stage="profile_lookup",
                            category="missing_profile",
                            site="core.backups",
                        ).model_dump(mode="json", exclude_none=True),
                    }
                    for item in sorted(missing)
                ],
            }
            for profile in profiles:
                if due_only and any(
                    item["profile_id"] == profile.id
                    and datetime.fromisoformat(item["created_at"]) > cutoff
                    for item in latest
                ):
                    continue
                try:
                    backup = await self._create_one(profile.id, reason)
                    result["backups"].append(backup)
                except (ProfileLocked, ValueError, OSError) as exc:
                    result["skipped"].append(
                        {
                            "profile_id": profile.id,
                            "reason": str(exc),
                            "diagnostic": operation_diagnostic(
                                exc, area="backup", stage="backup_profile"
                            ).model_dump(mode="json", exclude_none=True),
                        }
                    )
            return result

    async def create_due_backups(self) -> dict:
        return await self.create_backups(reason="automatic", due_only=True)

    async def _create_one(self, profile_id: str, reason: str) -> dict:
        async with profile_operation(self.manager, profile_id, include_deleted=True) as profile:
            return await self._write_locked_profile(profile, reason)

    async def create_locked_backup(self, profile, holder: str, reason: str) -> dict:
        """Publish a recovery archive without reacquiring/releasing a caller's lease."""
        lease = await self.manager.storage.get_lease(profile.id)
        if lease is None or lease[0] != holder or lease_expired(lease[1]):
            raise ProfileLocked(profile.id)
        async with self._exclusive():
            self._discard_interrupted_writes()
            return await self._write_locked_profile(profile, reason)

    def _find_archive(self, profile: Profile, data: Path) -> tuple[Path, str] | None:
        candidates = [
            record for record in self._available_records() if record["profile_id"] == profile.id
        ]
        if not candidates:
            return None
        digest = profile_archive.backup_content_digest(profile, data)
        checked = set()
        for record in candidates:
            archive_id = record["archive_id"]
            if archive_id in checked or record.get("content_digest", digest) != digest:
                continue
            checked.add(archive_id)
            try:
                archive = self._archive_path(archive_id)
                if profile_archive.archived_backup_content_digest(archive, profile.id) == digest:
                    return archive, digest
            except (*_INVALID_ARCHIVE, OSError, ValueError, RuntimeError):
                logger.warning(f"Could not verify backup archive {archive_id}")
        return None

    async def _write_locked_profile(self, profile, reason: str) -> dict:
        profile_id = profile.id
        backup_id = uuid.uuid4().hex
        destination = self._archive_path(backup_id)
        temporary = destination.with_suffix(".partial")
        metadata = destination.with_suffix(".json")
        temporary_metadata = metadata.with_suffix(".pending")
        try:
            if (
                profile.proxy
                and profile.proxy.password
                and profile.proxy.password.startswith("enc:")
            ):
                raise ValueError(
                    "Stored proxy credentials could not be decrypted. Restore the original "
                    "secret.key or CPM_SECRET_KEY before creating a recoverable backup."
                )
            data = profile_data_path(self.manager, profile)
            if not data.is_dir():
                raise ValueError("Profile data directory is missing; backup was not created")
            match = await run_file_operation(self._find_archive, profile, data)
            if match is None:
                await run_file_operation(
                    profile_archive.export_profile, profile, data, temporary, strict=True
                )
                temporary.chmod(0o600)
                # Fingerprint what was actually written if the files changed
                # between scanning and export.
                try:
                    digest = await run_file_operation(
                        profile_archive.archived_backup_content_digest, temporary, profile_id
                    )
                except (*_INVALID_ARCHIVE, RuntimeError) as exc:
                    raise ValueError("New backup archive could not be verified") from exc
                archive, archive_id = temporary, backup_id
            else:
                archive, digest = match
                archive_id = archive.stem
            record = {
                "id": backup_id,
                "archive_id": archive_id,
                "profile_id": profile.id,
                "profile_name": profile.name,
                "created_at": datetime.now().isoformat(),
                "reason": reason,
                "size_bytes": archive.stat().st_size,
                "content_digest": digest,
            }
            await run_file_operation(self._publish_point, record, metadata, temporary)
            await run_file_operation(self._prune, profile_id)
            return self._backup_info(record)
        except BaseException:
            if not metadata.exists():
                destination.unlink(missing_ok=True)
            temporary.unlink(missing_ok=True)
            temporary_metadata.unlink(missing_ok=True)
            raise

    def _sync_directory(self) -> None:
        if os.name != "nt":
            descriptor = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

    def _publish_point(self, record: dict, metadata: Path, temporary: Path) -> None:
        pending = metadata.with_suffix(".pending")
        with pending.open("x", encoding="utf-8") as handle:
            pending.chmod(0o600)
            json.dump(record, handle)
            handle.flush()
            os.fsync(handle.fileno())
        if record["archive_id"] == record["id"]:
            with temporary.open("rb+") as handle:
                os.fsync(handle.fileno())
            temporary.replace(temporary.with_suffix(".zip"))
            # Persist the payload and journal entry before publishing the point.
            self._sync_directory()
        pending.replace(metadata)
        self._sync_directory()

    def _prune(self, profile_id: str):
        items = [item for item in self._available_records() if item["profile_id"] == profile_id]
        routine = [item for item in items if item["reason"] != "before_update"]
        checkpoints = [item for item in items if item["reason"] == "before_update"]
        for item in routine[self.retention :] + checkpoints[2:]:
            try:
                self._delete_point(item["id"])
            except (ValueError, OSError) as exc:
                logger.warning(f"Could not prune backup {item['id']}: {exc}")

    def _has_archive_reference(self, archive_id: str, *, excluding: Path) -> bool:
        for path in self.directory.glob("*.json"):
            if path == excluding:
                continue
            try:
                if self._read_metadata(path)["archive_id"] == archive_id:
                    return True
            except (FileNotFoundError, ValueError):
                continue
        return False

    def _delete_point(self, backup_id: str) -> None:
        self._validate_id(backup_id)
        metadata = self.directory / f"{backup_id}.json"
        if metadata.is_symlink() or (metadata.exists() and not metadata.is_file()):
            raise ValueError("Invalid backup path")
        try:
            archive_id = self._read_metadata(metadata)["archive_id"]
        except (FileNotFoundError, ValueError):
            # A damaged legacy sidecar or an orphan ZIP may still be deleted by ID.
            archive_id = backup_id
        archive = self._archive_path(archive_id)
        if archive.exists() and not archive.is_file():
            raise ValueError("Invalid backup path")
        shared = self._has_archive_reference(archive_id, excluding=metadata)
        if not metadata.exists() and (shared or not archive.exists()):
            raise FileNotFoundError("Backup not found")
        if not shared:
            # Keep the last metadata until unlink succeeds, so a failed deletion
            # can be retried even when the point and the ZIP have different IDs.
            archive.unlink(missing_ok=True)
        metadata.unlink(missing_ok=True)
        self._sync_directory()

    async def delete_backup(self, backup_id: str) -> None:
        async with self._exclusive():
            await run_file_operation(self._delete_point, backup_id)

    async def restore_backup(self, backup_id: str, name: str | None = None):
        async with self._exclusive():
            self._validate_id(backup_id)
            point = next(
                (item for item in self._available_records() if item["id"] == backup_id), None
            )
            if point is None:
                raise FileNotFoundError("Backup not found")
            archive = self._archive_path(point["archive_id"])
            try:
                return await self.manager.import_profile(archive, name=name)
            except _INVALID_ARCHIVE as exc:
                raise ValueError("Backup archive is damaged") from exc
