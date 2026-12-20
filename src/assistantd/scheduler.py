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
        self._wake = asyncio.Event()
        self._stopped = False
        self._retry_later = False

    def wake(self) -> None:
        """Ask the loop to read the deadlines again; call whenever one may have moved."""
        self._wake.set()

    def stop(self) -> None:
        self._stopped = True
        self._wake.set()

    async def tick(self, now: datetime | None = None) -> float | None:
        """Fire every handler whose deadline has passed; return the seconds until the earliest one.

        A handler whose call raised is left out of this tick's wait, so one broken handler cannot
        make the loop spin: `run` comes back to it with a later tick, or after `max_sleep_seconds`
        when nothing else is due.
        """
        current = self._now() if now is None else now
        earliest: datetime | None = None
        self._retry_later = False
        for handler in self._handlers:
            due = self._deadline(handler)
            if due is not None and due <= current:
                try:
                    await handler.fire_due(current)
                except Exception:
                    log.exception("scheduler handler %s failed", type(handler).__name__)
                    self._retry_later = True
                    continue
                due = self._deadline(handler)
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
        looked_again = False
        while not self._stopped:
            self._wake.clear()
            delay = await self.tick()
            if self._stopped:
                break
            if self._wake.is_set() and not looked_again:
                # A handler asked for a new look while the tick ran, so a deadline read before it
                # may be stale. Granted once in a row, and the waits below are always entered
                # with the event clear: wait_for() on a set event returns at once without a
                # single turn to the event loop, which would starve everything else on it.
                self._wake.clear()
                looked_again = True
                await asyncio.sleep(0)
                continue
            looked_again = False
            self._wake.clear()                  # the wake spent on the extra look is not waited for
            if delay is None and not self._retry_later:
                await self._wake.wait()
                continue
            if delay is None:
                pause = self._max_sleep_seconds            # nothing due: retry the failure later
            else:
                pause = min(max(delay, MIN_SLEEP_SECONDS), self._max_sleep_seconds)
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=pause)
            except TimeoutError:
                pass

    def _deadline(self, handler: DueHandler) -> datetime | None:
        try:
            return handler.next_due()
        except Exception:
            log.exception("scheduler handler %s could not report its deadline", type(handler).__name__)
            self._retry_later = True
            return None
