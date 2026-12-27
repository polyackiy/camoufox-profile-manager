"""Manager-owned action queues and teardown for explicitly prepared browsers.

All entry points are internal. A prepared cohort needs a trusted capture gate,
exact browser sessions, and manager-supplied authorization and playback adapters.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal, Protocol

from .action_capture import MAX_SCROLL_MOVEMENT, CaptureRejected

if TYPE_CHECKING:
    from .browser_session import BrowserSession

StopReason = Literal[
    "requested",
    "browser_closed",
    "authority_lost",
    "capture_rejected",
    "overflow",
    "deadline",
    "dispatch_failed",
    "browser_changed",
    "channel_closed",
]


@dataclass(frozen=True, slots=True)
class FollowerStatus:
    """Transport sequence numbers only. Acknowledgement says nothing about site state."""

    profile_id: str
    last_acknowledged: int = 0
    in_flight: int | None = None
    uncertain: bool = False


@dataclass(frozen=True, slots=True)
class Click:
    sequence: int
    x: int
    y: int


@dataclass(frozen=True, slots=True)
class Scroll:
    sequence: int
    x: int
    y: int
    delta_mode: Literal[0, 1]
    before: tuple[float, float]
    after: tuple[float, float]
    size: tuple[int, int, int, int]
    rect: tuple[int, int, int, int]
    expires_ms: float


Action = Click | Scroll
SendAction = Callable[[], Awaitable[None]]
PrepareAction = Callable[[Action], Awaitable[SendAction]]
Authorize = Callable[[tuple["BrowserSession", ...]], Awaitable[bool]]
Target = tuple["BrowserSession", PrepareAction]


@dataclass(slots=True)
class _Pending:
    action: Action
    deadline: float

    def can_extend(self, item: Action) -> bool:
        first = self.action
        if not isinstance(first, Scroll) or not isinstance(item, Scroll):
            return False
        if (
            item.sequence != first.sequence + 1
            or (item.x, item.y, item.delta_mode) != (first.x, first.y, first.delta_mode)
            or item.rect != first.rect
            or item.size != first.size
            or item.before != first.after
        ):
            return False
        for start, middle, end in zip(first.before, first.after, item.after, strict=True):
            if abs(end - start) > MAX_SCROLL_MOVEMENT:
                return False
            if not (start == middle == end or start < middle < end or start > middle > end):
                return False
        return True


class _FollowerQueue:
    """Only the unclaimed tail can change. One event-loop turn admits the whole cohort."""

    def __init__(self, capacity: int) -> None:
        self.items = asyncio.Queue[_Pending | None](capacity)
        self.tail: _Pending | None = None

    def can_accept(self, item: Action) -> bool:
        return not self.items.full() or (self.tail is not None and self.tail.can_extend(item))

    def append(self, item: Action, deadline: float) -> None:
        tail = self.tail
        if tail is not None and tail.can_extend(item):
            first = tail.action
            assert isinstance(first, Scroll) and isinstance(item, Scroll)
            # Retain both original expiry clocks and the first reviewed position.
            tail.action = replace(first, sequence=item.sequence, after=item.after)
            return
        self.tail = _Pending(item, deadline)
        self.items.put_nowait(self.tail)

    async def take(self) -> _Pending | None:
        entry = await self.items.get()
        if entry is self.tail:
            self.tail = None
        return entry

    def close(self) -> None:
        self.tail = None
        while not self.items.empty():
            self.items.get_nowait()
        self.items.put_nowait(None)


class CaptureInput(Protocol):
    def accept(self, value: dict, proof: str) -> dict: ...

    def stop(self) -> None: ...


class ActionSync:
    """Reserve one cohort within the manager's existing browser leases.

    All calls belong to the browser manager's event loop. Target preflight
    may wait but cannot send input. Its returned callable starts the reviewed
    transport command at invocation, with no intervening asynchronous preflight.
    The returned awaitable settles only when the command can send no more input.
    The authorization adapter checks the whole cohort in one decision. The
    send boundary must confirm that the reviewed tab and geometry are current.
    """

    def __init__(self, is_current: Callable[[BrowserSession], bool]) -> None:
        self._is_current = is_current
        self._run: ActionRun | None = None

    def prepare(
        self,
        capture: CaptureInput,
        leader: BrowserSession,
        targets: tuple[Target, ...],
        authorize: Authorize,
        *,
        dispatch_timeout: float = 5,
        queue_capacity: int = 8,
    ) -> ActionRun:
        if self._run is not None and not self._run.stopped.is_set():
            raise RuntimeError("An action synchronization session already owns the browser cohort")
        sessions = (leader, *(target for target, _ in targets))
        if (
            not 1 <= len(targets) <= 3
            or len({session.profile_id for session in sessions}) != len(sessions)
            or not all(self._is_current(session) for session in sessions)
            or not 1 <= queue_capacity <= 32
            or not math.isfinite(dispatch_timeout)
            or not 0 < dispatch_timeout <= 15
        ):
            raise ValueError("Invalid browser cohort or dispatch limits")
        self._run = ActionRun(
            capture,
            sessions,
            targets,
            self._is_current,
            authorize,
            dispatch_timeout,
            queue_capacity,
            self._release,
        )
        return self._run

    def _release(self, run: ActionRun) -> None:
        if self._run is run:
            self._run = None

    def for_browser(self, session: BrowserSession) -> ActionRun | None:
        run = self._run
        if run is not None and any(member is session for member in run.sessions):
            return run
        return None


class ActionRun:
    """A single generation. A new run requires a fresh reviewed capture gate."""

    def __init__(
        self,
        capture: CaptureInput,
        sessions: tuple[BrowserSession, ...],
        targets: tuple[Target, ...],
        is_current: Callable[[BrowserSession], bool],
        authorize: Authorize,
        dispatch_timeout: float,
        capacity: int,
        release: Callable[[ActionRun], None],
    ) -> None:
        self.sessions = sessions
        self._capture = capture
        self._targets = targets
        self._is_current = is_current
        self._authorize = authorize
        self._timeout = dispatch_timeout
        self._release = release
        self._queues = [_FollowerQueue(capacity) for _ in targets]
        self._workers: set[asyncio.Task[None]] = set()
        self._operations: set[asyncio.Task[None]] = set()
        self._followers = {
            session.profile_id: FollowerStatus(session.profile_id) for session, _ in targets
        }
        self._state: Literal["paused", "starting", "running", "draining", "stopped"] = "paused"
        self.reason: StopReason | None = None
        self.uncertain = False
        self.draining = asyncio.Event()
        self.stopped = asyncio.Event()

    @property
    def followers(self) -> tuple[FollowerStatus, ...]:
        return tuple(self._followers.values())

    def _mark_uncertain(self, profile_id: str) -> None:
        self.uncertain = True
        self._followers[profile_id] = replace(self._followers[profile_id], uncertain=True)

    def _current(self) -> bool:
        return all(self._is_current(session) for session in self.sessions)

    @property
    def running(self) -> bool:
        return self._state == "running"

    async def start(self) -> bool:
        if self._state != "paused":
            return False
        self._state = "starting"
        deadline = asyncio.get_running_loop().time() + self._timeout
        operation = self._own(self._check_start(), name="action-sync-admission")
        try:
            done, _ = await asyncio.wait((operation,), timeout=self._timeout)
        except asyncio.CancelledError:
            self.stop_accepting()
            raise
        if not done or asyncio.get_running_loop().time() >= deadline:
            self.stop_accepting("deadline")
            return False
        if self._state != "starting":
            return False
        if not self._current():
            self.stop_accepting("browser_changed")
            return False
        self._state = "running"
        for target, queue in zip(self._targets, self._queues, strict=True):
            worker = asyncio.create_task(self._work(target, queue), name="action-sync-follower")
            self._workers.add(worker)
            worker.add_done_callback(self._worker_done)
        return True

    async def _check_start(self) -> None:
        try:
            if self._state != "starting":
                return
            if not await self._authorize(self.sessions):
                self.stop_accepting("authority_lost")
                return
        except Exception:
            self.stop_accepting("authority_lost")

    def submit(self, value: dict, proof: str) -> bool:
        if self._state != "running":
            return False
        if not self._current():
            self.stop_accepting("browser_changed")
            return False
        try:
            accepted = self._capture.accept(value, proof)
        except CaptureRejected:
            self.stop_accepting("capture_rejected")
            return False
        coordinates = (accepted["sequence"], accepted["x"], accepted["y"])
        if accepted["kind"] == "scroll":
            before_x, before_y = accepted["scroll_before"]
            after_x, after_y = accepted["scroll_after"]
            width, height, scroll_width, scroll_height = accepted["scroll_size"]
            left, top, rect_width, rect_height = accepted["scroll_rect"]
            item: Action = Scroll(
                *coordinates,
                accepted["delta_mode"],
                (before_x, before_y),
                (after_x, after_y),
                (width, height, scroll_width, scroll_height),
                (left, top, rect_width, rect_height),
                (time.time() + self._timeout) * 1000,
            )
        else:
            item = Click(*coordinates)
        deadline = asyncio.get_running_loop().time() + self._timeout
        if not all(queue.can_accept(item) for queue in self._queues):
            self.stop_accepting("overflow")
            return False
        for queue in self._queues:
            queue.append(item, deadline)
        return True

    async def _apply(self, target: Target, item: Action, deadline: float) -> None:
        if self._state != "running":
            return
        session, prepare = target
        # A failed check must revoke admission before another ready worker
        # can send. No transport command has been attempted at this point.
        failure: StopReason = "dispatch_failed"
        try:
            send = await prepare(item)
            if self._state != "running":
                return
            failure = "authority_lost"
            if not await self._authorize(self.sessions):
                self.stop_accepting(failure)
                return
            if self._state != "running":
                return
            failure = "browser_changed"
            if not self._current():
                self.stop_accepting(failure)
                return
        except asyncio.CancelledError:
            self.stop_accepting(failure)
            raise
        except Exception:
            self.stop_accepting(failure)
            return
        if asyncio.get_running_loop().time() >= deadline:
            self.stop_accepting("deadline")
            return
        # From here the adapter may have dispatched a command. Its return is
        # the only completion acknowledgement, even when a waiter times out.
        profile_id = session.profile_id
        self._followers[profile_id] = replace(self._followers[profile_id], in_flight=item.sequence)
        try:
            await send()
        except BaseException:
            self._mark_uncertain(profile_id)
            # Fence other followers before yielding to the task's done callback.
            self.stop_accepting("dispatch_failed")
            raise
        else:
            self._followers[profile_id] = replace(
                self._followers[profile_id], last_acknowledged=item.sequence
            )
        finally:
            self._followers[profile_id] = replace(self._followers[profile_id], in_flight=None)

    async def _work(self, target: Target, queue: _FollowerQueue) -> None:
        while (waiting := await queue.take()) is not None:
            item, deadline = waiting.action, waiting.deadline
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                self.stop_accepting("deadline")
                return
            operation = self._own(self._apply(target, item, deadline), name="action-sync-send")
            done, _ = await asyncio.wait((operation,), timeout=remaining)
            if not done:
                profile_id = target[0].profile_id
                if self._followers[profile_id].in_flight is not None:
                    self._mark_uncertain(profile_id)
                self.stop_accepting("deadline")
            try:
                await asyncio.shield(operation)
            except Exception:
                # The done callback stops the cohort and records uncertainty.
                return

    def _own(self, operation: Coroutine[None, None, None], *, name: str) -> asyncio.Task[None]:
        task = asyncio.create_task(operation, name=name)
        self._operations.add(task)
        task.add_done_callback(self._operation_done)
        return task

    def _operation_done(self, operation: asyncio.Task[None]) -> None:
        self._operations.discard(operation)
        if operation.cancelled() or operation.exception() is not None:
            self.uncertain = True
            self.stop_accepting("dispatch_failed")
        self._finish_if_drained()

    def _worker_done(self, worker: asyncio.Task[None]) -> None:
        self._workers.discard(worker)
        if worker.cancelled() or worker.exception() is not None:
            self.uncertain = True
            self.stop_accepting("dispatch_failed")
        self._finish_if_drained()

    def _finish_if_drained(self) -> None:
        if self._state == "draining" and not self._workers and not self._operations:
            self._state = "stopped"
            self._release(self)
            self.stopped.set()

    def stop_accepting(self, reason: StopReason = "requested") -> None:
        """Invalidate input and discard waiting actions before yielding control."""
        if self._state in ("draining", "stopped"):
            return
        self.reason = reason
        self._state = "draining"
        self._capture.stop()
        self.draining.set()
        for queue in self._queues:
            queue.close()
        self._finish_if_drained()

    def stop_for_recovery(self) -> None:
        """Closing a transport can interrupt a send whose outcome is unknown."""
        for follower in self.followers:
            if follower.in_flight is not None:
                self._mark_uncertain(follower.profile_id)
        self.stop_accepting()

    async def stop(self, *, timeout: float) -> bool:
        """Wait for owned dispatches. Timeout or caller cancellation keeps ownership."""
        self.stop_accepting()
        if self.stopped.is_set():
            return True
        try:
            await asyncio.wait_for(self.stopped.wait(), timeout)
        except asyncio.TimeoutError:
            return self.stopped.is_set()
        return True
