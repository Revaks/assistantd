"""Reminders table (spec §6.2): rows come back as immutable `Reminder` objects in UTC."""

# Up to Python 3.13 annotations are evaluated where they are written: the method `list` below
# would shadow the builtin for every later `list[...]` in this class, and the package would not import.
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..timeutil import format_utc, parse_utc
from .db import Database

STATUSES = ("pending", "notified", "done", "cancelled")
MAX_SNOOZE_MINUTES = 7 * 24 * 60
_ACTIVE = "status IN ('pending', 'notified')"


@dataclass(frozen=True)
class Reminder:
    id: int
    text: str
    due_at: datetime
    created_at: datetime
    created_by: str
    status: str
    misfire: bool
    snooze_count: int
    notified_at: datetime | None
    done_at: datetime | None
    cancelled_at: datetime | None


def _optional_utc(value: str | None) -> datetime | None:
    return None if value is None else parse_utc(value)


def _reminder(row: sqlite3.Row) -> Reminder:
    return Reminder(
        id=row["id"],
        text=row["text"],
        due_at=parse_utc(row["due_at"]),
        created_at=parse_utc(row["created_at"]),
        created_by=row["created_by"],
        status=row["status"],
        misfire=bool(row["misfire"]),
        snooze_count=row["snooze_count"],
        notified_at=_optional_utc(row["notified_at"]),
        done_at=_optional_utc(row["done_at"]),
        cancelled_at=_optional_utc(row["cancelled_at"]),
    )


class ReminderRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def add(self, *, text: str, due_at: datetime, created_by: str, now: datetime) -> Reminder:
        row = self._db.conn.execute(
            "INSERT INTO reminders (text, due_at, created_at, created_by) VALUES (?, ?, ?, ?) RETURNING *",
            (text, format_utc(due_at), format_utc(now), created_by),
        ).fetchone()
        return _reminder(row)

    def get(self, reminder_id: int) -> Reminder | None:
        row = self._db.conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
        return None if row is None else _reminder(row)

    def list(self, status: str | None = None) -> list[Reminder]:
        sql, params = "SELECT * FROM reminders", []
        if status is not None:
            sql += " WHERE status = ?"
            params.append(status)
        return [_reminder(row) for row in self._db.conn.execute(sql + " ORDER BY due_at, id", params)]

    def due_pending(self, now: datetime) -> list[Reminder]:
        rows = self._db.conn.execute(
            "SELECT * FROM reminders WHERE status = 'pending' AND due_at <= ? ORDER BY due_at, id",
            (format_utc(now),),
        )
        return [_reminder(row) for row in rows]

    def next_due_at(self) -> datetime | None:
        row = self._db.conn.execute(
            "SELECT MIN(due_at) FROM reminders WHERE status = 'pending'").fetchone()
        return _optional_utc(row[0])

    def mark_notified(self, reminder_id: int, *, now: datetime, misfire: bool) -> bool:
        cursor = self._db.conn.execute(
            "UPDATE reminders SET status = 'notified', notified_at = ?, misfire = ? "
            "WHERE id = ? AND status = 'pending'",
            (format_utc(now), int(misfire), reminder_id),
        )
        return cursor.rowcount == 1

    def mark_done(self, reminder_id: int, *, now: datetime) -> bool:
        return self._finish(reminder_id, "done", now)

    def cancel(self, reminder_id: int, *, now: datetime) -> bool:
        return self._finish(reminder_id, "cancelled", now)

    def snooze(self, reminder_id: int, *, minutes: int, now: datetime) -> bool:
        if not 1 <= minutes <= MAX_SNOOZE_MINUTES:
            raise ValueError(f"snooze minutes must be between 1 and {MAX_SNOOZE_MINUTES}")
        due_at = format_utc(now + timedelta(minutes=minutes))
        cursor = self._db.conn.execute(
            "UPDATE reminders SET due_at = ?, status = 'pending', snooze_count = snooze_count + 1, "
            f"notified_at = NULL, misfire = 0 WHERE id = ? AND {_ACTIVE}",
            (due_at, reminder_id),
        )
        return cursor.rowcount == 1

    def shift_pending_due(self, delta: timedelta) -> int:
        """Move every pending reminder's due time by `delta` (the clock-jump scenario)."""
        rows = self._db.conn.execute(
            "SELECT id, due_at FROM reminders WHERE status = 'pending'").fetchall()
        moved = 0
        for row in rows:
            cursor = self._db.conn.execute(
                "UPDATE reminders SET due_at = ? WHERE id = ? AND status = 'pending'",
                (format_utc(parse_utc(row["due_at"]) + delta), row["id"]))
            moved += cursor.rowcount
        return moved

    def count_by_status(self) -> dict[str, int]:
        counts = dict.fromkeys(STATUSES, 0)
        for row in self._db.conn.execute("SELECT status, COUNT(*) AS n FROM reminders GROUP BY status"):
            counts[row["status"]] = row["n"]
        return counts

    def _finish(self, reminder_id: int, status: str, now: datetime) -> bool:
        column = "done_at" if status == "done" else "cancelled_at"
        cursor = self._db.conn.execute(
            f"UPDATE reminders SET status = ?, {column} = ? WHERE id = ? AND {_ACTIVE}",
            (status, format_utc(now), reminder_id),
        )
        return cursor.rowcount == 1
