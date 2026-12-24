"""monitor_state table (spec §6.2, §7.1): current state, debounce candidate and last alert."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..timeutil import format_utc, parse_utc
from .db import Database


@dataclass(frozen=True)
class MonitorState:
    monitor_id: str
    status: str
    since: datetime | None = None
    value: Any = None
    details: dict[str, Any] | None = None
    last_checked_at: datetime | None = None
    last_error: str | None = None
    consecutive_errors: int = 0
    pending_status: str | None = None
    pending_since: datetime | None = None
    last_notified_level: str | None = None
    last_notified_at: datetime | None = None


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _state(row: sqlite3.Row) -> MonitorState:
    return MonitorState(
        monitor_id=row["monitor_id"],
        status=row["status"],
        since=None if row["since"] is None else parse_utc(row["since"]),
        value=None if row["value_json"] is None else json.loads(row["value_json"]),
        details=None if row["details_json"] is None else json.loads(row["details_json"]),
        last_checked_at=None if row["last_checked_at"] is None else parse_utc(row["last_checked_at"]),
        last_error=row["last_error"],
        consecutive_errors=row["consecutive_errors"],
        pending_status=row["pending_status"],
        pending_since=None if row["pending_since"] is None else parse_utc(row["pending_since"]),
        last_notified_level=row["last_notified_level"],
        last_notified_at=None if row["last_notified_at"] is None else parse_utc(row["last_notified_at"]),
    )


def _stamp(value: datetime | None) -> str | None:
    return None if value is None else format_utc(value)


class MonitorStateRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self, monitor_id: str) -> MonitorState | None:
        row = self._db.conn.execute(
            "SELECT * FROM monitor_state WHERE monitor_id = ?", (monitor_id,)).fetchone()
        return None if row is None else _state(row)

    def all_states(self) -> list[MonitorState]:
        rows = self._db.conn.execute("SELECT * FROM monitor_state ORDER BY monitor_id").fetchall()
        return [_state(row) for row in rows]

    def upsert(self, state: MonitorState) -> None:
        self._db.conn.execute(
            "INSERT INTO monitor_state "
            "(monitor_id, status, since, value_json, details_json, last_checked_at, last_error, "
            "consecutive_errors, pending_status, pending_since, last_notified_level, last_notified_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (monitor_id) DO UPDATE SET "
            "status = excluded.status, since = excluded.since, value_json = excluded.value_json, "
            "details_json = excluded.details_json, last_checked_at = excluded.last_checked_at, "
            "last_error = excluded.last_error, consecutive_errors = excluded.consecutive_errors, "
            "pending_status = excluded.pending_status, pending_since = excluded.pending_since, "
            "last_notified_level = excluded.last_notified_level, last_notified_at = excluded.last_notified_at",
            (state.monitor_id, state.status, _stamp(state.since), _json(state.value),
             _json(state.details if state.details is not None else {}), _stamp(state.last_checked_at),
             state.last_error, state.consecutive_errors, state.pending_status, _stamp(state.pending_since),
             state.last_notified_level, _stamp(state.last_notified_at)),
        )

    def delete(self, monitor_id: str) -> bool:
        cursor = self._db.conn.execute("DELETE FROM monitor_state WHERE monitor_id = ?", (monitor_id,))
        return cursor.rowcount == 1
