"""Cookie-bound controls for a reviewed group on controlled local pages."""

from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from camoufox_pm.api.access import current_principal, request_session_hash
from camoufox_pm.api.dependencies import get_profile_manager
from camoufox_pm.core.action_capture_channel import CaptureBinding
from camoufox_pm.core.action_sync_controller import ControllerPhase
from camoufox_pm.core.action_sync_service import ActionSyncUnavailable, _reviewed_origin


def local_admin(request: Request, response: Response):
    actor = current_principal()
    if (
        actor.kind != "session"
        or actor.role != "administrator"
        or not request_session_hash.get()
        or not request.client
        or request.client.host not in ("127.0.0.1", "::1")
        or request.url.hostname not in ("127.0.0.1", "localhost", "::1")
        or request.headers.getlist("origin") != [f"{request.url.scheme}://{request.url.netloc}"]
    ):
        raise HTTPException(403, "Use a local administrator session.")
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/action-sync", dependencies=[Depends(local_admin)])
ProfileId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9]{8}$")]
SessionId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Group(StrictBody):
    leader_id: ProfileId
    follower_ids: list[ProfileId] = Field(min_length=1, max_length=3)


class Session(StrictBody):
    id: SessionId


class Binding(StrictBody):
    tab: int
    width: int
    height: int
    origin: str = Field(max_length=128)


class Review(Group, Session):
    binding: Binding


class FollowerReceipt(BaseModel):
    profile_id: str
    last_acknowledged: int
    in_flight: int | None
    uncertain: bool


class PanelStatus(BaseModel):
    """Allowlist the review data. No page URL, credentials or event payloads."""

    id: SessionId
    phase: ControllerPhase
    leader_id: ProfileId
    follower_ids: tuple[ProfileId, ...]
    binding: Binding | None
    origin: str
    reason: str | None
    uncertain: bool
    followers: tuple[FollowerReceipt, ...]
    partial: bool


def _controller():
    return get_profile_manager().action_controller


def _owner():
    return current_principal(), request_session_hash.get()


def _unavailable():
    return HTTPException(409, "Action group unavailable. Review profiles, tabs and window sizes.")


async def _snapshot(session_id: str):
    status = await _controller().status(*_owner(), session_id)
    if status is None:
        raise HTTPException(404, "Review unavailable.")
    return status


@router.post("/prepare", operation_id="prepare_action_sync", response_model=PanelStatus)
async def prepare_action_sync(body: Group, request: Request):
    manager = get_profile_manager()
    browsers = manager.browser_sessions
    if (
        len({body.leader_id, *body.follower_ids}) != 1 + len(body.follower_ids)
        or browsers.is_live(body.leader_id)
        or await manager.get_profile(body.leader_id) is None
    ):
        raise _unavailable()
    origin = None
    followers = []
    manager_port = request.url.port or (443 if request.url.scheme == "https" else 80)
    for profile_id in body.follower_ids:
        session = browsers.active_sessions.get(profile_id)
        if session is None or session.context is None:
            raise _unavailable()
        pages = session.context.pages
        if len(pages) != 1 or pages[0].is_closed():
            raise _unavailable()
        page = pages[0]
        try:
            url = urlsplit(page.url)
            candidate = _reviewed_origin(f"{url.scheme}://{url.netloc}")
            if (url.port or (443 if url.scheme == "https" else 80)) == manager_port:
                raise _unavailable()
        except (ValueError, ActionSyncUnavailable):
            raise _unavailable() from None
        if origin is not None and origin != candidate:
            raise _unavailable()
        origin = candidate
        followers.append((session, page))
    if not origin:
        raise _unavailable()
    session_id = await _controller().prepare(
        *_owner(),
        leader_id=body.leader_id,
        origin=origin,
        followers=tuple(followers),
        require_panel=True,
    )
    if session_id is None:
        raise _unavailable()
    return await _snapshot(session_id)


@router.post("/status", operation_id="action_sync_status", response_model=PanelStatus)
async def action_sync_status(body: Session):
    return await _snapshot(body.id)


@router.post("/start", operation_id="start_action_sync")
async def start_action_sync(body: Review):
    status = await _snapshot(body.id)
    if (
        status.leader_id != body.leader_id
        or status.follower_ids != tuple(body.follower_ids)
        or not await _controller().start(
            *_owner(), body.id, binding=CaptureBinding(**body.binding.model_dump())
        )
    ):
        raise _unavailable()
    return {"ok": True}


async def _stop(body: Session, pause: bool):
    if not await _controller().stop(*_owner(), body.id, pause=pause):
        raise HTTPException(404, "Review unavailable.")
    return {"ok": True}


@router.post("/stop", operation_id="stop_action_sync")
async def stop_action_sync(body: Session):
    return await _stop(body, False)


@router.post("/pause", operation_id="pause_action_sync")
async def pause_action_sync(body: Session):
    return await _stop(body, True)
