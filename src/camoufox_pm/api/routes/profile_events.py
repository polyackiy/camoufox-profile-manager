"""Scoped invalidations for open profile lists."""

import asyncio
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.responses import JSONResponse

from camoufox_pm.api.access import refreshed_principal, request_session_hash
from camoufox_pm.api.dependencies import (
    _api_key_matches,
    get_profile_manager,
    get_storage_manager,
    require_auth,
)
from camoufox_pm.config import get_settings
from camoufox_pm.core.access import AccessControl
from camoufox_pm.core.maintenance import MaintenanceBlocked

router = APIRouter()
EVENT_PATH = "/profiles/events"
CHECK_INTERVAL = 1.0
STREAM_LIFETIME = 30.0


@router.get(
    EVENT_PATH,
    operation_id="profile_list_events",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def profile_list_events(request: Request):
    """Notify callers when their visible profile list or permissions change."""
    gate = request.app.state.maintenance_gate
    api_key = request.headers.get("X-API-Key")
    try:
        with gate.operation():
            admitted = await require_auth(request, api_key)
    except MaintenanceBlocked as exc:
        return JSONResponse({"detail": str(exc)}, status_code=503, headers={"Retry-After": "5"})

    session_hash = request_session_hash.get()
    storage = get_storage_manager()
    manager = get_profile_manager()
    access = AccessControl(storage)
    stopping = getattr(request.app.state, "profile_stream_stopping", lambda: False)

    async def events():
        previous = None
        deadline = time.monotonic() + STREAM_LIFETIME
        while not stopping() and time.monotonic() < deadline:
            # Release admission before yielding to the network or waiting for the
            # next check. A slow or idle client must never drain-block maintenance.
            try:
                with gate.operation():
                    principal = await refreshed_principal(admitted, session_hash)
                    if (
                        principal.kind == "legacy_api_key"
                        and not _api_key_matches(api_key)
                        or principal.kind == "anonymous_local"
                        and get_settings().api_key
                    ):
                        raise HTTPException(status_code=401)
                    visible = await access.visible_profile_ids(principal)
                    exportable = await access.visible_profile_ids(principal, "export")
                    profiles, groups = await storage.profile_list_state(visible)
                    listed_ids = {row[0] for row in profiles}
                    active = await manager.get_active_browsers()
                    state = (
                        principal.role,
                        None if exportable is None else exportable & listed_ids,
                        {session["profile_id"] for session in active} & listed_ids,
                        profiles,
                        groups,
                    )
            except HTTPException:
                yield "event: denied\ndata:\n\n"
                return
            except MaintenanceBlocked:
                # The client reconnects with backoff while maintenance is active.
                return

            if state != previous:
                previous = state
                # A scope-specific invalidation only: even a removed profile's
                # ID must never be sent after its grant has been revoked.
                yield f"event: invalidate\ndata: {principal.role}\n\n"
            else:
                yield ": keep-alive\n\n"
            await asyncio.sleep(CHECK_INTERVAL)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
