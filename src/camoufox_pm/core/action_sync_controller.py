"""Keep reviewed preparation, start and stop in one owned manager task."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from .action_sync_authority import ActionSyncAuthority
from .action_sync_service import ActionSyncUnavailable, _reviewed_origin
from .action_sync_tabs import ViewportMismatch
from .browser_session import _drain_cleanup

if TYPE_CHECKING:
    from playwright.async_api import Page

    from camoufox_pm.api.principal import Principal

    from .action_capture_channel import CaptureBinding
    from .action_sync import ActionRun, FollowerStatus
    from .browser_session import BrowserSession
    from .profile_manager import ProfileManager

PANEL_TIMEOUT = 15.0

ControllerPhase = Literal[
    "preparing", "paused", "starting", "running", "draining", "stopped", "failed"
]


@dataclass(frozen=True, slots=True)
class ControllerStatus:
    id: str
    phase: ControllerPhase
    leader_id: str
    follower_ids: tuple[str, ...]
    binding: CaptureBinding | None
    origin: str
    reason: str | None
    uncertain: bool
    followers: tuple[FollowerStatus, ...]

    @property
    def partial(self) -> bool:
        """Only report differing acknowledgements after all dispatches settle."""
        return (
            self.phase in ("stopped", "failed")
            and len({f.last_acknowledged for f in self.followers}) > 1
        )


@dataclass(slots=True)
class _Attempt:
    id: str
    authority: ActionSyncAuthority
    leader_id: str
    follower_ids: tuple[str, ...]
    origin: str
    panel_timer: asyncio.TimerHandle | None = None
    phase: ControllerPhase = "preparing"
    binding: CaptureBinding | None = None
    reason: str | None = None
    start_requested: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    run: ActionRun | None = None
    uncertain: bool = False
    followers: tuple[FollowerStatus, ...] = ()

    def observe_panel(self) -> None:
        if self.phase in ("draining", "failed", "stopped"):
            return
        loop = asyncio.get_running_loop()
        if self.panel_timer is not None:
            self.panel_timer.cancel()
            if loop.time() >= self.panel_timer.when():
                self.request_stop("panel_lost")
                return
        self.panel_timer = loop.call_later(PANEL_TIMEOUT, self.request_stop, "panel_lost")

    def request_stop(self, reason: str) -> None:
        if self.phase in ("draining", "stopped", "failed"):
            return
        self.reason = (self.run.reason if self.run is not None else None) or reason
        self.phase = "draining"
        if self.run is not None:
            self.run.stop_accepting()
        if self.task is not None and self.run is None:
            # The preparation context owns cleanup if startup is interrupted.
            self.task.cancel()

    def finished(self, task: asyncio.Task[None]) -> None:
        if self.panel_timer is not None:
            self.panel_timer.cancel()
        if self.run is not None:
            self.uncertain = self.run.uncertain
            self.followers = self.run.followers
            self.reason = self.reason or self.run.reason
            self.run = None
        error = None if task.cancelled() else task.exception()
        self.phase = "failed" if error is not None else "stopped"
        if error is not None:
            self.reason = self.reason or (
                "viewport_mismatch" if isinstance(error, ViewportMismatch) else "unavailable"
            )


class ActionController:
    """Internal controller boundary for one explicitly reviewed local cohort."""

    def __init__(self, manager: ProfileManager) -> None:
        self._manager = manager
        self._attempt: _Attempt | None = None
        self._closed = False

    async def prepare(
        self,
        principal: Principal | None,
        session_hash: str | None,
        *,
        leader_id: str,
        origin: str,
        followers: tuple[tuple[BrowserSession, Page], ...],
        headless: bool = False,
        require_panel: bool = False,
    ) -> str | None:
        if principal is None or session_hash is None or not 1 <= len(followers) <= 3:
            return None
        ids = tuple(session.profile_id for session, _ in followers)
        if not leader_id or len({leader_id, *ids}) != 1 + len(ids):
            return None
        try:
            origin = _reviewed_origin(origin)
            authority = await ActionSyncAuthority.authenticate(
                self._manager.storage, self._manager.lease_holder, principal, session_hash
            )
        except (ActionSyncUnavailable, OSError):
            return None
        previous = self._attempt
        if (
            authority is None
            or self._closed
            or (previous is not None and previous.task is not None and not previous.task.done())
        ):
            return None
        attempt = _Attempt(uuid4().hex, authority, leader_id, ids, origin)
        if require_panel:
            attempt.observe_panel()
        task = asyncio.create_task(
            self._serve(attempt, principal, session_hash, origin, followers, headless),
            name="reviewed-action-controller",
        )
        self._attempt = attempt
        attempt.task = task
        task.add_done_callback(attempt.finished)
        return attempt.id

    async def _owned(
        self, principal: Principal | None, session_hash: str | None, session_id: str
    ) -> _Attempt | None:
        attempt = self._attempt
        if (
            attempt is None
            or attempt.id != session_id
            or not attempt.authority.matches_request(principal, session_hash)
        ):
            return None
        if not await attempt.authority.is_authenticated() or self._attempt is not attempt:
            return None
        task = attempt.task
        if task is not None and task.done() and attempt.phase not in ("stopped", "failed"):
            attempt.finished(task)
        return attempt

    async def status(
        self, principal: Principal | None, session_hash: str | None, session_id: str
    ) -> ControllerStatus | None:
        attempt = await self._owned(principal, session_hash, session_id)
        if attempt is None:
            return None
        if attempt.panel_timer is not None:
            attempt.observe_panel()
        run = attempt.run
        draining = run is not None and run.draining.is_set()
        return ControllerStatus(
            attempt.id,
            "draining" if draining else attempt.phase,
            attempt.leader_id,
            attempt.follower_ids,
            attempt.binding,
            attempt.origin,
            attempt.reason or (run.reason if draining and run is not None else None),
            attempt.uncertain or (run is not None and run.uncertain),
            run.followers if run is not None else attempt.followers,
        )

    async def start(
        self,
        principal: Principal | None,
        session_hash: str | None,
        session_id: str,
        *,
        binding: CaptureBinding,
    ) -> bool:
        attempt = await self._owned(principal, session_hash, session_id)
        if (
            attempt is None
            or attempt.phase != "paused"
            or attempt.binding != binding
            or attempt.run is None
            or attempt.run.draining.is_set()
            or self._closed
        ):
            return False
        attempt.phase = "starting"
        attempt.start_requested.set()
        return True

    async def stop(
        self,
        principal: Principal | None,
        session_hash: str | None,
        session_id: str,
        *,
        pause: bool = False,
    ) -> bool:
        attempt = await self._owned(principal, session_hash, session_id)
        if attempt is None:
            return False
        attempt.request_stop("paused" if pause else "requested")
        return True

    def begin_shutdown(self) -> None:
        self._closed = True
        if self._attempt is not None:
            self._attempt.request_stop("shutdown")

    async def shutdown(self) -> None:
        self.begin_shutdown()
        if self._attempt is not None and self._attempt.task is not None:
            # A canceled waiter cannot leave the shared database behind a live drain.
            # asyncio.wait treats an intentionally canceled preparation as completed.
            await _drain_cleanup(asyncio.create_task(asyncio.wait((self._attempt.task,))))

    async def _serve(
        self,
        attempt: _Attempt,
        principal: Principal,
        session_hash: str,
        origin: str,
        followers: tuple[tuple[BrowserSession, Page], ...],
        headless: bool,
    ) -> None:
        async with self._manager.prepare_action_capture(
            principal, session_hash, profile_id=attempt.leader_id, origin=origin, headless=headless
        ) as prepared:
            if attempt.panel_timer is not None and any(
                session.context.pages != [page] for session, page in followers
            ):
                raise ActionSyncUnavailable()
            run = await prepared.prepare(prepared.binding, followers)
            attempt.run = run
            if attempt.phase == "draining":
                run.stop_accepting()
                await run.stopped.wait()
                return
            attempt.binding = prepared.binding
            attempt.phase = "paused"
            signals = (
                asyncio.create_task(attempt.start_requested.wait()),
                asyncio.create_task(run.stopped.wait()),
            )
            try:
                await asyncio.wait(signals, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for signal in signals:
                    signal.cancel()
                await asyncio.gather(*signals, return_exceptions=True)
            if attempt.phase == "starting" and not run.stopped.is_set():
                started = await prepared.start()
                if not await attempt.authority.is_authenticated():
                    attempt.request_stop("authority_lost")
                elif started and attempt.phase == "starting" and not run.stopped.is_set():
                    attempt.phase = "running"
                else:
                    attempt.request_stop(run.reason or "unavailable")
            await run.stopped.wait()
