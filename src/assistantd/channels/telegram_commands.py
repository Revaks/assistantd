"""Telegram commands and buttons (spec §10.2): one update, one transaction, the answer through the outbox."""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from ..audit import AuditLogger
from ..reminders import InvalidReminderStateError, ReminderNotFoundError, Reminder, ReminderService
from ..store.db import Database
from ..store.outbox import OutboxRepo
from ..store.processed import ProcessedRepo
from ..timeutil import parse_reminder_due, utc_now

log = logging.getLogger(__name__)

CHANNEL = "telegram"
MAX_LISTED = 30                          # one Telegram message holds about that many lines

USAGE = (
    "Команды:\n"
    "/status — состояние демона\n"
    "/reminders — активные напоминания\n"
    "/remind in <интервал> <текст> — напомнить через интервал (30m, 2h, 1d)\n"
    "/remind at <дата и время> <текст> — напомнить в момент (2026-12-20T09:00)\n"
    "/cancel <№> — отменить напоминание\n"
    "/help — эта подсказка"
)
NO_REMINDERS = "Активных напоминаний нет."
UNKNOWN_BUTTON = "Ошибка: не понял кнопку."


@dataclass(frozen=True)
class ParsedCommand:
    kind: Literal["status", "reminders", "remind_in", "remind_at", "cancel", "help", "unknown"]
    text: str = ""
    duration: str | None = None
    at: str | None = None
    reminder_id: int | None = None


_HEAD = re.compile(r"(\S+)(?:\s+(.*))?", re.DOTALL)
_REMIND = re.compile(r"(in|at)\s+(\S+)\s+(.+)", re.IGNORECASE | re.DOTALL)
_PLAIN = ("status", "reminders", "help")


def parse_command(text: str) -> ParsedCommand:
    """The shape of a command. Whether its arguments make sense is for the handler to say."""
    head = _HEAD.fullmatch(text.strip())
    if head is None:                                   # nothing but white space
        return ParsedCommand("unknown")
    word, rest = head[1], head[2] or ""
    if not word.startswith("/"):
        return ParsedCommand("unknown")
    command = word[1:].partition("@")[0].lower()      # /status@some_bot is /status
    if not rest and command in _PLAIN:
        return ParsedCommand(command)
    if command == "cancel" and rest.isdecimal():
        return ParsedCommand("cancel", reminder_id=int(rest))
    remind = _REMIND.fullmatch(rest) if command == "remind" else None
    if remind:
        how, when, reminder_text = remind[1].lower(), remind[2], remind[3]
        return ParsedCommand(f"remind_{how}", text=reminder_text,
                             duration=when if how == "in" else None, at=when if how == "at" else None)
    return ParsedCommand("unknown")


def _when(value: datetime) -> str:
    """For the person at the other end: the time of this machine, not UTC."""
    return value.astimezone().strftime("%Y-%m-%d %H:%M")


class TelegramCommandHandler:
    """Answers the updates of the allowed users; every answer leaves through the outbox.

    An update is handled at most once: `processed_messages` and whatever the update did share
    one transaction, so a crash between the two can neither repeat the work nor forget it.
    """

    def __init__(
        self,
        *,
        db: Database,
        reminders: ReminderService,
        outbox: OutboxRepo,
        processed: ProcessedRepo,
        allowed_user_ids: set[int],
        status_provider: Callable[[], str],
        audit: AuditLogger | None = None,
        now: Callable[[], datetime] = utc_now,
        on_change: Callable[[], None] = lambda: None,
        on_outbox: Callable[[], None] = lambda: None,
    ) -> None:
        self.allowed_user_ids = set(allowed_user_ids)   # the caller's set is not ours to share
        self._db = db
        self._reminders = reminders
        self._outbox = outbox
        self._processed = processed
        self._status_provider = status_provider
        self._now = now
        self._on_change = on_change
        self._on_outbox = on_outbox

    async def handle_update(
        self,
        *,
        update_id: int,
        user_id: int,
        chat_id: int,
        chat_type: str,
        text: str | None = None,
        callback_data: str | None = None,
    ) -> bool:
        """Handle the update; False when it was ignored or had been handled before."""
        if chat_type != "private" or user_id not in self.allowed_user_ids:
            log.debug("telegram: update %s in a %s chat from user %s is ignored", update_id, chat_type, user_id)
            return False
        reply, changed = "", False
        with self._db.transaction():
            now = self._now()
            if not self._processed.mark_once(CHANNEL, str(update_id), now):
                return False
            reply, changed = self._react(text, callback_data, now)
            if reply:
                self._outbox.enqueue(channel=CHANNEL, payload={"text": reply, "chat_id": chat_id}, now=now)
        if changed:
            self._on_change()
        if reply:
            self._on_outbox()
        return True

    def _react(self, text: str | None, callback_data: str | None, now: datetime) -> tuple[str, bool]:
        """What to answer, and whether a reminder was changed."""
        if callback_data:
            return self._press(callback_data)
        command = parse_command(text or "")
        if command.kind == "status":
            return self._status_provider(), False
        if command.kind == "reminders":
            return self._listing(), False
        if command.kind in ("remind_in", "remind_at"):
            return self._create(command, now)
        if command.kind == "cancel":
            return self._finish(command.reminder_id, lambda rid: self._reminders.cancel(rid, actor_id=CHANNEL),
                                "отменено")
        return USAGE, False                             # /help, and everything that is not a command

    def _create(self, command: ParsedCommand, now: datetime) -> tuple[str, bool]:
        try:
            due = parse_reminder_due(at=command.at, in_=command.duration, now=now)
        except ValueError:
            if command.kind == "remind_in":
                return f"Ошибка: «{command.duration}» — не похоже на интервал. Пример: 30m, 2h, 1d.", False
            return f"Ошибка: «{command.at}» — не похоже на дату и время. Пример: 2026-12-20T09:00.", False
        try:
            reminder = self._reminders.create(text=command.text, due_at=due, created_by=CHANNEL)
        except ValueError as exc:
            return f"Ошибка: напоминание не создано ({exc}).", False
        return f"✅ Напоминание #{reminder.id} создано на {_when(reminder.due_at)}", True

    def _finish(self, reminder_id: int, action: Callable[[int], Reminder], what: str) -> tuple[str, bool]:
        try:
            reminder = action(reminder_id)
        except ReminderNotFoundError:
            return f"Ошибка: напоминание #{reminder_id} не найдено.", False
        except InvalidReminderStateError:
            return f"Ошибка: напоминание #{reminder_id} уже завершено.", False
        except ValueError as exc:                       # a number of minutes the service refuses
            return f"Ошибка: напоминание #{reminder_id} не {what} ({exc}).", False
        return f"✅ Напоминание #{reminder.id} {what}.", True

    def _press(self, callback_data: str) -> tuple[str, bool]:
        parts = callback_data.split(":")
        try:
            if len(parts) == 3 and parts[:2] == ["reminder", "done"]:
                return self._finish(int(parts[2]), lambda rid: self._reminders.done(rid, actor_id=CHANNEL),
                                    "выполнено")
            if len(parts) == 4 and parts[:2] == ["reminder", "snooze"]:
                minutes = int(parts[3])
                return self._finish(int(parts[2]), lambda rid: self._reminders.snooze(rid, minutes, actor_id=CHANNEL),
                                    f"отложено на {minutes} мин")
        except ValueError:                              # an id or a number of minutes that is not one
            pass
        return UNKNOWN_BUTTON, False

    def _listing(self) -> str:
        active = [reminder for status in ("pending", "notified") for reminder in self._reminders.list(status)]
        if not active:
            return NO_REMINDERS
        active.sort(key=lambda reminder: (reminder.due_at, reminder.id))
        lines = [f"#{reminder.id} {_when(reminder.due_at)} {' '.join(reminder.text.split())}"
                 for reminder in active[:MAX_LISTED]]
        if len(active) > MAX_LISTED:
            lines.append(f"… и ещё {len(active) - MAX_LISTED}")
        return "\n".join(lines)
