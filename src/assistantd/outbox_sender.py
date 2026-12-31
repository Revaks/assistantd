"""Outbox sender (spec §10.4, §11.3): delivers queued messages one by one, retries, keeps dead letters."""

import asyncio
import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta

from .audit import AuditLogger, redact_text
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
CHANNELS = ("desktop", "telegram")


def retry_delay(retry_after: float | None, attempts: int) -> float:
    """Seconds to wait after attempt number `attempts`: what the receiver asked for, else doubling from 5 s."""
    if retry_after is not None and retry_after > 0:
        return min(float(retry_after), RETRY_MAX_SECONDS)
    return min(RETRY_MAX_SECONDS, RETRY_BASE_SECONDS * 2 ** (attempts - 1))


class _ChannelDue:
    """One independent deadline loop; the catch-all also handles obsolete channel names."""

    def __init__(self, sender: "OutboxSender", channel: str | None) -> None:
        self.sender = sender
        self.channel = channel
        self.options = {"channel": channel, "exclude_channels": CHANNELS if channel is None else ()}

    def next_due(self) -> datetime | None:
        if self.channel is not None and self.sender._paused(self.channel):
            return None
        return self.sender._repo.next_due_at(**self.options)

    async def fire_due(self, now: datetime) -> None:
        await self.sender.process_due(now, **self.options)


class OutboxSender(DueHandler):
    """Serves each channel sequentially, but independently of the other channels.

    A message whose channel has no transport, a desktop message, a permanent error or the last
    allowed attempt makes it dead, with one audit row. `run()` serves independent deadline
    loops for desktop, Telegram and unknown channels.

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
        channel_paused: Callable[[str], bool] = lambda channel: False,
    ) -> None:
        self._db = db
        self._repo = repo
        self._transports = transports
        self._now = now_fn
        self._audit = audit
        self._max_attempts = max_attempts
        self._send_timeout = send_timeout
        self._paused = channel_paused
        self._fault_checker = fault_checker        # panel scenario: pretend a channel is failing
        self._loops: list[Scheduler] = []
        self._stopped = False

    def wake(self) -> None:
        """Ask for a new look; call whenever a message may have been queued (see the class docstring)."""
        for loop in self._loops:
            loop.wake()

    def stop(self) -> None:
        self._stopped = True
        for loop in self._loops:
            loop.stop()

    async def run(self) -> None:
        if self._stopped:
            return
        if self._loops:
            raise RuntimeError("outbox sender is already running")
        # A slow Telegram request must not delay desktop notifications, even
        # when the snapshot of due rows contains a large Telegram backlog.
        self._loops = [Scheduler([_ChannelDue(self, channel)], now=self._now)
                       for channel in (*CHANNELS, None)]
        try:
            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(loop.run()) for loop in self._loops]
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                if not self._stopped:
                    raise RuntimeError("outbox channel worker stopped unexpectedly")
        finally:
            self._loops = []

    def next_due(self) -> datetime | None:
        return self._repo.next_due_at()

    async def fire_due(self, now: datetime) -> None:
        await self.process_due(now)

    async def process_due(self, now: datetime | None = None, *, channel: str | None = None,
                          exclude_channels: tuple[str, ...] = ()) -> int:
        """Handle the messages due at `now`, one batch at most; returns how many were handled."""
        now = self._now() if now is None else now
        handled = 0
        for message in self._repo.due(now, channel=channel, exclude_channels=exclude_channels):
            if self._stopped:
                break
            if self._paused(message.channel):
                continue
            # Earlier sends awaited I/O; a reminder could have been completed,
            # snoozed, or its message rescheduled during that wait.
            current = self._repo.get(message.id)
            started = max(now, self._now())
            if current is None or current.status != "pending" or current.next_attempt_at > started:
                continue
            await self._deliver(current, started)
            handled += 1
        return handled

    async def _send_bounded(self, transport: OutboxTransport, payload: dict) -> None:
        """Bound the caller even on Python versions where wait_for waits for cancellation.

        A transport that ignores cancellation must not trap the scheduler or
        shutdown. Keep the delivery task separate and give it a short cleanup
        grace; a second cancellation handles transports that ignore the first.
        """
        task = asyncio.create_task(transport.send(payload))
        # Also retrieve exceptions if an uncooperative transport finishes later.
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        try:
            done, _ = await asyncio.wait({task}, timeout=self._send_timeout)
            if not done:
                raise TimeoutError
            if task.cancelled():
                raise DeliveryError("transport cancelled unexpectedly")
            task.result()
        finally:
            if not task.done():
                task.cancel()
                try:
                    await asyncio.wait({task}, timeout=0.1)
                finally:
                    if not task.done():
                        task.cancel()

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
            await self._send_bounded(transport, message.payload)
        except DeliveryError as exc:
            error, retryable, retry_after = redact_text(str(exc)), exc.retryable, exc.retry_after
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
            self._repo.mark_sent(message.id, now=max(now, self._now()))
            return
        if self._repo.get(message.id) is None or self._paused(message.channel):
            return          # discarded or channel disabled while the send was in flight
        attempts = message.attempts + 1
        if message.channel in SINGLE_ATTEMPT_CHANNELS or not retryable or attempts >= self._max_attempts:
            self._kill(message, attempts=attempts, error=error)
            return
        delay = retry_delay(retry_after, attempts)
        self._repo.schedule_retry(message.id, attempts=attempts,
                                  next_attempt_at=max(now, self._now()) + timedelta(seconds=delay),
                                  error=error)

    def _kill(self, message: OutboxMessage, *, attempts: int, error: str) -> None:
        """Mark the message dead and say so in the audit log: both, or neither."""
        with self._db.transaction():
            self._repo.mark_dead(message.id, attempts=attempts, error=error)
            if self._audit is not None:
                self._audit.write(actor="system", action="outbox.dead", target=str(message.id),
                                  args={"channel": message.channel}, result="error", detail=error)
        log.error("outbox message %s (%s) is dead: %s", message.id, message.channel, error)
