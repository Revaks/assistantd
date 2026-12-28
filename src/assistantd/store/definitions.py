"""definition_state table (spec §6.2, §8.3): the circuit breaker and counters of definitions."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from ..timeutil import format_utc, parse_utc
from .db import Database

DISABLED_BY_FAILURES = "consecutive_failures"
DISABLED_MANUALLY = "manual"


@dataclass(frozen=True)
class DefinitionState:
    def_type: str
    def_id: str
    disabled: bool
    disabled_reason: str | None
    consecutive_failures: int
    last_run_at: datetime | None
    anchor_at: datetime | None


def _state(row: sqlite3.Row) -> DefinitionState:
    return DefinitionState(
        def_type=row["def_type"], def_id=row["def_id"], disabled=bool(row["disabled"]),
        disabled_reason=row["disabled_reason"], consecutive_failures=row["consecutive_failures"],
        last_run_at=None if row["last_run_at"] is None else parse_utc(row["last_run_at"]),
        anchor_at=None if row["anchor_at"] is None else parse_utc(row["anchor_at"]),
    )


class DefinitionStateRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self, def_type: str, def_id: str) -> DefinitionState | None:
        row = self._db.conn.execute(
            "SELECT * FROM definition_state WHERE def_type = ? AND def_id = ?",
            (def_type, def_id)).fetchone()
        return None if row is None else _state(row)

    def record_success(self, def_type: str, def_id: str, *, now: datetime) -> None:
        self._db.conn.execute(
            "INSERT INTO definition_state (def_type, def_id, disabled, disabled_reason, "
            "consecutive_failures, last_run_at) VALUES (?, ?, 0, NULL, 0, ?) "
            "ON CONFLICT (def_type, def_id) DO UPDATE SET "
            "consecutive_failures = 0, last_run_at = excluded.last_run_at",
            (def_type, def_id, format_utc(now)))

    def record_failure(
        self, def_type: str, def_id: str, *, now: datetime, max_failures: int,
    ) -> bool:
        """Increment the failure streak; True when this failure closed the breaker."""
        current = self.get(def_type, def_id)
        failures = (current.consecutive_failures if current is not None else 0) + 1
        disabled = current.disabled if current is not None else False
        reason = current.disabled_reason if current is not None else None
        newly_disabled = False
        if not disabled and failures >= max_failures:
            disabled, reason, newly_disabled = True, DISABLED_BY_FAILURES, True
        self._db.conn.execute(
            "INSERT INTO definition_state (def_type, def_id, disabled, disabled_reason, "
            "consecutive_failures, last_run_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (def_type, def_id) DO UPDATE SET disabled = excluded.disabled, "
            "disabled_reason = excluded.disabled_reason, consecutive_failures = excluded.consecutive_failures, "
            "last_run_at = excluded.last_run_at",
            (def_type, def_id, int(disabled), reason, failures, format_utc(now)))
        return newly_disabled

    def record_outcome(self, def_type: str, def_id: str, *, now: datetime, succeeded: bool) -> None:
        """Record a finished run without any breaker (jobs have none, spec §5.5)."""
        current = self.get(def_type, def_id)
        failures = 0 if succeeded else (current.consecutive_failures if current is not None else 0) + 1
        disabled = current.disabled if current is not None else False
        reason = current.disabled_reason if current is not None else None
        self._db.conn.execute(
            "INSERT INTO definition_state (def_type, def_id, disabled, disabled_reason, "
            "consecutive_failures, last_run_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (def_type, def_id) DO UPDATE SET "
            "consecutive_failures = excluded.consecutive_failures, last_run_at = excluded.last_run_at",
            (def_type, def_id, int(disabled), reason, failures, format_utc(now)))

    def set_anchor(self, def_type: str, def_id: str, *, when: datetime) -> None:
        """Store the interval anchor of a job schedule (spec §5.5) in definition_state."""
        self._db.conn.execute(
            "INSERT INTO definition_state (def_type, def_id, disabled, disabled_reason, "
            "consecutive_failures, anchor_at) VALUES (?, ?, 0, NULL, 0, ?) "
            "ON CONFLICT (def_type, def_id) DO UPDATE SET anchor_at = excluded.anchor_at",
            (def_type, def_id, format_utc(when)))

    def ensure_anchor(self, def_type: str, def_id: str, *, when: datetime) -> datetime:
        """The stored anchor, or `when` stored now; an existing anchor survives reloads."""
        current = self.get(def_type, def_id)
        if current is not None and current.anchor_at is not None:
            return current.anchor_at
        self.set_anchor(def_type, def_id, when=when)
        return when

    def reset(self, def_type: str, def_id: str) -> None:
        """The explicit enable command: re-enable and clear the failure streak."""
        self._db.conn.execute(
            "INSERT INTO definition_state (def_type, def_id, disabled, disabled_reason, "
            "consecutive_failures) VALUES (?, ?, 0, NULL, 0) "
            "ON CONFLICT (def_type, def_id) DO UPDATE SET disabled = 0, disabled_reason = NULL, "
            "consecutive_failures = 0",
            (def_type, def_id))

    def disable(self, def_type: str, def_id: str, *, reason: str = DISABLED_MANUALLY) -> None:
        self._db.conn.execute(
            "INSERT INTO definition_state (def_type, def_id, disabled, disabled_reason) "
            "VALUES (?, ?, 1, ?) "
            "ON CONFLICT (def_type, def_id) DO UPDATE SET disabled = 1, disabled_reason = excluded.disabled_reason",
            (def_type, def_id, reason))
