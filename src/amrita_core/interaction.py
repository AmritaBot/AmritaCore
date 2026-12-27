"""Session-level interaction for a running chat turn.

This module replaces the reverse-stream ("peer input") path with an explicit
per-turn inbox:

- :meth:`InteractionInbox.offer` parks one pending user message. The slot is
  single: offering while occupied *replaces* the entry and returns the
  displaced handle so the caller can restore the text it held. A queue was
  deliberately rejected — with more than one entry, "which bubble is this?"
  and "which one did revoke remove?" stop having a single answer.
- :meth:`InteractionInbox.revoke` removes a pending message, distinguishing
  "never queued / already revoked" from "the run already took it".
- :meth:`InteractionInbox.request_stop` ends the turn. ``graceful`` parks the
  interpreter on a suspend point the workflow declared and only then sets the
  stop flag, so the workflow's wind-down and context commit still run;
  ``immediate`` cancels the turn task.

Messages are appended to the context as plain ``user`` messages — no prefix or
marker — with :attr:`~amrita_core.types.message.Message.metadata` carrying the
source. That field is excluded from serialization, so provider payloads and
persisted memory never see it.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from amrita_sense.exceptions import StreamStateError
from amrita_sense.logging import logger

from amrita_core.contents import MessageMetadataPayload, MessageWithMetadata

if TYPE_CHECKING:
    from amrita_sense.streaming import SuspendObjectStream

__all__ = [
    "DEFAULT_GRACEFUL_TIMEOUT",
    "MAX_BACKLOG",
    "InteractionInbox",
    "InteractionMetadata",
    "InteractionSpec",
    "OfferResult",
    "PendingInput",
    "RevokeStatus",
    "StopMode",
    "StopResult",
]

# Escalate a graceful stop to immediate when no suspend point is reached.
DEFAULT_GRACEFUL_TIMEOUT = 10.0

# Bounded backlog for legacy send_to_producer items between drains.
MAX_BACKLOG = 256


class StopMode(str, Enum):
    """How a turn should end."""

    IMMEDIATE = "immediate"
    GRACEFUL = "graceful"


class RevokeStatus(str, Enum):
    """Outcome of :meth:`InteractionInbox.revoke`."""

    REVOKED = "revoked"
    # Never queued, or already revoked.
    NOT_FOUND = "not_found"
    # The run already took the message; only editing can change it now.
    TOO_LATE = "too_late"


class InteractionMetadata(MessageMetadataPayload):
    """Snapshot of one opted-in input, correlated by id across events."""

    id: str
    source: str
    content: Any
    metadata: dict[str, Any] | None
    created_at: float
    consumed_at: float | None


@dataclass(frozen=True)
class PendingInput:
    """One offered message."""

    id: str
    content: Any
    source: str = "user"
    metadata: dict[str, Any] | None = None
    created_at: float = field(default_factory=time.time)
    send_notice: bool = False

    def context_metadata(self) -> dict[str, Any]:
        """Metadata attached to the context message."""
        meta: dict[str, Any] = {"source": self.source, "offered_at": self.created_at}
        if self.metadata:
            meta.update(self.metadata)
        return meta


@dataclass(frozen=True)
class OfferResult:
    """Result of :meth:`InteractionInbox.offer`."""

    handle: PendingInput
    # The message this one displaced, if the slot was occupied.
    replaced: PendingInput | None = None
    # False when the turn already finished or is stopping; not deliverable.
    accepted: bool = True
    reason: str = ""


@dataclass(frozen=True)
class StopResult:
    """Result of :meth:`InteractionInbox.request_stop`."""

    accepted: bool
    mode: StopMode
    # True only when the interpreter was confirmed to be parked at a point.
    parked: bool = False
    reason: str = ""
    latency: float = 0.0

    def to_public(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "mode": self.mode.value,
            "parked": self.parked,
            "reason": self.reason,
            "latency": round(self.latency, 3),
        }


@dataclass(frozen=True)
class InteractionSpec:
    """Suspend points a workflow offers for a graceful stop.

    ``points`` names the node tags that may be used. An empty spec means the
    workflow cannot be stopped gracefully — the honest answer for a workflow
    with no safe boundary. The interpreter only blocks at a tagged node when
    the consumer armed exactly that tag, so a workflow cannot pretend to have
    a point its graph does not contain.
    """

    points: tuple[str, ...] = ()
    boundary: str = ""

    @property
    def graceful(self) -> bool:
        return bool(self.points)


class InteractionInbox:
    """The pending interaction state of one turn.

    Bound to a ``ChatObject`` (one per turn), so a stop signal can only ever
    reach the turn it was armed on. The inbox itself never touches Sense
    internals: it only arms ``wait_to_suspend`` on the turn's stream and
    resumes it afterwards.
    """

    def __init__(
        self,
        stream: SuspendObjectStream[Any] | None = None,
        *,
        session_id: str = "",
        spec: InteractionSpec | None = None,
        graceful_timeout: float = DEFAULT_GRACEFUL_TIMEOUT,
        cancel_turn: Callable[[], bool | None] | None = None,
        is_active: Callable[[], bool] | None = None,
    ) -> None:
        self._stream = stream
        self._session_id = session_id
        self.spec = spec or InteractionSpec()
        self._graceful_timeout = graceful_timeout
        self._cancel_turn = cancel_turn
        self._is_active = is_active
        self._cancel_in_flight: Callable[[str], int] | None = None

        self._lock = asyncio.Lock()
        self._handle: PendingInput | None = None
        self._taken_ids: set[str] = set()
        self._backlog: deque[PendingInput] = deque(maxlen=MAX_BACKLOG)
        self._notices: deque[InteractionMetadata] = deque()
        self._notice_task: asyncio.Task[None] | None = None

        self._stop_mode: StopMode | None = None
        self._stop_requested = False
        self._finished = False
        self._stopped: asyncio.Event = asyncio.Event()
        self._waiter: asyncio.Task[None] | None = None

    # Public state

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def stop_mode(self) -> StopMode | None:
        return self._stop_mode

    @property
    def stop_requested(self) -> bool:
        return self._stop_requested

    @property
    def finished(self) -> bool:
        return self._finished

    def has_pending(self) -> bool:
        """Whether a drain would produce at least one message."""
        return self._handle is not None or bool(self._backlog)

    # Offering / revoking

    async def offer(
        self,
        content: Any,
        *,
        source: str = "user",
        metadata: dict[str, Any] | None = None,
        send_notice: bool = False,
    ) -> OfferResult:
        """Park one message, replacing any pending one.

        Set send_notice to expose this input and its metadata on the output
        stream when offered, replaced, revoked or inserted into context.
        """
        handle = PendingInput(
            id=uuid4().hex,
            content=content,
            source=source,
            # Keep opted-in event metadata consistent with the context even if
            # the caller later mutates the dictionary passed to offer().
            metadata=deepcopy(metadata) if send_notice else metadata,
            send_notice=send_notice,
        )
        async with self._lock:
            if self._finished:
                return OfferResult(
                    handle=handle, accepted=False, reason="no_active_run"
                )
            if self._stop_mode is not None:
                return OfferResult(handle=handle, accepted=False, reason="stopping")
            replaced = self._handle
            self._handle = handle
        if replaced is not None:
            self._notice("replaced", replaced)
        self._notice("offered", handle)
        return OfferResult(handle=handle, replaced=replaced)

    async def revoke(self, handle_id: str) -> RevokeStatus:
        async with self._lock:
            if self._handle is not None and self._handle.id == handle_id:
                removed = self._handle
                self._handle = None
                self._notice("revoked", removed)
                return RevokeStatus.REVOKED
            if handle_id in self._taken_ids:
                return RevokeStatus.TOO_LATE
        return RevokeStatus.NOT_FOUND

    async def peek(self) -> PendingInput | None:
        async with self._lock:
            return self._handle

    def push_backlog(self, content: Any, *, source: str = "peer") -> None:
        """Queue a legacy reverse-stream item for the next drain.

        Kept separate from the single pending slot: the legacy path may deliver
        several messages before one boundary, and replacing them would lose
        input the old implementation appended in order.
        """
        if self._finished:
            return
        self._backlog.append(
            PendingInput(id=uuid4().hex, content=content, source=source)
        )

    def take_all(self) -> list[PendingInput]:
        """Atomically remove and return the pending message and backlog.

        The pending slot is drained first so an explicit user follow-up is seen
        before older reverse-stream items.
        """
        out: list[PendingInput] = []
        if self._handle is not None:
            self._taken_ids.add(self._handle.id)
            out.append(self._handle)
            self._handle = None
        while self._backlog:
            out.append(self._backlog.popleft())
        return out

    def notify_consumed(self, item: PendingInput, content: Any) -> None:
        """Report the actual message content only after a successful append."""
        self._notice("consumed", item, content)

    def _notice(self, event: str, item: PendingInput, content: Any = None) -> None:
        if not item.send_notice or self._stream is None or self._finished:
            return
        if len(self._notices) >= MAX_BACKLOG:
            logger.warning("Interaction notice backlog full; dropping notice")
            return
        consumed = event == "consumed"
        try:
            notice = InteractionMetadata(
                type="interaction",
                extra_type=event,
                id=item.id,
                source=item.source,
                content=deepcopy(content if consumed else item.content),
                metadata=deepcopy(item.metadata),
                created_at=item.created_at,
                consumed_at=time.time() if consumed else None,
            )
        except Exception:
            logger.warning("Could not snapshot interaction notice")
            return
        # A stream callback can itself offer input. Never wait on its callback
        # lock here; one sender preserves FIFO order and exits when idle.
        self._notices.append(notice)
        if self._notice_task is None or self._notice_task.done():
            self._notice_task = asyncio.create_task(self._send_notices())

    async def _send_notices(self) -> None:
        assert self._stream is not None
        while self._notices:
            notice = self._notices.popleft()
            try:
                await self._stream.yield_response(MessageWithMetadata("", notice))
            except Exception:
                logger.warning("Could not deliver interaction notice")

    async def flush_notices(self) -> None:
        """Give pending notices a bounded chance to reach the stream before EOF."""
        task = self._notice_task
        if task is None or task.done():
            return
        try:
            _, pending = await asyncio.wait({task}, timeout=1.0)
        finally:
            if not task.done():
                task.cancel()
                self._notices.clear()
        if pending:
            await asyncio.gather(task, return_exceptions=True)
            logger.warning("Timed out flushing interaction notices")

    # Stopping

    def attach_cancel_in_flight(self, callback: Callable[[str], int]) -> None:
        """Register the strategy's in-flight tool cancellation hook."""
        self._cancel_in_flight = callback

    def finish(self) -> None:
        """Mark the turn finished: reject offers and release a parked waiter."""
        if self._finished:
            return
        self._finished = True
        self._stopped.set()
        waiter = self._waiter
        self._waiter = None
        if waiter is not None and not waiter.done():
            waiter.cancel()
        self._resume()

    async def wait_stopped(self, timeout: float | None = None) -> bool:
        """Wait until the turn finishes; ``False`` on timeout."""
        try:
            await asyncio.wait_for(self._stopped.wait(), timeout)
        except asyncio.TimeoutError:
            return False
        return True

    async def request_stop(
        self, mode: StopMode | str = StopMode.GRACEFUL
    ) -> StopResult:
        """End the turn, gracefully when the workflow offers a suspend point."""
        started = time.monotonic()
        mode = StopMode(mode)
        if not self._active():
            return StopResult(
                accepted=False, mode=mode, reason="no_active_run", latency=0.0
            )
        if self._finished:
            return StopResult(
                accepted=False, mode=mode, reason="no_active_run", latency=0.0
            )
        if mode is StopMode.IMMEDIATE:
            async with self._lock:
                if self._finished:
                    return StopResult(
                        accepted=False, mode=mode, reason="no_active_run", latency=0.0
                    )
                if self._stop_mode is StopMode.IMMEDIATE:
                    return StopResult(
                        accepted=False,
                        mode=mode,
                        reason="already_stopping",
                        latency=time.monotonic() - started,
                    )
                return self._immediate("user_requested", started)

        deadline = started + self._graceful_timeout
        # Hold the lock only for state transitions, never across suspend waits.
        async with self._lock:
            if self._finished:
                return StopResult(
                    accepted=False, mode=mode, reason="no_active_run", latency=0.0
                )
            if self._stop_mode is not None:
                return StopResult(
                    accepted=False,
                    mode=mode,
                    reason="already_stopping",
                    latency=time.monotonic() - started,
                )
            if not self.spec.graceful or self._stream is None:
                return self._immediate("no_graceful_point", started)

            self._stop_mode = mode
            phase1_timeout = (
                self._graceful_timeout / 2
                if self._cancel_in_flight is not None
                else self._graceful_timeout
            )
            waiter = self._arm(timeout=phase1_timeout)

        parked = False
        tools_cancelled = False
        outcome = await self._await_park(waiter)
        if outcome == "conflict":
            # Stream owned by host suspend/resume; do not cancel or resume it.
            if self._stop_mode is StopMode.GRACEFUL:
                self._stop_mode = None
            return StopResult(
                accepted=False,
                mode=mode,
                reason="already_suspending",
                latency=time.monotonic() - started,
            )
        parked = outcome == "parked"

        if self._stop_mode is StopMode.IMMEDIATE:
            # Concurrent immediate stop already cancelled the waiter and turn.
            return StopResult(
                accepted=True,
                mode=StopMode.IMMEDIATE,
                reason="superseded",
                latency=time.monotonic() - started,
            )

        if not parked and not self._finished:
            # Cancel only this turn's in-flight calls so the round can reach its boundary.
            cancelled = 0
            if self._cancel_in_flight is not None:
                tools_cancelled = True
                cancelled = self._cancel_in_flight(
                    "The user asked this turn to end at the next safe point;"
                    " the running tool call was interrupted. Continue with"
                    " what you already have and do not repeat the work."
                )
            remaining = deadline - time.monotonic()
            if remaining > 0 and (cancelled or self._cancel_in_flight is not None):
                if cancelled:
                    logger.info(
                        f"Graceful stop cancelled {cancelled} running tool call(s)"
                        " to reach a boundary"
                    )
                outcome = await self._await_park(self._arm(timeout=remaining))
                if outcome == "conflict":
                    if self._stop_mode is StopMode.GRACEFUL:
                        self._stop_mode = None
                    return StopResult(
                        accepted=False,
                        mode=mode,
                        reason="already_suspending",
                        latency=time.monotonic() - started,
                    )
                parked = outcome == "parked"
                if self._stop_mode is StopMode.IMMEDIATE:
                    return StopResult(
                        accepted=True,
                        mode=StopMode.IMMEDIATE,
                        reason="superseded",
                        latency=time.monotonic() - started,
                    )

        latency = time.monotonic() - started
        if self._stop_mode is StopMode.IMMEDIATE:
            return StopResult(
                accepted=True,
                mode=StopMode.IMMEDIATE,
                reason="superseded",
                latency=latency,
            )
        if parked:
            return StopResult(accepted=True, mode=mode, parked=True, latency=latency)
        if self._finished:
            return StopResult(
                accepted=True, mode=mode, reason="turn_finished", latency=latency
            )
        return self._immediate(
            "graceful_timeout", started, cancel_tools=not tools_cancelled
        )

    # Internals

    def _active(self) -> bool:
        """Whether a turn is currently running (unknown counts as active)."""
        if self._is_active is not None:
            return self._is_active()
        return not self._finished

    def _immediate(
        self, reason: str, started: float, *, cancel_tools: bool = True
    ) -> StopResult:
        self._stop_mode = StopMode.IMMEDIATE
        self._stop_requested = True
        waiter = self._waiter
        self._waiter = None
        if waiter is not None and not waiter.done():
            waiter.cancel()
        self._resume()
        if cancel_tools and self._cancel_in_flight is not None:
            self._cancel_in_flight("The user stopped this turn immediately.")
        cancelled = True
        if self._cancel_turn is not None:
            cancelled = bool(self._cancel_turn())
        latency = time.monotonic() - started
        if not cancelled:
            return StopResult(
                accepted=False,
                mode=StopMode.IMMEDIATE,
                reason="no_active_run",
                latency=latency,
            )
        return StopResult(
            accepted=True,
            mode=StopMode.IMMEDIATE,
            reason=reason,
            latency=latency,
        )

    def _arm(self, *, timeout: float | None = None) -> asyncio.Task[None]:
        assert self._stream is not None
        effective_timeout = (
            self._graceful_timeout if timeout is None else max(timeout, 0.0)
        )
        waiter = asyncio.create_task(
            self._stream.wait_to_suspend(*self.spec.points, timeout=effective_timeout),
            name=f"amrita-stop:{self._session_id}",
        )
        self._waiter = waiter
        return waiter

    async def _await_park(self, waiter: asyncio.Task[None]) -> str:
        """Wait for the armed suspension.

        Returns ``"parked"`` when the interpreter reached the point,
        ``"conflict"`` when another waiter already owns the stream, and
        ``"timeout"`` otherwise. Releases the stream unless another waiter
        already owns it.
        """
        conflict = False
        try:
            await asyncio.wait({waiter})
            if waiter.cancelled():
                return "timeout"
            error = waiter.exception()
            if error is None:
                # Set before resuming so the loop condition sees it immediately.
                self._stop_requested = True
                return "parked"
            if isinstance(error, StreamStateError):
                conflict = True
                return "conflict"
            logger.info(
                "Graceful stop did not park"
                f" ({type(error).__name__}: {error!s}); escalating"
            )
            return "timeout"
        finally:
            self._release(waiter, resume=not conflict)

    def _release(
        self, waiter: asyncio.Task[None] | None, *, resume: bool = True
    ) -> None:
        if self._waiter is waiter:
            self._waiter = None
        if waiter is not None and not waiter.done():
            waiter.cancel()
        if resume:
            self._resume()

    def _resume(self) -> None:
        if self._stream is None:
            return
        try:
            self._stream.resume()
        except Exception:  # resuming must never mask the stop result
            logger.opt(exception=True).warning("Resuming the suspended stream failed")
