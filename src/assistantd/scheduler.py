"""One deadline loop for everything time-driven (spec §9.1): reminders, monitors, jobs."""

import asyncio
import logging
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Protocol, runtime_checkable

from .timeutil import utc_now

log = logging.getLogger(__name__)

# A handler that leaves its deadline in the past must not turn the loop into a busy loop.
MIN_SLEEP_SECONDS = 0.01


@runtime_checkable
class DueHandler(Protocol):
    def next_due(self) -> datetime | None: ...

    async def fire_due(self, now: datetime) -> None: ...


class Scheduler:
    def __init__(
        self,
        handlers: Sequence[DueHandler],
        *,
        now: Callable[[], datetime] = utc_now,
        max_sleep_seconds: float = 60.0,
    ) -> None:
        self._handlers = list(handlers)
        self._now = now
        self._max_sleep_seconds = max_sleep_seconds
        # Loop time until which a handler that raised is neither asked nor fired.
        self._left_alone: list[float | None] = [None] * len(self._handlers)
        self._wake = asyncio.Event()
        self._stopped = False

    def wake(self) -> None:
        """Ask for a new look at the deadlines; call whenever one may have moved.

        Call it from the thread of the event loop: a wake from another thread would set the
        flag but could not interrupt the wait.
        """
        self._wake.set()

    def stop(self) -> None:
        """End `run()`. Final: a scheduler does not run twice."""
        self._stopped = True
        self._wake.set()

    async def tick(self, now: datetime | None = None) -> float | None:
        """Fire every handler whose deadline has passed; return the seconds until the earliest one.

        A handler that raised is left alone for `max_sleep_seconds` and takes no part in the ticks
        until then, so one broken handler can neither spin the loop nor hold back the others.
        """
        current = self._now() if now is None else now
        clock = asyncio.get_running_loop().time()
        earliest: datetime | None = None
        for index, handler in enumerate(self._handlers):
            until = self._left_alone[index]
            if until is not None and until > clock:
                continue
            due = self._deadline(handler, index)
            if due is not None and due <= current:
                try:
                    await handler.fire_due(current)
                except Exception:
                    log.exception("scheduler handler %s failed", type(handler).__name__)
                    self._leave_alone(index)
                    continue
                due = self._deadline(handler, index)
            if due is not None and (earliest is None or due < earliest):
                earliest = due
        if earliest is None:
            return None
        return max(0.0, (earliest - current).total_seconds())

    async def run(self) -> None:
        """Serve the handlers until `stop()`; a `wake()` cuts the wait for the next deadline short.

        Sleeps are capped so that a clock jump or a suspended laptop is noticed within
        max_sleep_seconds even when the next deadline is far away.
        """
        while not self._stopped:
            self._wake.clear()
            delay = await self.tick()
            # A wake raised while the tick ran means a deadline read earlier in the tick may be
            # stale: it earns one more look, after the minimum pause. Every wait is entered with
            # the event clear, so a handler that wakes on each of its attempts can neither spin
            # the loop nor starve everything else on it, and no wake is ever dropped.
            woken = self._wake.is_set()
            self._wake.clear()
            again_in = self._left_alone_for()
            if not woken and delay is None and again_in is None:
                await self._wake.wait()
                continue
            waits = [self._max_sleep_seconds, *(x for x in (delay, again_in) if x is not None)]
            pause = MIN_SLEEP_SECONDS if woken else max(min(waits), MIN_SLEEP_SECONDS)
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=pause)
            except TimeoutError:
                pass

    def _deadline(self, handler: DueHandler, index: int) -> datetime | None:
        try:
            return handler.next_due()
        except Exception:
            log.exception("scheduler handler %s could not report its deadline", type(handler).__name__)
            self._leave_alone(index)
            return None

    def _leave_alone(self, index: int) -> None:
        self._left_alone[index] = asyncio.get_running_loop().time() + self._max_sleep_seconds

    def _left_alone_for(self) -> float | None:
        """Seconds until the first handler that raised may be asked again."""
        clock = asyncio.get_running_loop().time()
        waits = [until - clock for until in self._left_alone if until is not None and until > clock]
        return min(waits) if waits else None
