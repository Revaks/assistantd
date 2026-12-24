"""events table (spec §6.2, §7.1, §4.3): monitor transitions and other events, kept until retention."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from ..timeutil import format_utc
from .db import Database

EVENT_MONITOR_STATE = "monitor.state_changed"


class EventRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def append(self, *, event_type: str, payload: dict[str, Any], ts: datetime) -> int:
        """Insert one event; joins the caller's transaction (state, event and alert are one commit)."""
        row = self._db.conn.execute(
            "INSERT INTO events (ts, type, payload_json) VALUES (?, ?, ?) RETURNING id",
            (format_utc(ts), event_type, json.dumps(payload, ensure_ascii=False, separators=(",", ":"))),
        ).fetchone()
        return row[0]

    def latest_for_monitor(self, monitor_id: str) -> dict[str, Any] | None:
        """Payload of the latest monitor.state_changed event of this monitor (for summaries in views)."""
        row = self._db.conn.execute(
            "SELECT payload_json FROM events WHERE type = ? AND json_valid(payload_json) "
            "AND json_extract(payload_json, '$.monitor_id') = ? ORDER BY id DESC LIMIT 1",
            (EVENT_MONITOR_STATE, monitor_id),
        ).fetchone()
        return None if row is None else json.loads(row[0])
