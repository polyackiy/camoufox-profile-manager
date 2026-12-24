"""
API routes for managing profiles.
"""

import re
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse, Response
from loguru import logger
from pydantic import ValidationError
from starlette.background import BackgroundTask

from camoufox_pm.api.access import (
    authorized_bytes_response,
    authorized_file_response,
    is_admin,
    record_audit,
    require_admin,
    require_profile_access,
    visible_profile_ids,
)
from camoufox_pm.api.dependencies import get_profile_manager
from camoufox_pm.api.errors import (
    ApiError,
    BrowserCloseError,
    BrowserLaunchRefusal,
    validation_message,
)
from camoufox_pm.api.models.profiles import (
    ActiveBrowsersResponse,
    BrowserCloseResponse,
    BrowsersCloseAllResponse,
    BulkTagsRequest,
    BulkTagsResponse,
    ClearGeographyRequest,
    ClearGeographyResponse,
    ProfileCloneRequest,
    ProfileCreateRequest,
    ProfileLaunchRequest,
    ProfileLaunchResponse,
    ProfileListResponse,
    ProfileResponse,
    ProfileStatsResponse,
    ProfileUpdateRequest,
    ProxyCheckRequest,
    ProxyCheckResponse,
    ReconcileOsRequest,
)
from camoufox_pm.api.models.system import ApiResponse, ExcelImportData
from camoufox_pm.core import proxy_check
from camoufox_pm.core.browser_session import BrowserLaunchBlocked, BrowserTerminationError
from camoufox_pm.core.database import StaleWriteError
from camoufox_pm.core.excel_manager import ExcelManager
from camoufox_pm.core.leases import ProfileLocked
from camoufox_pm.core.models import BrowserSettings, ProfileStatus, ProxyConfig

router = APIRouter()

# Maps the deprecated flattened update fields onto their browser_settings keys.
_FLATTENED_BROWSER_FIELDS = {
    "browser_os": "os",
    "browser_screen": "screen",
    "browser_user_agent": "user_agent",
    "browser_languages": "languages",
    "browser_timezone": "timezone",
    "browser_locale": "locale",
    "browser_webrtc_mode": "webrtc_mode",
    "browser_canvas_noise": "canvas_noise",
    "browser_stable_canvas": "stable_canvas",
    "browser_webgl_noise": "webgl_noise",
    "browser_audio_noise": "audio_noise",
    "browser_hardware_concurrency": "hardware_concurrency",
    "browser_device_memory": "device_memory",
    "browser_max_touch_points": "max_touch_points",
    "browser_window_width": "window_width",
    "browser_window_height": "window_height",
}


@router.get(
    "/profiles",
    response_model=ProfileListResponse,
    operation_id="list_profiles",
    summary="List profiles.",
    description="List all profiles with filtering and pagination.",
)
async def list_profiles(
    page: int = Query(1, ge=1, description="Page number"),
    per_page: int = Query(10, ge=1, le=100, description="Profiles per page"),
    status: ProfileStatus | None = Query(None, description="Filter by status"),
    group: str | None = Query(None, description="Filter by group"),
    search: str | None = Query(None, max_length=255, description="Search by name or ID"),
    tag: str | None = Query(None, max_length=32),
    tags: list[str] | None = Query(None, description="All selected tags must match"),
):
    """List profiles with filtering."""
    try:
        profile_manager = get_profile_manager()

        # Build the filters
        filters: dict[str, Any] = {}
        if status:
            filters["status"] = status
        if group:
            filters["group"] = group
        if search:
            filters["search"] = search

        from camoufox_pm.core.models import normalize_tags

        filters["tags"] = normalize_tags([*(tags or []), *([tag] if tag is not None else [])])
        allowed = await visible_profile_ids()
        start_idx = (page - 1) * per_page
        end_idx = start_idx + per_page
        if allowed is None:
            total = await profile_manager.storage.count_profiles(filters)
            paginated_profiles = await profile_manager.list_profiles(
                filters=filters, limit=per_page, offset=start_idx
            )
        else:
            visible = [
                p for p in await profile_manager.list_profiles(filters=filters) if p.id in allowed
            ]
            total = len(visible)
            paginated_profiles = visible[start_idx:end_idx]

        # Convert to API models
        profile_responses = []
        for profile in paginated_profiles:
            profile_responses.append(ProfileResponse.from_profile(profile))

        return ProfileListResponse(
            profiles=profile_responses,
            total=total,
            page=page,
            per_page=per_page,
            has_next=end_idx < total,
            has_prev=page > 1,
        )

    except ValueError as e:
        raise HTTPException(422, str(e) if is_admin() else "Invalid profile request") from e
    except Exception as e:
        logger.error(f"Failed to list profiles: {e}")
        raise HTTPException(
            status_code=500, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e


@router.post(
    "/profiles",
    response_model=ProfileResponse,
    status_code=status.HTTP_201_CREATED,
    operation_id="create_profile",
    summary="Create a profile.",
    description="Create a new profile with an auto-generated fingerprint.",
)
async def create_profile(request: ProfileCreateRequest):
    """Create a new profile."""
    await require_admin()
    try:
        profile_manager = get_profile_manager()

        # Create the profile
        profile = await profile_manager.create_profile(
            name=request.name,
            group=request.group,
            browser_settings=request.browser_settings,
            proxy_config=request.proxy_config,
            generate_fingerprint=request.generate_fingerprint,
            notes=request.notes,
            fingerprint_preset=request.fingerprint_preset,
            tags=request.tags,
        )

        logger.info(f"Created profile: {profile.name} (ID: {profile.id})")

        return ProfileResponse.from_profile(profile)

    except ValueError as e:
        raise HTTPException(
            status_code=400, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e
    except Exception as e:
        logger.error(f"Failed to create profile: {e}")
        raise HTTPException(
            status_code=500, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e


@router.post(
    "/profiles/tags",
    response_model=ApiResponse[BulkTagsResponse],
    operation_id="bulk_update_profile_tags",
)
async def bulk_tags(request: BulkTagsRequest):
    for target in request.profiles:
        await require_profile_access(target.id, "edit")
    result = await get_profile_manager().bulk_update_tags(
        [target.model_dump() for target in request.profiles], request.add, request.remove
    )
    for profile in result["updated"]:
        await record_audit("bulk_update_profile_tags", profile.id)
    return ApiResponse(
        success=True,
        message="Tag edit completed",
        data={
            "updated": [ProfileResponse.from_profile(profile) for profile in result["updated"]],
            "skipped": result["skipped"]
            if is_admin()
            else [
                {"id": item["id"], "reason": "Profile could not be updated"}
                for item in result["skipped"]
            ],
        },
    )


@router.get(
    "/profiles/{profile_id}",
    response_model=ProfileResponse,
    operation_id="get_profile",
    summary="Get a profile.",
    description="Get detailed information about a profile.",
)
async def get_profile(profile_id: str):
    """Get a profile by ID."""
    await require_profile_access(profile_id, "view")
    try:
        profile_manager = get_profile_manager()
        profile = await profile_manager.get_profile(profile_id)

        if not profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

        return ProfileResponse.from_profile(profile)

    except HTTPException:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except Exception as e:
        logger.error(f"Failed to get profile {profile_id}: {e}")
        raise HTTPException(
            status_code=500, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e


@router.put(
    "/profiles/{profile_id}",
    response_model=ProfileResponse,
    operation_id="update_profile",
    summary="Update a profile.",
    description=(
        "Update a profile's data. A field that is sent is authoritative, including "
        "an explicit null, which clears it; a field that is omitted is left alone. "
        "browser_settings is merged over the stored settings."
    ),
)
async def update_profile(profile_id: str, request: ProfileUpdateRequest):
    """Update a profile."""
    await require_profile_access(profile_id, "edit")
    try:
        profile_manager = get_profile_manager()

        # A field the client sent is authoritative, including an explicit null,
        # which clears it. A field it omitted is left untouched. Testing for
        # "is not None" instead would make clearing a proxy, a group or the
        # notes silently do nothing while still reporting success.
        # Read through model_dump: attribute access on the deprecated flattened
        # fields would raise DeprecationWarning from inside our own route.
        sent = request.model_dump(exclude_unset=True)

        updates: dict[str, Any] = {}
        if sent.get("name") is not None:
            updates["name"] = sent["name"]
        if "group" in sent:
            if not is_admin():
                current = await profile_manager.get_profile(profile_id)
                if current is None:
                    raise HTTPException(404, "Profile not found")
                if sent["group"] != current.group:
                    raise HTTPException(403, "Administrator access required for group assignment")
            updates["group"] = sent["group"]
        if sent.get("status") is not None:
            updates["status"] = sent["status"]
        if "proxy_config" in sent:
            if not is_admin():
                current = await profile_manager.get_profile(profile_id)
                if current is None:
                    raise HTTPException(404, "Profile not found")
                public_proxy = ProfileResponse.from_profile(current).proxy_config
                if sent["proxy_config"] != public_proxy:
                    raise HTTPException(403, "Administrator access required for proxy changes")
                # A redacted round-trip is a no-op; preserve the secret snapshot.
            else:
                updates["proxy_config"] = sent["proxy_config"]
        if "notes" in sent:
            updates["notes"] = sent["notes"]
        if "tags" in sent:
            updates["tags"] = sent["tags"] or []

        # Not a field of the profile: the version this edit was based on, used
        # to refuse the save if someone else got there first.
        expected_row_version = sent.get("row_version")

        # Browser settings arrive either as a nested object or as the deprecated
        # flattened browser_* fields. Both are collected here and merged over the
        # stored settings, so a client that sends only the fields it edits cannot
        # wipe the rest of the generated fingerprint.
        browser_updates: dict[str, Any] = {}
        if sent.get("browser_settings") is not None:
            browser_updates.update(sent["browser_settings"])
        for field, key in _FLATTENED_BROWSER_FIELDS.items():
            if sent.get(field) is not None:
                browser_updates[key] = sent[field]

        if browser_updates:
            browser_updates.pop("executable_version", None)
            if not is_admin():
                if "executable_path" in browser_updates:
                    raise HTTPException(403, "Administrator access required for browser selection")
                if "proxy_auth" in browser_updates:
                    current = await profile_manager.get_profile(profile_id)
                    if current is None:
                        raise HTTPException(404, "Profile not found")
                    if browser_updates.pop("proxy_auth") != current.browser_settings.proxy_auth:
                        raise HTTPException(403, "Administrator access required for proxy changes")
            updates["browser_settings"] = browser_updates

        # Apply the update
        updated_profile = await profile_manager.update_profile(
            profile_id, updates, expected_row_version=expected_row_version
        )

        if not updated_profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

        logger.info(f"Updated profile: {updated_profile.name} (ID: {profile_id})")

        return ProfileResponse.from_profile(updated_profile)

    except HTTPException:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except ValidationError as e:
        # browser_settings is a free-form dict on the way in, so bad values only
        # fail when it is turned into a BrowserSettings. That is the client's
        # mistake, not a server fault.
        logger.warning(f"Rejected invalid update for profile {profile_id}: {e}")
        raise ApiError(422, validation_message(e.errors()), details=e.errors()) from e
    except ValueError as exc:
        raise HTTPException(422, str(exc) if is_admin() else "Invalid profile settings") from exc
    except Exception as e:
        logger.error(f"Failed to update profile {profile_id}: {e}")
        raise HTTPException(
            status_code=500, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e


@router.delete(
    "/profiles/{profile_id}",
    response_model=ApiResponse[None],
    operation_id="delete_profile",
    summary="Delete a profile.",
    description="Move a closed profile and its data to recoverable trash.",
)
async def delete_profile(profile_id: str):
    """Delete a profile."""
    await require_profile_access(profile_id, "edit")
    try:
        profile_manager = get_profile_manager()
        success = await profile_manager.delete_profile(profile_id)

        if not success:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

        logger.info(f"Deleted profile: ID {profile_id}")

        return ApiResponse(success=True, message=f"Profile {profile_id} moved to trash", data=None)

    except HTTPException:
        raise
    except ProfileLocked:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except Exception as e:
        logger.error(f"Failed to delete profile {profile_id}: {e}")
        raise HTTPException(
            status_code=500, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e


@router.post(
    "/profiles/{profile_id}/launch",
    response_model=ProfileLaunchResponse,
    operation_id="launch_profile",
    summary="Launch a browser.",
    description="Launch Camoufox with the profile's settings.",
)
async def launch_profile(profile_id: str, request: ProfileLaunchRequest):
    """Launch a browser with a profile."""
    await require_profile_access(profile_id, "launch")
    try:
        profile_manager = get_profile_manager()

        # Launch the browser
        browser_session = await profile_manager.launch_browser(
            profile_id,
            headless=request.headless,
            window_size=request.window_size,
            **(request.additional_options or {}) if is_admin() else {},
        )

        logger.info(f"Launched browser for profile: {profile_id}")

        return ProfileLaunchResponse(
            profile_id=profile_id,
            browser_session_id=str(uuid.uuid4()),
            status=browser_session.get("status", "launched") if is_admin() else "launched",
            message=browser_session.get("message", "Browser launched successfully")
            if is_admin()
            else "Browser launched successfully",
            process_id=browser_session.get("process_id"),
            camoufox_options={
                "process_id": browser_session.get("process_id"),
                "status": browser_session.get("status") if is_admin() else "launched",
                "options": browser_session.get("camoufox_options", {}) if is_admin() else {},
            },
        )

    except BrowserLaunchBlocked as exc:
        raise BrowserLaunchRefusal(exc) from None
    except ProfileLocked as e:
        # Another instance holds the lease. A conflict, not a fault: the client
        # can retry once the holder closes the browser, and a 500 would read as
        # "we broke" for an outcome the design intends.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e) if is_admin() else "Profile operation failed",
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=404, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e
    except Exception as e:
        logger.error(f"Failed to launch browser for profile {profile_id}: {e}")
        raise HTTPException(
            status_code=500, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e


@router.post(
    "/profiles/{profile_id}/clone",
    response_model=ProfileResponse,
    status_code=status.HTTP_201_CREATED,
    operation_id="clone_profile",
    summary="Clone a profile.",
    description="Create a copy of a profile with a new fingerprint.",
)
async def clone_profile(profile_id: str, request: ProfileCloneRequest):
    """Clone a profile."""
    await require_profile_access(profile_id, "export")
    await require_admin()
    try:
        profile_manager = get_profile_manager()

        # Clone the profile
        cloned_profile = await profile_manager.clone_profile(
            profile_id, request.new_name, regenerate_fingerprint=request.regenerate_fingerprint
        )
        if not cloned_profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

        logger.info(f"Cloned profile: {profile_id} -> {cloned_profile.id}")

        return ProfileResponse.from_profile(cloned_profile)

    except HTTPException:
        # Without this the 404 raised above is caught by the handler below and
        # served as a 500: the client's own bad id reported as a server fault,
        # and a page for whoever watches the error rate.
        raise
    except ProfileLocked:
        raise
    except ValueError as e:
        # A missing source returns None above; a ValueError here is bad input
        # (pydantic's ValidationError subclasses it), not a missing profile.
        raise HTTPException(
            status_code=400, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e
    except Exception as e:
        logger.error(f"Failed to clone profile {profile_id}: {e}")
        raise HTTPException(
            status_code=500, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e


@router.post(
    "/profiles/{profile_id}/check-proxy",
    response_model=ProxyCheckResponse,
    operation_id="check_profile_proxy",
    summary="Check a profile's proxy.",
    description=(
        "Reach the internet through the profile's proxy, report where it comes out, "
        "and list everything a page could notice between that and the profile's settings."
    ),
)
async def check_profile_proxy(profile_id: str):
    """Check a saved profile's proxy against its settings."""
    await require_profile_access(profile_id, "edit")
    profile = await get_profile_manager().get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

    result = await proxy_check.check(profile.proxy, profile.browser_settings)

    # Kept on the profile so the list can show this answer later. A check the
    # user asked for is the only thing that writes it — nothing here polls.
    #
    # Read back rather than writing the profile fetched above: the check just
    # spent seconds on the network, and anything edited in the meantime would be
    # reverted by writing a stale copy. If the proxy itself moved, the answer is
    # about a proxy this profile no longer has, so it is dropped rather than
    # shown — the same rule that clears the record on an edit.
    stored = proxy_check.record(result)
    manager = get_profile_manager()
    current = await manager.get_profile(profile_id)
    if current and current.proxy == profile.proxy:
        await manager.storage.set_proxy_check(profile_id, stored)
        response = ProxyCheckResponse.from_result(result, checked_at=stored.checked_at)
    else:
        response = ProxyCheckResponse.from_result(result)
    if not is_admin():
        response.error = "The proxy check failed." if response.error else None
        response.findings = []
    return response


@router.post(
    "/proxy/check",
    response_model=ProxyCheckResponse,
    operation_id="check_proxy",
    summary="Check an unsaved proxy.",
    description=(
        "The same check for a proxy that has not been saved yet, so a profile can be "
        "checked while it is still being filled in."
    ),
)
async def check_proxy(request: ProxyCheckRequest):
    """Check an unsaved proxy against unsaved settings."""
    await require_admin()
    try:
        proxy = ProxyConfig(**request.proxy_config) if request.proxy_config else None
        settings = BrowserSettings(**(request.browser_settings or {}))
    except ValidationError as e:
        raise ApiError(422, validation_message(e.errors()), details=e.errors()) from e

    result = await proxy_check.check(proxy, settings)
    return ProxyCheckResponse.from_result(result)


@router.get(
    "/profiles/{profile_id}/stats",
    response_model=ProfileStatsResponse,
    operation_id="get_profile_stats",
    summary="Get profile statistics.",
    description="Get usage statistics for a profile.",
)
async def get_profile_stats(profile_id: str):
    """Get usage statistics for a profile."""
    await require_profile_access(profile_id, "view")
    try:
        profile_manager = get_profile_manager()

        # Verify the profile exists
        profile = await profile_manager.get_profile(profile_id)
        if not profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

        # Fetch the statistics
        stats = await profile_manager.get_profile_stats(profile_id)

        return ProfileStatsResponse(
            profile_id=profile_id,
            total_sessions=stats.get("total_sessions", 0),
            total_duration_minutes=stats.get("total_duration_minutes", 0),
            last_session=stats.get("last_session") if is_admin() else None,
            success_rate=stats.get("success_rate", 0.0),
            actions=stats.get("actions", []) if is_admin() else [],
        )

    except HTTPException:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except Exception as e:
        logger.error(f"Failed to get statistics for profile {profile_id}: {e}")
        raise HTTPException(
            status_code=500, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e


@router.post(
    "/profiles/{profile_id}/refresh-browser",
    response_model=ProfileResponse,
    operation_id="refresh_browser_version",
    summary="Refresh the pinned browser version.",
    description=(
        "Move the profile's pinned machine onto the installed browser version, "
        "keeping its hardware. A pin never ages on its own, and a browser several "
        "releases behind is itself unusual."
    ),
)
async def refresh_browser_version(profile_id: str):
    """Update only the browser-version part of a profile's pinned fingerprint."""
    await require_profile_access(profile_id, "edit")
    try:
        profile_manager = get_profile_manager()
        profile = await profile_manager.refresh_browser_version(profile_id)
        if not profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")
        return ProfileResponse.from_profile(profile)
    except HTTPException:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=str(exc) if is_admin() else "Profile operation failed"
        ) from exc
    except Exception as exc:
        logger.error(f"Failed to refresh the browser version for {profile_id}: {exc}")
        raise HTTPException(
            status_code=500, detail=str(exc) if is_admin() else "Profile operation failed"
        ) from exc


@router.post(
    "/profiles/{profile_id}/reconcile-os",
    response_model=ProfileResponse,
    summary="Reconcile the OS setting with the pinned machine",
    description=(
        "A profile's OS setting and its pinned machine can disagree, because the pin is "
        "what a page sees and the setting is only a dropdown. Either put the setting back "
        "to what the machine reports (no fingerprint change), or pin a new machine for the "
        "setting — new screen, GPU, cores, fonts and noise seeds."
    ),
)
async def reconcile_profile_os(profile_id: str, request: ReconcileOsRequest):
    """Bring a profile's OS setting and its pinned machine back into agreement."""
    await require_profile_access(profile_id, "edit")
    try:
        profile = await get_profile_manager().reconcile_os(profile_id, request.keep_machine)
        if not profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")
        return ProfileResponse.from_profile(profile)
    except HTTPException:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=str(exc) if is_admin() else "Profile operation failed"
        ) from exc
    except Exception as exc:
        logger.error(f"Failed to reconcile the OS for {profile_id}: {exc}")
        raise HTTPException(
            status_code=500, detail=str(exc) if is_admin() else "Profile operation failed"
        ) from exc


@router.post(
    "/profiles/clear-geography",
    response_model=ClearGeographyResponse,
    summary="Clear stored timezone and coordinates",
    description=(
        "Unset the timezone and coordinates of the named profiles so both follow the "
        "proxy's exit address again, as a profile created today does. Takes a list "
        "because profiles created before that behaviour all carry a randomly chosen "
        "region. Languages and locale are left alone."
    ),
)
async def clear_profiles_geography(request: ClearGeographyRequest):
    """Make the named profiles derive their location from their proxy again."""
    for profile_id in request.profile_ids:
        await require_profile_access(profile_id, "edit")
    try:
        result = await get_profile_manager().clear_geography(request.profile_ids)
        for profile_id in result["cleared"]:
            await record_audit("clear_profiles_geography", profile_id)
        return ClearGeographyResponse(**result)
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except Exception as exc:
        logger.error(f"Failed to clear geography: {exc}")
        raise HTTPException(
            status_code=500, detail=str(exc) if is_admin() else "Profile operation failed"
        ) from exc


@router.get(
    "/profiles/{profile_id}/export",
    operation_id="export_profile",
    summary="Export a profile.",
    description=(
        "Download the profile and its browser data (cookies, storage, history) as a "
        "single archive. Contains the proxy password and live session cookies."
    ),
    response_class=FileResponse,
    responses={200: {"content": {"application/zip": {}}, "description": "The profile archive"}},
)
async def export_profile(profile_id: str, include_executable_path: bool = False):
    """Stream a profile archive."""
    if include_executable_path:
        await require_admin()
    await require_profile_access(profile_id, "export")
    profile_manager = get_profile_manager()
    profile = await profile_manager.get_profile(profile_id)
    if not profile:
        raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

    # Written to a temp file rather than memory: a warmed-up profile carries
    # tens of megabytes of storage and history.
    handle = tempfile.NamedTemporaryFile(suffix=".camoufox.zip", delete=False)
    handle.close()
    destination = Path(handle.name)

    try:
        await profile_manager.export_profile(
            profile_id, destination, include_executable_path=include_executable_path
        )
    except (ValueError, ProfileLocked) as exc:
        destination.unlink(missing_ok=True)
        # A running browser is a state conflict, not a bad request — whether it
        # is running here or leased by another instance.
        raise HTTPException(
            status_code=409, detail=str(exc) if is_admin() else "Profile operation failed"
        ) from exc
    except Exception as exc:
        destination.unlink(missing_ok=True)
        logger.error(f"Failed to export profile {profile_id}: {exc}")
        raise HTTPException(
            status_code=500, detail=str(exc) if is_admin() else "Profile operation failed"
        ) from exc

    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "-", profile.name).strip("-") or profile_id
    try:
        return await authorized_file_response(
            destination,
            [] if include_executable_path else [profile_id],
            media_type="application/zip",
            filename=f"{safe_name}.camoufox.zip",
            background=BackgroundTask(destination.unlink, missing_ok=True),
        )
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


@router.post(
    "/profiles/import",
    response_model=ProfileResponse,
    status_code=status.HTTP_201_CREATED,
    operation_id="import_profile",
    summary="Import a profile.",
    description="Create a profile from an archive produced by the export endpoint.",
)
async def import_profile(
    file: UploadFile = File(...),
    name: str | None = None,
    form_name: str | None = Form(default=None, alias="name"),
    include_executable_path: bool = False,
):
    """Restore a profile from an uploaded archive.

    ``name`` is accepted both as a query parameter and as a form field. Every
    other part of this request travels in the multipart body, so a client author
    reaches for the form field first — and used to get no error and no rename,
    because only the query parameter was read.
    """
    await require_admin()
    name = name or form_name
    profile_manager = get_profile_manager()

    handle = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    source = Path(handle.name)
    try:
        shutil.copyfileobj(file.file, handle)
        handle.close()
        profile = await profile_manager.import_profile(
            source, name=name, include_executable_path=include_executable_path
        )
        return ProfileResponse.from_profile(profile)
    except (ValueError, zipfile.BadZipFile) as exc:
        raise HTTPException(
            status_code=400, detail=str(exc) if is_admin() else "Profile operation failed"
        ) from exc
    except Exception as exc:
        logger.error(f"Failed to import profile: {exc}")
        raise HTTPException(
            status_code=500, detail=str(exc) if is_admin() else "Profile operation failed"
        ) from exc
    finally:
        handle.close()
        source.unlink(missing_ok=True)


@router.post(
    "/profiles/{profile_id}/reset-fingerprint",
    response_model=ProfileResponse,
    operation_id="reset_profile_fingerprint",
    summary="Reset the fingerprint.",
    description="Fully regenerate the browser fingerprint for a profile.",
)
async def reset_profile_fingerprint(profile_id: str):
    """Reset and regenerate a profile's fingerprint."""
    await require_profile_access(profile_id, "edit")
    try:
        profile_manager = get_profile_manager()

        # Verify the profile exists
        profile = await profile_manager.get_profile(profile_id)
        if not profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

        # Regenerate the fingerprint
        updated_profile = await profile_manager.rotate_profile_fingerprint(profile_id)
        if not updated_profile:
            raise HTTPException(status_code=404, detail=f"Profile with ID {profile_id} not found")

        logger.info(f"Reset fingerprint for profile: {updated_profile.name} (ID: {profile_id})")

        return ProfileResponse.from_profile(updated_profile)

    except HTTPException:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except Exception as e:
        logger.error(f"Failed to reset fingerprint for profile {profile_id}: {e}")
        raise HTTPException(
            status_code=500, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e


@router.get(
    "/profiles/export/excel",
    operation_id="export_profiles_to_excel",
    summary="Export profiles to Excel.",
    description="Export all profiles to an Excel file for bulk editing.",
    response_class=Response,
    responses={
        200: {
            "content": {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": {}},
            "description": "The Excel workbook",
        }
    },
)
async def export_profiles_to_excel():
    """Export all profiles to an Excel file."""
    try:
        profile_manager = get_profile_manager()
        excel_manager = ExcelManager(profile_manager)

        # Export the profiles
        allowed = await visible_profile_ids("export")
        profiles = await profile_manager.list_profiles()
        profiles = [p for p in profiles if allowed is None or p.id in allowed]
        excel_data = await excel_manager.export_profiles_to_excel(profiles)

        logger.info("Profiles exported to Excel")

        return await authorized_bytes_response(
            excel_data,
            [p.id for p in profiles],
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=camoufox_profiles.xlsx"},
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to export profiles to Excel: {e}")
        raise HTTPException(
            status_code=500, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e


@router.post(
    "/profiles/import/excel",
    response_model=ApiResponse[ExcelImportData],
    operation_id="import_profiles_from_excel",
    summary="Import profiles from Excel.",
    description="Import profiles from an Excel file, creating new ones.",
)
async def import_profiles_from_excel(file: UploadFile = File(...)):
    """Import profiles from an Excel file."""
    await require_admin()
    try:
        # Validate the file type
        if not file.filename or not file.filename.endswith((".xlsx", ".xls")):
            raise HTTPException(
                status_code=400, detail="Only Excel files (.xlsx, .xls) are supported"
            )

        # Read the file
        excel_data = await file.read()

        profile_manager = get_profile_manager()
        excel_manager = ExcelManager(profile_manager)

        # Import the profiles
        result = await excel_manager.import_profiles_from_excel(excel_data)

        if result["success"]:
            logger.info(
                f"Import complete: created {result['created_count']}, updated {result['updated_count']}"
            )
        else:
            logger.warning(f"Import finished with {result['error_count']} errors")

        return ApiResponse(
            success=result["success"],
            message=result["summary"],
            data=ExcelImportData(
                created_count=result["created_count"],
                updated_count=result["updated_count"],
                error_count=result["error_count"],
                errors=result["errors"],
            ),
        )

    except HTTPException:
        raise
    except StaleWriteError:
        # Let it reach the app-level handler, which renders it as 409. The
        # catch-all below would otherwise report a conflict as a server fault.
        raise
    except Exception as e:
        logger.error(f"Failed to import profiles from Excel: {e}")
        raise HTTPException(
            status_code=500, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e


@router.post(
    "/profiles/{profile_id}/close",
    response_model=BrowserCloseResponse,
    operation_id="close_profile_browser",
    summary="Close a profile's browser.",
    description="Force-close the browser for a profile. Closing one that is not running is a no-op.",
)
async def close_profile_browser(profile_id: str):
    """Close the browser for a profile."""
    await require_profile_access(profile_id, "launch")
    try:
        profile_manager = get_profile_manager()
        result = await profile_manager.close_browser(profile_id)
        if not is_admin():
            result = {
                "status": "closed",
                "profile_id": profile_id,
                "message": "Browser closed successfully",
            }

        logger.info(f"Browser closed for profile: {profile_id}")
        return result

    except BrowserTerminationError as exc:
        # Fixed recovery text is safe for every authorized role. Never disclose
        # a process exception, even if its implementation adds private context.
        raise BrowserCloseError() from exc
    except Exception as e:
        logger.error(f"Failed to close browser for profile {profile_id}: {e}")
        raise HTTPException(
            status_code=500, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e


@router.get(
    "/browsers/active",
    response_model=ActiveBrowsersResponse,
    operation_id="get_active_browsers",
    summary="List active browsers.",
    description="List all running browsers.",
)
async def get_active_browsers():
    """List active browsers."""
    try:
        profile_manager = get_profile_manager()
        active_browsers = await profile_manager.get_active_browsers()
        allowed = await visible_profile_ids()
        if allowed is not None:
            active_browsers = [
                {
                    key: value
                    for key, value in item.items()
                    if key in {"profile_id", "process_id", "started_at"}
                }
                for item in active_browsers
                if item["profile_id"] in allowed
            ]

        return {"active_browsers": active_browsers, "count": len(active_browsers)}

    except Exception as e:
        logger.error(f"Failed to list active browsers: {e}")
        raise HTTPException(
            status_code=500, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e


@router.post(
    "/browsers/close-all",
    response_model=BrowsersCloseAllResponse,
    operation_id="close_all_browsers",
    summary="Close all browsers.",
    description="Force-close all active browsers.",
)
async def close_all_browsers():
    """Close all active browsers."""
    allowed = await visible_profile_ids("launch")
    if allowed is not None:
        manager = get_profile_manager()
        active = await manager.get_active_browsers()
        ids = [item["profile_id"] for item in active if item["profile_id"] in allowed]
        for profile_id in ids:
            await require_profile_access(profile_id, "launch")
        failed = False
        for profile_id in ids:
            # Recheck revocation immediately before each mutation, as well as
            # validating the complete scoped selection before starting it.
            await require_profile_access(profile_id, "launch")
            try:
                await manager.close_browser(profile_id)
            except BrowserTerminationError:
                failed = True
                await record_audit("close_profile_browser", profile_id, "failure")
            else:
                await record_audit("close_profile_browser", profile_id)
        if failed:
            raise BrowserCloseError(all_profiles=True)
        return {
            "status": "completed",
            "closed_count": len(ids),
            "errors": [],
            "message": f"Closed {len(ids)} browsers",
        }
    try:
        profile_manager = get_profile_manager()
        result = await profile_manager.close_all_browsers()

        logger.info(f"Closed {result['closed_count']} browsers")
        return result

    except BrowserTerminationError as exc:
        raise BrowserCloseError(all_profiles=True) from exc
    except Exception as e:
        logger.error(f"Failed to close all browsers: {e}")
        raise HTTPException(
            status_code=500, detail=str(e) if is_admin() else "Profile operation failed"
        ) from e
