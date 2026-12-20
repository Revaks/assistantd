"""processed_messages table (spec §6.2): remembers which inbound messages were already handled."""

from datetime import datetime

from ..timeutil import format_utc
from .db import Database


class ProcessedRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def mark_once(self, channel: str, external_id: str, now: datetime) -> bool:
        """Record the message; False when this (channel, external_id) was already recorded."""
        cursor = self._db.conn.execute(
            "INSERT OR IGNORE INTO processed_messages (channel, external_id, processed_at) VALUES (?, ?, ?)",
            (channel, external_id, format_utc(now)),
        )
        return cursor.rowcount == 1

    def prune(self, *, before: datetime) -> int:
        cursor = self._db.conn.execute(
            "DELETE FROM processed_messages WHERE processed_at < ?", (format_utc(before),))
        return cursor.rowcount
