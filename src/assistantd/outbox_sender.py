"""Outbox sender (spec §10.4, §11.3): delivers queued messages one by one, retries, keeps dead letters."""

import asyncio
import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta

from .audit import AuditLogger
from .channels.base import DeliveryError, OutboxTransport
from .scheduler import DueHandler, Scheduler
from .store.db import Database
from .store.outbox import OutboxMessage, OutboxRepo
from .timeutil import utc_now

log = logging.getLogger(__name__)

RETRY_BASE_SECONDS = 5.0
RETRY_MAX_SECONDS = 3600.0
NO_TRANSPORT = "no transport"
# A desktop notification is of no use once it is late: one attempt, then dead.
SINGLE_ATTEMPT_CHANNELS = frozenset({"desktop"})


def retry_delay(retry_after: float | None, attempts: int) -> float:
    """Seconds to wait after attempt number `attempts`: what the receiver asked for, else doubling from 5 s."""
    if retry_after is not None and retry_after > 0:
        return min(float(retry_after), RETRY_MAX_SECONDS)
    return min(RETRY_MAX_SECONDS, RETRY_BASE_SECONDS * 2 ** (attempts - 1))


class OutboxSender(DueHandler):
    """Serves the outbox: each due message goes to the transport of its channel, one after another.

    A message whose channel has no transport, a desktop message, a permanent error or the last
    allowed attempt makes it dead, with one audit row. `run()` is the scheduler loop with this
    sender as its only handler.

    `wake()` reaches the loop started by `run()` and nothing else. A sender that is served by
    another scheduler, as one of its handlers and without `run()`, gets nothing from `wake()`:
    wire `on_outbox` to that scheduler's `wake` instead.
    """

    def __init__(
        self,
        *,
        db: Database,
        repo: OutboxRepo,
        transports: Mapping[str, OutboxTransport],
        now_fn: Callable[[], datetime] = utc_now,
        audit: AuditLogger | None = None,
        max_attempts: int = 10,
        send_timeout: float = 30.0,
        fault_checker: Callable[[str], bool] | None = None,
    ) -> None:
        self._db = db
        self._repo = repo
        self._transports = transports
        self._now = now_fn
        self._audit = audit
        self._max_attempts = max_attempts
        self._send_timeout = send_timeout
        self._fault_checker = fault_checker        # panel scenario: pretend a channel is failing
        self._loop: Scheduler | None = None
        self._stopped = False

    def wake(self) -> None:
        """Ask for a new look; call whenever a message may have been queued (see the class docstring)."""
        if self._loop is not None:
            self._loop.wake()

    def stop(self) -> None:
        self._stopped = True
        if self._loop is not None:
            self._loop.stop()

    async def run(self) -> None:
        if self._stopped:
            return
        loop = Scheduler([self], now=self._now)
        self._loop = loop
        try:
            await loop.run()
        finally:
            self._loop = None

    def next_due(self) -> datetime | None:
        return self._repo.next_due_at()

    async def fire_due(self, now: datetime) -> None:
        await self.process_due(now)

    async def process_due(self, now: datetime | None = None) -> int:
        """Handle the messages due at `now`, one batch at most; returns how many were handled."""
        now = self._now() if now is None else now
        handled = 0
        for message in self._repo.due(now):
            await self._deliver(message, now)
            handled += 1
        return handled

    async def _deliver(self, message: OutboxMessage, now: datetime) -> None:
        transport = self._transports.get(message.channel)
        if transport is None:
            self._kill(message, attempts=message.attempts, error=NO_TRANSPORT)
            return
        attempt = "outbox message %s (%s) was not delivered, attempt %s of %s: %s"
        try:
            if self._fault_checker is not None and self._fault_checker(message.channel):
                raise DeliveryError("fault injection (system.fault)")
            # No transport may hold the loop, and with it the scheduler, for longer than this.
            await asyncio.wait_for(transport.send(message.payload), timeout=self._send_timeout)
        except DeliveryError as exc:
            error, retryable, retry_after = str(exc), exc.retryable, exc.retry_after
            log.warning(attempt, message.id, message.channel, message.attempts + 1, self._max_attempts, error)
        except TimeoutError:
            error, retryable, retry_after = f"no answer from {message.channel} within {self._send_timeout:g} s", True, None
            log.warning(attempt, message.id, message.channel, message.attempts + 1, self._max_attempts, error)
        except Exception as exc:
            # Not the verdict of a channel: its text may quote a request URL with a token in it.
            error, retryable, retry_after = f"{type(exc).__name__} while sending", True, None
            log.error("outbox message %s (%s): %s", message.id, message.channel, error)
        else:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                # The transport swallowed the cancellation (Python 3.14 makes wait_for return
                # normally then): the message never left, so it must not be marked sent.
                raise asyncio.CancelledError
            self._repo.mark_sent(message.id, now=now)
            return
        if self._repo.get(message.id) is None:
            return                    # discarded while the send was in flight: nothing is left to record
        attempts = message.attempts + 1
        if message.channel in SINGLE_ATTEMPT_CHANNELS or not retryable or attempts >= self._max_attempts:
            self._kill(message, attempts=attempts, error=error)
            return
        delay = retry_delay(retry_after, attempts)
        self._repo.schedule_retry(message.id, attempts=attempts, next_attempt_at=now + timedelta(seconds=delay),
                                  error=error)

    def _kill(self, message: OutboxMessage, *, attempts: int, error: str) -> None:
        """Mark the message dead and say so in the audit log: both, or neither."""
        with self._db.transaction():
            self._repo.mark_dead(message.id, attempts=attempts, error=error)
            if self._audit is not None:
                self._audit.write(actor="system", action="outbox.dead", target=str(message.id),
                                  args={"channel": message.channel}, result="error", detail=error)
        log.error("outbox message %s (%s) is dead: %s", message.id, message.channel, error)
