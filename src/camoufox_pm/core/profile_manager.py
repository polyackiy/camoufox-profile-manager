"""Browser profile manager."""

import asyncio
import shutil
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import TYPE_CHECKING, Any

from loguru import logger

from camoufox_pm.config import get_settings

from . import fingerprint_store, profile_archive, proxy_check
from .action_sync_controller import ActionController
from .browser_install import custom_browser_version
from .browser_session import BrowserLaunchError, BrowserSessionManager
from .database import StaleWriteError, StorageManager
from .extension_library import managed_default_exclusions, resolve_profile_addons
from .fingerprint_generator import FingerprintGenerator
from .leases import ProfileLocked, make_lease_holder
from .models import (
    BrowserExitRecord,
    BrowserSettings,
    Profile,
    ProfileGroup,
    ProfileStatus,
    UsageStats,
    generate_profile_id,
    normalize_tags,
)
from .profile_operations import profile_data_path, profile_operation, run_file_operation
from .sync_guard import guard_profile, sync_mutation, sync_mutation_guard

if TYPE_CHECKING:
    from camoufox_pm.api.principal import Principal

    from .action_sync_service import CaptureLaunch, PreparedActionLeader


class ProfileManager:
    """Manage browser profiles: CRUD, cloning, export/import, groups."""

    def __init__(
        self,
        storage_manager: StorageManager,
        data_dir: str = "data",
        *,
        desktop_downloads: bool = False,
    ):
        self.storage = storage_manager
        self.sync_queue_event = asyncio.Event()
        self.data_dir = Path(data_dir)
        self.profiles_dir = self.data_dir / "profiles"
        self.fingerprint_generator = FingerprintGenerator()

        # Active browser sessions are owned by a dedicated manager, which also
        # renews this process's leases for as long as its browsers are open.
        self.lease_holder = make_lease_holder()
        self.browser_sessions = BrowserSessionManager(
            storage_manager,
            self.lease_holder,
            downloads_dir=get_settings().browser_downloads_dir,
            desktop_downloads=desktop_downloads,
        )
        self.browser_sessions.on_stopped = self._on_browser_stopped
        self.action_controller = ActionController(self)

        self.profiles_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"Initialized ProfileManager with data directory: {self.data_dir}")

    async def initialize(self):
        """Initialize the profile manager and its database."""
        await self.storage.initialize()
        self.browser_sessions.start_heartbeat()
        logger.info("ProfileManager initialized")

    async def create_profile(
        self,
        name: str,
        group: str | None = None,
        browser_settings: dict[str, Any] | BrowserSettings | None = None,
        proxy_config: dict[str, Any] | None = None,
        generate_fingerprint: bool = True,
        notes: str | None = None,
        fingerprint_preset: str | None = None,
        status: ProfileStatus | str | None = None,
        tags: list[str] | None = None,
    ) -> Profile:
        """Create a new profile.

        ``fingerprint_preset`` is an id from :func:`fingerprint_store.list_presets`.
        When given, the profile is pinned to that captured real device instead of
        waiting for its first launch to generate a synthetic one.
        """
        logger.info(f"Creating new profile: {name}")

        # Notes belong to the user; the creation time is already in created_at,
        # so it is not stamped into the field the user types into.
        profile = Profile(name=name, group=group, notes=notes, tags=tags or [])
        if status:
            # Raises for an unknown value rather than falling back to active: a
            # bulk import is where a typo would otherwise reactivate a fleet of
            # profiles their owner had deliberately parked.
            profile.status = ProfileStatus(status)

        # Generate a browser fingerprint if requested
        if generate_fingerprint:
            fingerprint = await self.fingerprint_generator.generate_fingerprint(browser_settings)
            profile.browser_settings = fingerprint

        # Apply user-provided browser settings over the generated fingerprint.
        if browser_settings:
            if isinstance(browser_settings, BrowserSettings):
                profile.browser_settings = browser_settings
            elif isinstance(browser_settings, dict):
                # Rebuild through the model rather than setattr, so values are
                # validated and enums coerced (a raw "webrtc_mode" string would
                # otherwise survive as str and trip serialization). Keys the
                # caller omitted keep their generated value; an explicit null
                # clears one, which is how "geolocation from the proxy IP" works.
                merged = profile.browser_settings.model_dump()
                merged.update(browser_settings)
                profile.browser_settings = BrowserSettings(**merged)

        if profile.browser_settings.executable_path is not None:
            custom_browser_version(profile.browser_settings.executable_path)

        # Configure the proxy if provided
        if proxy_config:
            from .models import ProxyConfig

            profile.proxy = ProxyConfig(**proxy_config)
            profile.proxy.validate_authentication()

        # Building launch options for a preset reads the profile's storage path.
        # Assign the managed path first, so that lookup cannot cache the model's
        # default path relative to the application's working directory.
        profile_dir = profile_data_path(self, profile)
        profile.storage_path = str(profile_dir)

        # Pin a real device now, if one was chosen. Otherwise the first launch
        # pins a generated fingerprint instead.
        if fingerprint_preset:
            preset = fingerprint_store.get_preset(fingerprint_preset)
            if preset is None:
                raise ValueError(f"Unknown fingerprint preset: {fingerprint_preset}")
            # The catalogue can be read without the browser, but pinning a device
            # cannot. Say so instead of quietly creating the profile and letting
            # its first launch generate a different machine than the one chosen.
            if (
                profile.browser_settings.executable_path is None
                and not fingerprint_store.can_resolve()
            ):
                raise ValueError(
                    "The Camoufox browser is required to pin a device preset. "
                    "Run 'camoufox fetch', then create the profile."
                )

            # A preset carries its own OS; keep the profile's setting in step so
            # the two cannot describe different machines.
            preset_os = fingerprint_preset.split(":", 1)[0]
            if preset_os in ("windows", "macos", "linux"):
                profile.browser_settings.os = preset_os

            # The preset *is* the hardware, so generated values must not override
            # it — an explicit hardware_concurrency wins over the preset's own and
            # would give the profile a CPU count the real device never had. Values
            # the caller asked for are still honoured.
            asked_for = set(browser_settings) if isinstance(browser_settings, dict) else set()
            described = fingerprint_store.describe_preset(preset)
            if "hardware_concurrency" not in asked_for:
                profile.browser_settings.hardware_concurrency = None
            if "screen" not in asked_for and described.get("screen"):
                profile.browser_settings.screen = described["screen"]

            profile.fingerprint = fingerprint_store.resolve(
                profile.to_camoufox_launch_options(), preset=preset
            )
            # can_resolve() only rules out a missing browser; resolution can still
            # fail for other reasons. Check the result, not a proxy for it —
            # otherwise the profile is created unpinned and its first launch
            # quietly assigns a generated machine instead of the chosen device.
            if not profile.fingerprint:
                raise ValueError(
                    f"Could not pin the device for preset {fingerprint_preset}. "
                    "The profile was not created; see the server log for the cause."
                )

        # Create the profile data directory
        profile_dir.mkdir(parents=True, exist_ok=True)

        # Save the profile to the database
        await self.storage.save_profile(profile)

        # Log profile creation
        await self.storage.log_usage(
            UsageStats(
                profile_id=profile.id,
                action="create_profile",
                details={"name": name, "group": group},
            )
        )

        logger.info(f"Profile '{name}' created with ID: {profile.id}")
        return profile

    async def get_profile(self, profile_id: str) -> Profile | None:
        """Get a profile by ID."""
        profile = await self.storage.get_profile(profile_id)
        if profile:
            if profile.storage_path and not Path(profile.storage_path).is_absolute():
                try:
                    profile.storage_path = str(profile_data_path(self, profile))
                except ValueError:
                    # Let the record remain editable; file operations and
                    # launches validate and refuse an unsafe directory.
                    pass
            logger.debug(f"Loaded profile: {profile.name} ({profile_id})")
        else:
            logger.warning(f"Profile with ID {profile_id} not found")
        return profile

    @sync_mutation_guard
    async def update_profile(
        self,
        profile_id: str,
        updates: dict[str, Any],
        expected_row_version: int | None = None,
    ) -> Profile | None:
        """Update a profile, refusing to overwrite a save we did not see.

        ``expected_row_version`` is the version the *caller* read — a client
        that loaded an edit form minutes ago passes the version it was shown,
        and a save that landed since makes this raise ``StaleWriteError``
        instead of reverting it. Omitted, the guard falls back to the version
        read here, which still catches two requests interleaving but cannot
        know about the edit the client never saw.
        """
        logger.info(f"Updating profile {profile_id}")

        profile = await self.get_profile(profile_id)
        if not profile:
            return None
        guard = profile.row_version if expected_row_version is None else expected_row_version
        if guard != profile.row_version:
            # Stale before a single field is applied: the client is editing a
            # version of this profile that no longer exists.
            raise StaleWriteError(profile_id, expected_row_version)

        proxy_before = profile.proxy

        # Update profile fields
        for key, value in updates.items():
            # Map proxy_config -> proxy for API compatibility
            if key == "proxy_config":
                key = "proxy"

            if hasattr(profile, key):
                if key == "tags":
                    value = normalize_tags(value if value is not None else [])
                # Coerce status string to enum
                elif key == "status" and isinstance(value, str):
                    value = ProfileStatus(value)
                # Coerce proxy dict to ProxyConfig
                elif key == "proxy" and value is not None:
                    if isinstance(value, dict):
                        from camoufox_pm.core.models import ProxyConfig

                        value = ProxyConfig(**value)
                    value.validate_authentication()
                elif key == "proxy" and value is None:
                    value = None
                # Coerce browser_settings dict to BrowserSettings
                elif key == "browser_settings" and value is not None:
                    if isinstance(value, dict):
                        from camoufox_pm.core.models import BrowserSettings, WebRTCMode

                        # Coerce webrtc_mode string to enum
                        if "webrtc_mode" in value and isinstance(value["webrtc_mode"], str):
                            try:
                                value["webrtc_mode"] = WebRTCMode(value["webrtc_mode"])
                            except ValueError:
                                value["webrtc_mode"] = WebRTCMode.REPLACE
                        check_build = "executable_path" in value
                        value = BrowserSettings(
                            **{**profile.browser_settings.model_dump(), **value}
                        )
                    else:
                        check_build = True
                    if check_build and value.executable_path is not None:
                        custom_browser_version(value.executable_path)
                setattr(profile, key, value)

        # An answer from the proxy that was there says nothing about the one that
        # is there now — including "no proxy at all", which is a different exit
        # address, not the absence of one. Drop it rather than show it as current.
        if "proxy_config" in updates or "proxy" in updates:
            if profile.proxy != proxy_before:
                profile.proxy_check = None

        # Changing the OS of a pinned profile is not refused: the setting is not
        # what a page sees while a pin exists, so nothing breaks, and refusing
        # would block a legitimate edit made on the way to regenerating. But it
        # does leave the profile saying two things, so it is worth a line in the
        # log; the profile response reports it as os_mismatch for the UI.
        if "browser_settings" in updates and profile.fingerprint:
            pinned_os = fingerprint_store.pinned_os(profile.fingerprint)
            if pinned_os and pinned_os != profile.browser_settings.os:
                logger.warning(
                    f"Profile {profile_id} is now set to {profile.browser_settings.os} "
                    f"while its pinned machine is {pinned_os}; the setting has no effect "
                    "until the machine is regenerated"
                )

        profile.updated_at = datetime.now()

        # Version-checked: a save that landed while this edit was being made
        # must surface as a conflict, not quietly replace the other one.
        await self.storage.update_profile(profile, expected_row_version=guard)

        # Log the update
        await self.storage.log_usage(
            UsageStats(
                profile_id=profile_id,
                action="update_profile",
                details={"updated_fields": list(updates.keys())},
            )
        )

        logger.info(f"Profile {profile_id} updated")
        return profile

    async def delete_profile(self, profile_id: str, remove_data: bool = True) -> bool:
        """Move a profile into recoverable trash; legacy remove_data is ignored."""
        if not await self.get_profile(profile_id):
            return False
        async with profile_operation(self, profile_id) as profile:
            from .sync_guard import require_local_lifecycle

            require_local_lifecycle(self, profile)
            return await self.storage.set_profile_trashed(profile_id, True)

    async def list_trashed_profiles(self) -> list[Profile]:
        return await self.storage.list_profiles({"trashed": True})

    async def restore_trashed_profile(self, profile_id: str) -> Profile | None:
        profile = await self.storage.get_profile(profile_id, include_deleted=True)
        if not profile or not profile.deleted_at:
            return None
        async with profile_operation(self, profile_id, include_deleted=True) as profile:
            from .sync_guard import require_local_lifecycle

            require_local_lifecycle(self, profile)
            await self.storage.set_profile_trashed(profile_id, False)
        # Schedules stay paused until the user deliberately enables them again.
        return await self.get_profile(profile_id)

    async def permanently_delete_profile(self, profile_id: str) -> bool:
        profile = await self.storage.get_profile(profile_id, include_deleted=True)
        if not profile or not profile.deleted_at:
            return False
        async with profile_operation(self, profile_id, include_deleted=True) as profile:
            from .sync_guard import require_local_lifecycle

            require_local_lifecycle(self, profile)
            if not profile.deleted_at:
                return False
            path = profile_data_path(self, profile)
            if path.exists():
                await run_file_operation(shutil.rmtree, path)
            return await self.storage.delete_profile(profile_id)

    async def list_profiles(
        self,
        group: str | None = None,
        status: ProfileStatus | None = None,
        filters: dict[str, Any] | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Profile]:
        """List profiles with optional filtering."""
        # Merge the legacy parameters with the filters dict
        combined_filters = {}
        if group:
            combined_filters["group"] = group
        if status:
            combined_filters["status"] = status
        if filters:
            combined_filters.update(filters)

        profiles = await self.storage.list_profiles(combined_filters, limit, offset)
        logger.debug(f"Loaded {len(profiles)} profiles")
        return profiles

    async def bulk_update_tags(
        self, profiles: list[dict], add: list[str], remove: list[str]
    ) -> dict:
        add, remove = normalize_tags(add), normalize_tags(remove)
        result: dict[str, list] = {"updated": [], "skipped": []}
        seen: set[str] = set()
        for target in profiles:
            profile_id = target["id"]
            if profile_id in seen:
                continue
            seen.add(profile_id)
            async with sync_mutation(self, profile_id):
                profile = await self.get_profile(profile_id)
                if profile is None:
                    result["skipped"].append(
                        {"id": profile_id, "reason": "Profile not found or in Trash"}
                    )
                    continue
                try:
                    tags = normalize_tags([tag for tag in profile.tags if tag not in remove] + add)
                    updated = await self.storage.db.set_profile_tags(
                        profile_id, tags, target["row_version"]
                    )
                    result["updated"].append(updated)
                except StaleWriteError:
                    result["skipped"].append(
                        {"id": profile_id, "reason": "Profile changed; reload before editing tags"}
                    )
                except ValueError as exc:
                    result["skipped"].append({"id": profile_id, "reason": str(exc)})
        return result

    async def clone_profile(
        self, source_id: str, new_name: str, regenerate_fingerprint: bool = True
    ) -> Profile | None:
        if not await self.get_profile(source_id):
            return None
        async with profile_operation(self, source_id):
            return await self._clone_profile_unlocked(source_id, new_name, regenerate_fingerprint)

    async def _clone_profile_unlocked(
        self, source_id: str, new_name: str, regenerate_fingerprint: bool = True
    ) -> Profile | None:
        """Clone a profile."""
        logger.info(f"Cloning profile {source_id} -> {new_name}")

        source_profile = await self.get_profile(source_id)
        if not source_profile:
            return None

        # Create a copy of the profile
        profile_data = source_profile.model_dump()
        profile_data.pop("id")  # Drop the ID so a new one is generated
        profile_data["name"] = new_name
        profile_data["created_at"] = datetime.now()
        profile_data["updated_at"] = datetime.now()
        profile_data["last_used"] = None
        profile_data["storage_path"] = None
        # The copy shares the source's proxy, so the answer would still be true —
        # but it would read as "this profile was checked", and it never was.
        profile_data["proxy_check"] = None

        new_profile = Profile(**profile_data)

        # Generate a new fingerprint if requested
        if regenerate_fingerprint:
            fingerprint = await self.fingerprint_generator.generate_fingerprint()
            fingerprint.proxy_auth = new_profile.browser_settings.proxy_auth
            fingerprint.executable_path = new_profile.browser_settings.executable_path
            new_profile.browser_settings = fingerprint
            # And drop the pinned machine, which the copy above brought along.
            # Without this the clone reported the same GPU, screen, core count
            # and noise seeds as its source for the rest of its life: two
            # profiles that are provably one computer. The next launch pins a new
            # one, exactly as it does for a profile that has never run.
            new_profile.fingerprint = None

        # Create the directory for the new profile
        profile_dir = Path(new_profile.get_storage_path(str(self.profiles_dir)))
        profile_dir.mkdir(parents=True, exist_ok=True)

        # Copy the source profile data if it exists
        source_path = profile_data_path(self, source_profile)
        if source_path.exists():
            try:

                def copy_data():
                    if any(path.is_symlink() for path in source_path.rglob("*")):
                        raise ValueError("Cannot clone profile data containing symbolic links")
                    shutil.copytree(source_path, profile_dir, dirs_exist_ok=True)

                await run_file_operation(copy_data)
                logger.debug(f"Copied profile data from {source_path} to {profile_dir}")
            except BaseException:
                shutil.rmtree(profile_dir, ignore_errors=True)
                raise

        # Save the new profile
        await self.storage.save_profile(new_profile)

        # Log the clone
        await self.storage.log_usage(
            UsageStats(
                profile_id=new_profile.id,
                action="clone_profile",
                details={"source_id": source_id, "new_name": new_name},
            )
        )

        logger.info(f"Profile cloned: {new_profile.id}")
        return new_profile

    @sync_mutation_guard
    async def rotate_profile_fingerprint(self, profile_id: str) -> Profile | None:
        """Rotate a profile's fingerprint."""
        logger.info(f"Rotating fingerprint for profile {profile_id}")

        profile = await self.get_profile(profile_id)
        if not profile:
            return None

        # Generate a new fingerprint
        new_fingerprint = await self.fingerprint_generator.generate_fingerprint()
        new_fingerprint.proxy_auth = profile.browser_settings.proxy_auth
        new_fingerprint.executable_path = profile.browser_settings.executable_path
        profile.browser_settings = new_fingerprint
        # Drop the pinned machine too, otherwise the profile would keep the old
        # hardware forever and only its high-level settings would change. The
        # next launch resolves and pins a new one.
        profile.fingerprint = None
        profile.updated_at = datetime.now()

        # Persist the change
        # Version-checked for the same reason an edit is: this reads the row,
        # changes it and writes it back, so a save that lands in between would
        # otherwise be reverted without a word.
        await self.storage.update_profile(profile, expected_row_version=profile.row_version)

        # Log the rotation
        await self.storage.log_usage(
            UsageStats(
                profile_id=profile_id,
                action="rotate_fingerprint",
                details={
                    "new_ua": new_fingerprint.user_agent[:50] + "..."
                    if new_fingerprint.user_agent
                    else None
                },
            )
        )

        logger.info(f"Fingerprint for profile {profile_id} rotated")
        return profile

    async def get_profile_stats(self, profile_id: str) -> dict[str, Any]:
        """Get usage statistics for a profile."""
        profile = await self.get_profile(profile_id)
        if not profile:
            return {}

        stats = await self.storage.get_profile_usage_stats(profile_id)

        # The keys here are the ones ProfileStatsResponse reads. They used to be
        # named differently — total_usage_time against total_duration_minutes,
        # and no last_session or actions at all — so the endpoint fell back to
        # its defaults and reported every profile as never used.
        return {
            "profile_id": profile_id,
            "name": profile.name,
            "status": profile.status,
            "created_at": profile.created_at,
            "last_used": profile.last_used,
            "total_sessions": len([s for s in stats if s.action == "launch_browser"]),
            # Nothing records a duration yet, so this stays 0 until something does.
            "total_duration_minutes": sum(s.duration or 0 for s in stats) // 60,
            "last_session": profile.last_used,
            "success_rate": len([s for s in stats if s.success]) / len(stats) if stats else 0,
            "actions": [
                {
                    "action": s.action,
                    "timestamp": s.timestamp.isoformat(),
                    "success": s.success,
                }
                for s in stats
            ],
        }

    async def bulk_update_profiles(self, profile_ids: list[str], updates: dict[str, Any]) -> int:
        """Update many profiles at once."""
        logger.info(f"Bulk-updating {len(profile_ids)} profiles")

        updated_count = 0
        for profile_id in profile_ids:
            try:
                result = await self.update_profile(profile_id, updates)
                if result:
                    updated_count += 1
            except Exception as e:
                logger.error(f"Failed to update profile {profile_id}: {e}")

        logger.info(f"Updated {updated_count} of {len(profile_ids)} profiles")
        return updated_count

    # Profile group operations

    async def create_group(self, name: str, description: str | None = None) -> dict[str, Any]:
        """Create a new profile group."""
        logger.info(f"Creating new group: {name}")

        group = ProfileGroup(name=name, description=description)

        await self.storage.save_profile_group(group)

        logger.info(f"Group '{name}' created with ID: {group.id}")
        return {
            "id": group.id,
            "name": group.name,
            "description": group.description,
            "created_at": group.created_at,
        }

    async def get_group(self, group_id: str) -> dict[str, Any] | None:
        """Get a group by ID."""
        groups = await self.storage.list_profile_groups()
        group = next((g for g in groups if g.id == group_id), None)
        if not group:
            return None

        # Count the profiles in the group
        profiles = await self.list_profiles(filters={"group": group_id})

        return {
            "id": group.id,
            "name": group.name,
            "description": group.description,
            "profile_count": len(profiles),
            "created_at": group.created_at,
        }

    async def list_groups(self) -> list[dict[str, Any]]:
        """List all groups."""
        groups = await self.storage.list_profile_groups()

        # Include the profile count for each group
        result = []
        for group in groups:
            profiles = await self.list_profiles(filters={"group": group.id})
            result.append(
                {
                    "id": group.id,
                    "name": group.name,
                    "description": group.description,
                    "profile_count": len(profiles),
                    "created_at": group.created_at,
                }
            )

        return result

    async def update_group(self, group_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        """Update a group."""
        logger.info(f"Updating group {group_id}")

        groups = await self.storage.list_profile_groups()
        group = next((g for g in groups if g.id == group_id), None)
        if not group:
            return None

        # Update the group fields
        for key, value in updates.items():
            if hasattr(group, key):
                setattr(group, key, value)

        await self.storage.save_profile_group(group)

        # Count the profiles in the group
        profiles = await self.list_profiles(filters={"group": group_id})

        logger.info(f"Group {group_id} updated")
        return {
            "id": group.id,
            "name": group.name,
            "description": group.description,
            "profile_count": len(profiles),
            "created_at": group.created_at,
        }

    async def delete_group(self, group_id: str) -> bool:
        """Delete a group."""
        logger.info(f"Deleting group {group_id}")

        # Verify the group exists
        groups = await self.storage.list_profile_groups()
        group = next((g for g in groups if g.id == group_id), None)
        if not group:
            return False

        # Ungroup the profiles that belonged to this group
        profiles = await self.list_profiles(filters={"group": group_id})
        for profile in profiles:
            await self.update_profile(profile.id, {"group": None})

        # Delete the group
        success = await self.storage.delete_profile_group(group_id)

        if success:
            logger.info(f"Group {group_id} deleted")
        else:
            logger.error(f"Failed to delete group {group_id}")

        return success

    @staticmethod
    def _fingerprint_launch_options(profile: Profile, synchronized: bool) -> dict[str, Any]:
        from .browser_install import managed_executable

        options = profile.to_camoufox_launch_options(use_default_browser=not synchronized)
        if synchronized:
            executable = managed_executable()
            if executable is None:
                raise ValueError("Synchronized profiles require the managed browser")
            options["executable_path"] = str(executable)
        return options

    async def refresh_browser_version(self, profile_id: str) -> Profile | None:
        """Move a profile's pinned machine onto the installed browser version.

        A pin never ages: a profile kept for months keeps advertising the browser
        it was created with, and a version several releases behind is itself
        unusual. This replaces only the browser-version part of the pin and keeps
        the hardware, which is what a real computer looks like after an update.
        """
        async with sync_mutation(self, profile_id) as synchronized:
            profile = await self.get_profile(profile_id)
            if not profile:
                return None
            if not profile.fingerprint:
                # Nothing pinned yet, so there is nothing to age. The first launch
                # will resolve against the current browser anyway.
                raise ValueError("This profile has no pinned machine yet; launch it once first.")

            # Resolve for the OS the *pin* describes, not the profile's current
            # setting. The two can disagree — someone may have changed the OS dropdown
            # after the machine was pinned — and taking the user agent from the
            # setting would then put, say, a macOS browser on Windows hardware.
            options = self._fingerprint_launch_options(profile, synchronized)
            pinned_os = fingerprint_store.pinned_os(profile.fingerprint)
            if pinned_os:
                options["os"] = pinned_os

            resolved = fingerprint_store.resolve(options)
            if not resolved:
                raise ValueError(
                    "Could not read the installed browser to refresh from. "
                    "Check that Camoufox is installed ('camoufox fetch')."
                )

            before = fingerprint_store.browser_major(profile.fingerprint)
            profile.fingerprint = fingerprint_store.refresh_browser_version(
                profile.fingerprint, resolved
            )
            after = fingerprint_store.browser_major(profile.fingerprint)
            profile.updated_at = datetime.now()
            # Version-checked for the same reason an edit is: this reads the row,
            # changes it and writes it back, so a save that lands in between would
            # otherwise be reverted without a word.
            await self.storage.update_profile(profile, expected_row_version=profile.row_version)

            await self.storage.log_usage(
                UsageStats(
                    profile_id=profile_id,
                    action="refresh_browser_version",
                    details={"from": before, "to": after},
                )
            )
            logger.info(f"Profile {profile_id} browser version refreshed: {before} -> {after}")
            return profile

    async def reconcile_os(self, profile_id: str, keep_machine: bool) -> Profile | None:
        """Put a profile's OS setting and its pinned machine back in agreement.

        The two can drift apart because a pin describes the machine forever while
        the setting is a dropdown: change it after the first launch and nothing
        objects, because the pin is what a page actually sees. There are only two
        honest ways out and they cost very different amounts.

        ``keep_machine`` puts the setting back to the OS the pin describes and
        touches nothing else — the profile is the computer it has always been.
        Otherwise the setting wins and a new machine is pinned for it: new screen,
        GPU, cores, fonts and noise seeds. For a warmed-up account that is a real
        cost, which is why it is never the automatic answer.
        """
        async with sync_mutation(self, profile_id) as synchronized:
            profile = await self.get_profile(profile_id)
            if not profile:
                return None
            if not profile.fingerprint:
                raise ValueError("This profile has no pinned machine yet, so nothing can disagree.")

            pinned_os = fingerprint_store.pinned_os(profile.fingerprint)
            if not pinned_os:
                raise ValueError(
                    "Cannot tell which operating system this profile's machine describes."
                )
            if pinned_os == profile.browser_settings.os:
                # Regenerating hardware is irreversible for an account, so refuse
                # rather than let a stale UI fire this at a profile that agrees.
                raise ValueError(f"This profile is already set to {pinned_os}.")

            was = profile.browser_settings.os
            if keep_machine:
                profile.browser_settings.os = pinned_os
            else:
                options = self._fingerprint_launch_options(profile, synchronized)
                resolved = fingerprint_store.resolve(options)
                if not resolved:
                    raise ValueError(
                        "Could not resolve a machine for this operating system. "
                        "Check that Camoufox is installed ('camoufox fetch')."
                    )
                profile.fingerprint = resolved
                # The stored screen described the machine that has just been replaced.
                width, height = resolved.get("screen.width"), resolved.get("screen.height")
                if width and height:
                    profile.browser_settings.screen = f"{width}x{height}"

            profile.updated_at = datetime.now()
            # Version-checked for the same reason an edit is: this reads the row,
            # changes it and writes it back, so a save that lands in between would
            # otherwise be reverted without a word.
            await self.storage.update_profile(profile, expected_row_version=profile.row_version)
            await self.storage.log_usage(
                UsageStats(
                    profile_id=profile_id,
                    action="reconcile_os",
                    details={
                        "kept": "machine" if keep_machine else "setting",
                        "from": was,
                        "to": profile.browser_settings.os,
                    },
                )
            )
            logger.info(
                f"Profile {profile_id} reconciled to {profile.browser_settings.os} "
                f"by keeping the {'machine' if keep_machine else 'setting'}"
            )
            return profile

    async def clear_geography(self, profile_ids: list[str]) -> dict[str, list[str]]:
        """Drop the stored timezone and coordinates so the proxy supplies both.

        Until recently every new profile was given the timezone and coordinates of
        a randomly chosen region, so an old profile can claim Shanghai and be
        handed a German proxy. Those profiles were deliberately not migrated —
        rewriting a stored fingerprint under a live account is worse than leaving
        it — so this is the offer instead: the same change, made deliberately.

        Clearing the coordinates is the part that matters beyond tidiness. Their
        presence turns Camoufox's IP lookup off, and that lookup is also what
        fills the timezone and the WebRTC address; without them the profile is
        back to deriving all three from where its proxy comes out, exactly as a
        profile created today does.
        """
        cleared: list[str] = []
        unchanged: list[str] = []
        not_found: list[str] = []

        for profile_id in profile_ids:
            async with sync_mutation(self, profile_id):
                profile = await self.get_profile(profile_id)
                if not profile:
                    not_found.append(profile_id)
                    continue
                if not profile.browser_settings.clear_geography():
                    unchanged.append(profile_id)
                    continue
                profile.updated_at = datetime.now()
                # Version-checked for the same reason an edit is: this reads the
                # row, changes it and writes it back, so a save that lands in
                # between would otherwise be reverted without a word.
                await self.storage.update_profile(profile, expected_row_version=profile.row_version)
                await self.storage.log_usage(
                    UsageStats(profile_id=profile_id, action="clear_geography", details={})
                )
                cleared.append(profile_id)

        logger.info(f"Cleared the geography of {len(cleared)} of {len(profile_ids)} profiles")
        return {"cleared": cleared, "unchanged": unchanged, "not_found": not_found}

    # -- Portability --------------------------------------------------------

    async def export_profile(
        self, profile_id: str, destination: Path, *, include_executable_path: bool = False
    ) -> Path:
        """Archive a closed profile while holding its cross-instance lease."""
        async with profile_operation(self, profile_id) as profile:
            await run_file_operation(
                profile_archive.export_profile,
                profile,
                profile_data_path(self, profile),
                destination,
                include_executable_path=include_executable_path,
            )
        await self.storage.log_usage(
            UsageStats(profile_id=profile_id, action="export_profile", details={})
        )
        return destination

    async def import_profile(
        self, source: Path, name: str | None = None, *, include_executable_path: bool = False
    ) -> Profile:
        """Create a profile from an archive, with a new id of its own."""
        record = profile_archive.read_archive(source)

        if not include_executable_path and isinstance(record.get("browser_settings"), dict):
            record["browser_settings"].pop("executable_path", None)
        profile = Profile(**{**record, "name": name or record.get("name") or "Imported profile"})
        if profile.browser_settings.executable_path is not None:
            custom_browser_version(profile.browser_settings.executable_path)
        # A fresh id and storage path: the archive may well be restored next to
        # the profile it came from.
        profile.id = generate_profile_id()
        profile.storage_path = None
        profile.deleted_at = None
        profile.row_version = 0
        # The group id belongs to the source instance and would dangle here; the
        # user can reassign the profile to a local group.
        profile.group = None
        # The archive may carry a proxy check made on another machine, on another
        # network, at some point in the past. Whatever it said, it did not say it
        # here — same reasoning as a clone, and stronger.
        profile.proxy_check = None
        profile.last_browser_exit = None
        data_dir = Path(profile.get_storage_path(str(self.profiles_dir)))

        # Extraction writes into the directory before it can fail, and a profile
        # is only real once it is in the database. Without this, every refused
        # import (a bomb, a bad zip, an I/O error) would strand a directory that
        # nothing references and nothing ever deletes.
        # Exclusive creation also prevents an improbable generated-ID collision
        # from overwriting an existing directory before the DB sees the import.
        data_dir.mkdir(parents=True, exist_ok=False)
        try:
            await run_file_operation(
                profile_archive.extract_data,
                source,
                data_dir,
                include_executable_path=include_executable_path,
            )
            await self.storage.save_profile(profile)
        except BaseException:
            shutil.rmtree(data_dir, ignore_errors=True)
            raise

        await self.storage.log_usage(
            UsageStats(
                profile_id=profile.id, action="import_profile", details={"name": profile.name}
            )
        )
        logger.info(f"Imported profile '{profile.name}' as {profile.id}")
        return profile

    # -- Browser control (delegated to BrowserSessionManager) ---------------

    def prepare_action_capture(
        self,
        principal: "Principal | None",
        session_hash: str | None,
        *,
        profile_id: str,
        origin: str,
        headless: bool = False,
    ) -> "AbstractAsyncContextManager[PreparedActionLeader]":
        """Internal preparation for the reviewed local controller."""
        from .action_sync_service import prepare_action_leader

        return prepare_action_leader(
            self, principal, session_hash, profile_id=profile_id, origin=origin, headless=headless
        )

    async def launch_browser(
        self,
        profile_id: str,
        headless: bool = False,
        window_size: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        from .sync_admission import profile_admission

        # Serialize launches with workflows, edits and sync admission across
        # cooperating instances; the live browser retains its existing lease.
        async with profile_admission(self, profile_id):
            return await self._launch_browser(profile_id, headless, window_size, overrides=kwargs)

    async def _launch_browser(
        self,
        profile_id: str,
        headless: bool = False,
        window_size: str | None = None,
        *,
        overrides: dict[str, Any] | None = None,
        capture_launch: "CaptureLaunch | None" = None,
    ) -> dict[str, Any]:
        """Launch a Camoufox browser for a profile.

        The lease is taken first and is the authority on "is this profile
        already running". ``active_sessions`` below is only a fast local path:
        it cannot see the web UI running beside this CLI, or the instance on
        another machine, and two of those answering "free" at once is the whole
        problem (see core/leases.py).
        """
        from .browser_install import ensure_browser_ready, managed_executable

        acquired = await self.storage.acquire_lease(
            profile_id, self.lease_holder, get_settings().lease_ttl
        )
        if not acquired:
            # The acquire is a conditional UPDATE, so it reports the same "no
            # rows changed" for a profile that is leased and for one that does
            # not exist. get_lease tells them apart: None means no such row,
            # and that is a 404, not a conflict.
            lease = await self.storage.get_lease(profile_id)
            if lease is None or not await self.get_profile(profile_id):
                raise ValueError(f"Profile with ID {profile_id} not found")
            raise ProfileLocked(profile_id, lease[0])

        # Everything from here to a launched browser runs on that lease, and if
        # any of it raises the lease has to go back before the error escapes.
        # Otherwise the profile is locked for a full TTL with no browser running
        # anywhere — worse than having no leases at all.
        #
        # On success it is deliberately kept: the session owns it until the
        # browser closes (or the process exits, where the API lifespan calls
        # release_all_leases).
        try:
            profile = await self.get_profile(profile_id)
            if not profile:
                raise ValueError(f"Profile with ID {profile_id} not found")

            synchronized = await guard_profile(self, profile_id, profile=profile)

            if self.browser_sessions.is_running(profile_id):
                # Our own process, so the acquire above re-took our own lease
                # and the running browser still owns it. Returning here must
                # not release: that would open a window for another instance
                # while our browser is alive.
                session = self.browser_sessions.active_sessions[profile_id]
                return {
                    "status": "already_running",
                    "profile_id": profile_id,
                    "message": "Browser is already running for this profile",
                    "process_id": session.process_id,
                }

            profile.storage_path = str(profile_data_path(self, profile))
            options = profile.to_camoufox_launch_options(use_default_browser=not synchronized)
            options["headless"] = headless
            if window_size:
                # Camoufox expects a (width, height) tuple, not a "1280x720" string.
                try:
                    width, height = (int(part) for part in window_size.lower().split("x"))
                    options["window"] = (width, height)
                except ValueError:
                    logger.warning(f"Ignoring invalid window_size {window_size!r} (expected WxH)")
            configured_proxy = options.get("proxy")
            options.update(overrides or {})
            uses_configured_proxy = options.get("proxy") == configured_proxy
            if synchronized:
                if any(key in options for key in ("executable_path", "browser", "from_options")):
                    raise BrowserLaunchError("Synchronized profiles require the managed browser")
                ensure_browser_ready()
                executable = managed_executable()
                if executable is None:
                    raise BrowserLaunchError("Synchronized profiles require the managed browser")
                # The SDK also accepts a process-wide executable override. Supply
                # the checked build explicitly so it is used for pins and launch.
                options["executable_path"] = str(executable)
            else:
                ensure_browser_ready(options.get("executable_path"))

            if profile.extensions:
                options["addons"] = await run_file_operation(
                    resolve_profile_addons, profile, profile_data_path(self, profile)
                )
                excluded = list(options.get("exclude_addons") or [])
                for addon in managed_default_exclusions(options["addons"]):
                    if addon not in excluded:
                        excluded.append(addon)
                options["exclude_addons"] = excluded
                options["firefox_user_prefs"] = {
                    **options.get("firefox_user_prefs", {}),
                    "extensions.update.enabled": False,
                    "extensions.update.autoUpdateDefault": False,
                }

            # Pin the machine on the first launch and replay it on every one after,
            # so the profile is the same computer each session instead of new
            # hardware every time. The profile's own overrides still win, and geo,
            # timezone and WebRTC stay dynamic so they follow the proxy.
            pinned = profile.fingerprint
            if pinned:
                pinned = fingerprint_store.normalize_screen_origin(pinned)
                profile.fingerprint = pinned
            if not pinned:
                # resolve() can do network I/O (it fetches the uBlock addon on a
                # fresh install). It used to have to stay synchronous, because
                # the whole Profile was written back afterwards and an await here
                # would let a concurrent rename be reverted. The write below now
                # names only the columns a launch owns, so there is nothing left
                # for an await to clobber; moving this off the event loop is a
                # separate change, and this comment is the note that it is safe.
                pinned = fingerprint_store.resolve(options)
                if pinned:
                    profile.fingerprint = pinned
            if pinned:
                options["config"] = {**pinned, **options.get("config", {})}

            # A targeted write of the two columns a launch owns, not a whole
            # Profile: writing the row back would revert anything edited while
            # the fingerprint above was being resolved, and would bump a version
            # a concurrent editor is holding. Starting a browser is not an edit.
            profile.last_used = datetime.now()
            profile.updated_at = profile.last_used
            await self.storage.set_launch_pin(profile_id, profile.fingerprint, profile.last_used)

            await self.storage.log_usage(
                UsageStats(
                    profile_id=profile_id, action="launch_browser", details={"headless": headless}
                )
            )

            # After the write on purpose: this only touches the launch options, so it
            # cannot clobber the row, and it is the first await that is allowed to run
            # between reading the profile and saving it.
            measurement = await proxy_check.prepare_proxy_geoip(profile.proxy, options)
            filled = await proxy_check.fill_what_geoip_would_have(profile.proxy, options)
            measurement = measurement or filled

            if profile.browser_settings.proxy_auth == "native":
                options["proxy_auth"] = "native"
            options.pop("stripe_checkout_domain", None)
            if profile.browser_settings.stripe_checkout_domain:
                options["stripe_checkout_domain"] = profile.browser_settings.stripe_checkout_domain
            if capture_launch is not None:
                # The native capability goes only to the explicit browser
                # launch. Keep it out of fingerprint generation and receipts.
                try:
                    session = await self.browser_sessions.launch(
                        profile_id,
                        options,
                        on_exit=self._on_browser_exit,
                        capture_launch=capture_launch,
                    )
                except BrowserLaunchError:
                    raise BrowserLaunchError(
                        "Could not start the prepared capture browser"
                    ) from None
            else:
                session = await self.browser_sessions.launch(
                    profile_id, options, on_exit=self._on_browser_exit
                )
        except (Exception, asyncio.CancelledError):
            # CancelledError is a BaseException, not an Exception: an HTTP client
            # that disconnects mid-launch cancels this coroutine, and a lease must
            # never outlive a launch that produced no browser. Re-raised below, as
            # cancellation semantics require.
            #
            # Guarded on is_live because the lease is keyed by a process-wide
            # holder id: a second concurrent launch of the same profile holds the
            # very same lease, so releasing on this one's failure would unlock the
            # other one's live browser. Only a failure that leaves nothing running
            # may hand the lease back.
            if not self.browser_sessions.is_live(profile_id):
                await self._release_lease_quietly(profile_id)
            raise
        measurement = measurement or getattr(session, "exit_measurement", None)
        if measurement is not None and uses_configured_proxy and not options.get("from_options"):
            try:
                await self.storage.set_last_browser_exit(
                    profile_id,
                    BrowserExitRecord(
                        ip=measurement.ip,
                        measured_at=measurement.measured_at,
                        proxy_revision=profile.proxy_revision,
                    ),
                )
            except SQLiteError as exc:
                logger.warning(f"Could not save the browser exit for {profile_id}: {exc}")
        return {
            "status": "launched",
            "profile_id": profile_id,
            "message": "Browser launched successfully",
            "process_id": session.process_id,
            "camoufox_options": {"process_id": session.process_id, "options": options},
        }

    async def _on_browser_stopped(self, profile_id: str) -> None:
        from .sync_queue import queue_closed_profile

        if await queue_closed_profile(self, profile_id):
            self.sync_queue_event.set()

    async def _on_browser_exit(self, profile_id: str) -> None:
        """Record usage when a browser exits on its own (e.g. the user closes it)."""
        try:
            await self.storage.log_usage(
                UsageStats(profile_id=profile_id, action="close_browser", details={"forced": False})
            )
        except Exception as exc:  # noqa: BLE001 - logging must never break teardown
            logger.warning(f"Failed to log browser exit for {profile_id}: {exc}")

    async def close_browser(self, profile_id: str) -> dict[str, Any]:
        """Close the browser running for a profile, and hand its lease back."""
        closed = await self.browser_sessions.close_and_release(profile_id)
        if not closed:
            return {
                "status": "not_running",
                "profile_id": profile_id,
                "message": "Browser is not running for this profile",
            }
        await self.storage.log_usage(
            UsageStats(profile_id=profile_id, action="close_browser", details={"forced": True})
        )
        return {
            "status": "closed",
            "profile_id": profile_id,
            "message": "Browser closed successfully",
        }

    async def get_active_browsers(self) -> list[dict[str, Any]]:
        """Return summaries of the browsers currently running."""
        return self.browser_sessions.list_active()

    async def close_all_browsers(self) -> dict[str, Any]:
        """Close every active browser."""
        count = await self.browser_sessions.close_all()
        return {
            "status": "completed",
            "closed_count": count,
            "errors": [],
            "message": f"Closed {count} browsers",
        }

    async def _release_lease_quietly(self, profile_id: str) -> None:
        """Release a lease without letting the release's own failure surface.

        Called on paths that are already handling an error, where a second
        exception would replace the first and hide what actually went wrong.
        """
        try:
            await self.storage.release_lease(profile_id, self.lease_holder)
        except Exception as exc:  # noqa: BLE001 - never mask the original failure
            logger.warning(f"Failed to release the lease on {profile_id}: {exc}")

    async def release_all_leases(self) -> None:
        """Hand back every lease this process holds — the exit counterpart to launch.

        Without it a clean shutdown leaves leases standing for their full TTL,
        locking this instance's profiles against the whole fleet, including
        against itself after a restart. Guarded on the holder id, so another
        instance's lease is never touched, and it never raises: one stuck
        profile must not keep the rest locked.
        """
        try:
            holders = await self.storage.get_lease_holders()
        except Exception as exc:  # noqa: BLE001 - shutdown must not raise
            logger.warning(f"Could not enumerate leases to release on shutdown: {exc}")
            return
        for entry in holders:
            if entry.get("locked_by") != self.lease_holder:
                continue
            # A browser still up owns its lease: releasing it here would let
            # another instance take an identity this process is still driving.
            if self.browser_sessions.is_live(entry["id"]):
                continue
            await self._release_lease_quietly(entry["id"])
