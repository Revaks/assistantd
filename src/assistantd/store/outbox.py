"""Outbox table (spec §6.2, §10.4): pending deliveries, their retries and dead letters."""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from ..timeutil import format_utc, parse_utc
from .db import Database


def _channel_filter(channel: str | None, exclude_channels: tuple[str, ...]) -> tuple[str, list[str]]:
    sql, args = "", []
    if channel is not None:
        sql += " AND channel = ?"
        args.append(channel)
    if exclude_channels:
        sql += " AND channel NOT IN (" + ",".join("?" for _ in exclude_channels) + ")"
        args.extend(exclude_channels)
    return sql, args


@dataclass(frozen=True)
class OutboxMessage:
    id: int
    channel: str
    payload: dict
    dedup_key: str | None
    status: str
    attempts: int
    next_attempt_at: datetime
    last_error: str | None
    created_at: datetime
    sent_at: datetime | None


def _message(row: sqlite3.Row) -> OutboxMessage:
    return OutboxMessage(
        id=row["id"],
        channel=row["channel"],
        payload=json.loads(row["payload_json"]),
        dedup_key=row["dedup_key"],
        status=row["status"],
        attempts=row["attempts"],
        next_attempt_at=parse_utc(row["next_attempt_at"]),
        last_error=row["last_error"],
        created_at=parse_utc(row["created_at"]),
        sent_at=None if row["sent_at"] is None else parse_utc(row["sent_at"]),
    )


class OutboxRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def enqueue(
        self, *, channel: str, payload: dict, dedup_key: str | None = None, now: datetime,
    ) -> int | None:
        """Queue a message; returns its id, or None when `dedup_key` is already queued."""
        stamp = format_utc(now)
        document = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        try:
            row = self._db.conn.execute(
                "INSERT INTO outbox (channel, payload_json, dedup_key, next_attempt_at, created_at) "
                "VALUES (?, ?, ?, ?, ?) RETURNING id",
                (channel, document, dedup_key, stamp, stamp),
            ).fetchone()
        except sqlite3.IntegrityError:
            # Only a repeated dedup_key is a duplicate; any other violation is a real error.
            seen = self._db.conn.execute(
                "SELECT 1 FROM outbox WHERE dedup_key = ?", (dedup_key,)).fetchone()
            if seen is None:
                raise
            return None
        return row[0]

    def get(self, message_id: int) -> OutboxMessage | None:
        row = self._db.conn.execute("SELECT * FROM outbox WHERE id = ?", (message_id,)).fetchone()
        return None if row is None else _message(row)

    def due(self, now: datetime, *, limit: int = 50, channel: str | None = None,
            exclude_channels: tuple[str, ...] = ()) -> list[OutboxMessage]:
        condition, args = _channel_filter(channel, exclude_channels)
        rows = self._db.conn.execute(
            "SELECT * FROM outbox WHERE status = 'pending' AND next_attempt_at <= ?"
            + condition + " ORDER BY next_attempt_at, id LIMIT ?",
            (format_utc(now), *args, limit),
        )
        return [_message(row) for row in rows]

    def next_due_at(self, *, channel: str | None = None,
                    exclude_channels: tuple[str, ...] = ()) -> datetime | None:
        condition, args = _channel_filter(channel, exclude_channels)
        row = self._db.conn.execute(
            "SELECT MIN(next_attempt_at) FROM outbox WHERE status = 'pending'" + condition, args).fetchone()
        return None if row[0] is None else parse_utc(row[0])

    def mark_sent(self, message_id: int, *, now: datetime) -> None:
        self._db.conn.execute(
            "UPDATE outbox SET status = 'sent', sent_at = ? WHERE id = ?",
            (format_utc(now), message_id),
        )

    def schedule_retry(self, message_id: int, *, attempts: int, next_attempt_at: datetime, error: str) -> None:
        self._db.conn.execute(
            "UPDATE outbox SET attempts = ?, next_attempt_at = ?, last_error = ? WHERE id = ?",
            (attempts, format_utc(next_attempt_at), error, message_id),
        )

    def mark_dead(self, message_id: int, *, attempts: int, error: str) -> None:
        self._db.conn.execute(
            "UPDATE outbox SET status = 'dead', attempts = ?, last_error = ? WHERE id = ?",
            (attempts, error, message_id),
        )

    def list(self, *, status: str | None = None, limit: int = 50) -> list[OutboxMessage]:
        sql = "SELECT * FROM outbox"
        params: list = []
        if status is not None:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return [_message(row) for row in self._db.conn.execute(sql, params)]

    def retry(self, message_id: int, *, now: datetime) -> OutboxMessage | None:
        """Manual retry (panel): a pending/dead row becomes pending again, attempts reset."""
        row = self._db.conn.execute(
            "UPDATE outbox SET status = 'pending', attempts = 0, next_attempt_at = ?, last_error = NULL "
            "WHERE id = ? AND status IN ('pending', 'dead') RETURNING *",
            (format_utc(now), message_id)).fetchone()
        return None if row is None else _message(row)

    def count_pending(self) -> int:
        return self._count("pending")

    def count_dead(self) -> int:
        return self._count("dead")

    def count_sent(self) -> int:
        return self._count("sent")

    def prune_sent(self, *, before: datetime) -> int:
        cursor = self._db.conn.execute(
            "DELETE FROM outbox WHERE status = 'sent' AND sent_at < ?", (format_utc(before),))
        return cursor.rowcount

    def discard_pending(self, subject: str) -> int:
        """Delete the messages still waiting under `dedup_key` "<subject>:..."; returns how many.

        Sent and dead ones stay: they are history. The range keeps the index in use and stops at
        the subject, so "reminder:12" never reaches "reminder:120".
        """
        cursor = self._db.conn.execute(
            "DELETE FROM outbox WHERE status = 'pending' AND dedup_key >= ? AND dedup_key < ?",
            (f"{subject}:", f"{subject};"))
        return cursor.rowcount

    def _count(self, status: str) -> int:
        return self._db.conn.execute("SELECT COUNT(*) FROM outbox WHERE status = ?", (status,)).fetchone()[0]
