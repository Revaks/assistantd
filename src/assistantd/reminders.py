"""Reminder service (spec §9.2): validation, audit and transactional delivery of reminders."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from .audit import AuditLogger
from .scheduler import DueHandler
from .store.db import Database
from .store.outbox import OutboxRepo
from .store.reminders import Reminder, ReminderRepo
from .timeutil import utc_now

MAX_TEXT_LENGTH = 4096
MISFIRE_GRACE = timedelta(seconds=60)


class ReminderNotFoundError(Exception):
    """No reminder has this id."""


class InvalidReminderStateError(Exception):
    """The reminder exists, but its status no longer allows the action."""


def _checked_text(text: Any) -> str:
    if not isinstance(text, str):
        raise ValueError("reminder text must be a string")
    text = text.strip()
    if not text:
        raise ValueError("reminder text must not be empty")
    if len(text) > MAX_TEXT_LENGTH:
        raise ValueError(f"reminder text must not be longer than {MAX_TEXT_LENGTH} characters")
    return text


def _require_aware(value: Any, name: str) -> None:
    """The repository stores UTC; this only refuses a time it could not place on the timeline."""
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")


def _keyboard(reminder_id: int) -> list[list[dict]]:
    # The shape the Telegram channel sends and its callback handler parses (plan Tasks 6, 10, 11).
    return [
        [{"text": "Готово", "callback_data": f"reminder:done:{reminder_id}"}],
        [{"text": "Отложить 10 мин", "callback_data": f"reminder:snooze:{reminder_id}:10"}],
        [{"text": "Отложить 1 ч", "callback_data": f"reminder:snooze:{reminder_id}:60"}],
    ]


def _subject(reminder_id: int) -> str:
    return f"reminder:{reminder_id}"


def _message_key(reminder: Reminder, channel: str) -> str:
    """One key per notification: `snooze_count` has grown by one every time a reminder fires again."""
    return f"{_subject(reminder.id)}:{reminder.snooze_count}:{channel}"


class ReminderService(DueHandler):
    def __init__(
        self,
        *,
        db: Database,
        repo: ReminderRepo,
        outbox: OutboxRepo,
        desktop_enabled: Callable[[], bool],
        telegram_enabled: Callable[[], bool],
        now: Callable[[], datetime] = utc_now,
        audit: AuditLogger | None = None,
        on_change: Callable[[], None] = lambda: None,
        on_outbox: Callable[[], None] = lambda: None,
    ) -> None:
        self._db = db
        self._repo = repo
        self._outbox = outbox
        self._desktop_enabled = desktop_enabled
        self._telegram_enabled = telegram_enabled
        self._now = now
        self._audit = audit
        self._on_change = on_change
        self._on_outbox = on_outbox

    def create(self, *, text: str, due_at: datetime, created_by: str) -> Reminder:
        text = _checked_text(text)
        _require_aware(due_at, "reminder due_at")
        with self._db.transaction():
            reminder = self._repo.add(text=text, due_at=due_at, created_by=created_by, now=self._now())
            self._audit_write(actor_id=created_by, action="reminders.create", target=str(reminder.id))
        self._on_change()
        return reminder

    def list(self, status: str | None = None) -> list[Reminder]:
        return self._repo.list(status)

    def done(self, reminder_id: int, *, actor_id: str = "user") -> Reminder:
        return self._change(reminder_id, "done", actor_id,
                            lambda: self._repo.mark_done(reminder_id, now=self._now()))

    def snooze(self, reminder_id: int, minutes: int, *, actor_id: str = "user") -> Reminder:
        return self._change(reminder_id, "snooze", actor_id,
                            lambda: self._repo.snooze(reminder_id, minutes=minutes, now=self._now()),
                            args={"minutes": minutes})

    def cancel(self, reminder_id: int, *, actor_id: str = "user") -> Reminder:
        return self._change(reminder_id, "cancel", actor_id,
                            lambda: self._repo.cancel(reminder_id, now=self._now()))

    def count_by_status(self) -> dict[str, int]:
        return self._repo.count_by_status()

    # --- panel scenarios (system.simulate): test-only ways to make reminders due now ---------

    async def simulate_missed(self, count: int) -> list[int]:
        """Create `count` already-overdue reminders and fire them (with the misfire mark)."""
        now = self._now()
        created: list[int] = []
        with self._db.transaction():
            for index in range(count):
                reminder = self._repo.add(
                    text=f"Демо: просроченное напоминание №{index + 1}",
                    due_at=now - timedelta(minutes=5 + index), created_by="user", now=now)
                created.append(reminder.id)
        await self.fire_due(now, at_start=True)
        return created

    async def simulate_clock_jump(self, seconds: int) -> int:
        """Move pending reminders into the past by `seconds` and fire what became due."""
        now = self._now()
        with self._db.transaction():
            moved = self._repo.shift_pending_due(-timedelta(seconds=seconds))
        await self.fire_due(now)
        return moved

    async def fire_due(self, now: datetime, *, at_start: bool = False) -> None:
        """Move every pending reminder due at `now` to `notified` and queue its messages.

        `at_start` marks the startup reconciliation: a reminder that was due while the daemon was
        not running is a misfire however short the lateness (spec §9.2, §12.1); in normal running
        only a lateness strictly over the grace is one.

        Each reminder shares one transaction with its messages, so it is never marked without
        them or the other way round; an error while queuing propagates and leaves it pending
        for the scheduler's next attempt.
        """
        _require_aware(now, "reminder clock")
        for reminder in self._repo.due_pending(now):
            self._notify(reminder, now, missed=at_start)

    def next_due(self) -> datetime | None:
        return self._repo.next_due_at()

    def _change(
        self, reminder_id: int, action: str, actor_id: str, update: Callable[[], bool],
        args: dict | None = None,
    ) -> Reminder:
        """Apply one status change together with its audit row, or neither."""
        with self._db.transaction():
            if not update():
                self._refuse(reminder_id)
            # Whatever is still waiting from an earlier notification is stale by now: a snoozed
            # reminder must not pop up later, a finished one must not arrive with live buttons.
            self._outbox.discard_pending(_subject(reminder_id))
            self._audit_write(actor_id=actor_id, action=f"reminders.{action}", target=str(reminder_id), args=args)
            reminder = self._require(reminder_id)
        self._on_change()
        return reminder

    def _notify(self, reminder: Reminder, now: datetime, *, missed: bool = False) -> None:
        misfire = missed or (now - reminder.due_at) > MISFIRE_GRACE
        display = reminder.text
        if misfire:
            when = reminder.due_at.astimezone().strftime("%Y-%m-%d %H:%M")    # local time of this machine
            display = f"⏰ Пропущено (было {when}): {display}"
        enqueued = False
        with self._db.transaction():
            if not self._repo.mark_notified(reminder.id, now=now, misfire=misfire):
                return                                   # finished meanwhile: nothing is left to deliver
            if self._telegram_enabled():
                self._outbox.enqueue(channel="telegram", dedup_key=_message_key(reminder, "telegram"),
                                     payload={"text": display, "inline_keyboard": _keyboard(reminder.id)}, now=now)
                enqueued = True
            if self._desktop_enabled():
                self._outbox.enqueue(channel="desktop", dedup_key=_message_key(reminder, "desktop"),
                                     payload={"text": display, "severity": "warning" if misfire else "info"}, now=now)
                enqueued = True
        if enqueued:
            self._on_outbox()

    def _audit_write(self, *, actor_id: str, action: str, target: str, args: dict | None = None) -> None:
        if self._audit is not None:
            self._audit.write(actor="user", actor_id=actor_id, action=action, target=target, args=args, result="ok")

    def _require(self, reminder_id: int) -> Reminder:
        reminder = self._repo.get(reminder_id)
        if reminder is None:
            raise ReminderNotFoundError(f"reminder {reminder_id} does not exist")
        return reminder

    def _refuse(self, reminder_id: int) -> None:
        if self._repo.get(reminder_id) is None:
            raise ReminderNotFoundError(f"reminder {reminder_id} does not exist")
        raise InvalidReminderStateError(f"reminder {reminder_id} is already finished")
