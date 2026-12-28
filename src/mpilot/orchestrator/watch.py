"""The driver's heartbeat (P3-05b; SPEC §10.1): keeps the lease, and stops the work at hand when
the run was cancelled, the lease was lost or the time is up.

It runs beside the handlers in the driver's event loop, so it also beats during a long tool
call, a wait for an approval and the teardown. Handlers must therefore not block the loop
(blocking work goes to a thread, C4).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from types import TracebackType
from typing import Any, Final, Self

from mpilot.core.clock import Clock
from mpilot.core.errors import BudgetExceededError, CancelRequestedError, LeaseLostError
from mpilot.models.coordination import Lease
from mpilot.orchestrator.base import RunStore

logger = logging.getLogger(__name__)

#: How often requests from other processes are looked for (a read; the lease is renewed less often).
POLL_S: Final = 1.0
#: How long stopped work gets to clean up before the driver goes on without it.
GRACE_S: Final = 60.0


def _no_check() -> None:
    return None


class LeaseWatch:
    """`async with LeaseWatch(...) as watch`, then every piece of work goes through `run`."""

    def __init__(
        self,
        store: RunStore,
        lease: Lease,
        *,
        clock: Clock,
        ttl_s: float,
        poll_s: float = POLL_S,
        grace_s: float = GRACE_S,
    ) -> None:
        self._store = store
        self._lease = lease
        self._clock = clock
        self._ttl_s = ttl_s
        self._tick_s = min(poll_s, ttl_s / 3)
        self._grace_s = grace_s
        self._renewed = clock.monotonic()  # the lease was taken just now
        self._check: Callable[[], None] = _no_check
        self._interrupt: asyncio.Future[Exception] | None = None
        self._beat: asyncio.Task[None] | None = None
        #: Another process drives the run now: write nothing, touch nothing of its.
        self.lost: LeaseLostError | None = None
        self._cancelled: CancelRequestedError | None = None

    async def __aenter__(self) -> Self:
        self._beat = asyncio.create_task(self._beats(), name=f"lease of {self._lease.run_id}")
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._beat is not None:
            self._beat.cancel()
            await asyncio.wait({self._beat})

    async def run[T](
        self, work: Callable[[], Awaitable[T]], *, check: Callable[[], None] | None = None
    ) -> T:
        """The result of `work()`, unless something stops it first: `CancelRequestedError`,
        `LeaseLostError`, or what `check` raises (the time cap; asked before the start and on
        every beat). The work is then cancelled and has ended, or had its grace period, when
        this raises. The same holds if the caller itself is cancelled."""
        check = check or _no_check
        if stopped := self.lost or self._cancelled:
            raise stopped
        check()

        async def body() -> T:
            return await work()

        self._interrupt = asyncio.get_running_loop().create_future()
        self._check = check
        task = asyncio.create_task(body())
        try:
            either: set[asyncio.Future[Any]] = {task, self._interrupt}
            await asyncio.wait(either, return_when=asyncio.FIRST_COMPLETED)
            if not task.done():
                raise self._interrupt.result()
            if task.cancelled():
                raise RuntimeError("the work cancelled itself")
            return task.result()
        finally:
            self._interrupt, self._check = None, _no_check
            if not task.done():
                task.cancel()
                await self.ended(task)

    def still_ours(self) -> bool:
        """Ask the store whether this process still holds the lease."""
        if self.lost is None:
            try:
                self._store.renew_lease(self._lease, ttl_s=self._ttl_s)
            except LeaseLostError as exc:
                self.lost = exc
        return self.lost is None

    async def ended[T](self, task: asyncio.Task[T]) -> None:
        """Wait for cancelled work to clean up, but not longer than the grace period."""
        await asyncio.wait({task}, timeout=self._grace_s)
        if not task.done():
            logger.error("stopped work did not end in %s s; going on without it", self._grace_s)
        elif not task.cancelled() and (error := task.exception()) is not None:
            logger.warning("stopped work failed while ending", exc_info=error)

    def _stop(self, why: Exception) -> None:
        if self._interrupt is not None and not self._interrupt.done():
            self._interrupt.set_result(why)

    async def _beats(self) -> None:
        while True:
            await asyncio.sleep(self._tick_s)
            try:
                self._look()
            except LeaseLostError as exc:
                self.lost = exc
                self._stop(exc)
                return
            except BudgetExceededError as exc:
                self._stop(exc)
            except Exception:  # a busy or failing database: the next beat tries again
                logger.warning("could not renew the lease of %s", self._lease.run_id, exc_info=True)

    def _look(self) -> None:
        now = self._clock.monotonic()
        if now - self._renewed + self._tick_s > self._ttl_s / 3:
            control = self._store.renew_lease(self._lease, ttl_s=self._ttl_s).control
            self._renewed = now
        else:
            control = self._store.control(self._lease.run_id)
        if control.cancel_requested:
            self._cancelled = CancelRequestedError(control.cancel_reason or "cancelled")
            self._stop(self._cancelled)
        self._check()
