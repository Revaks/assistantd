"""pending_confirmations table (spec §6.2, §6.3, §10.2): inline-button confirmations in Telegram.

Transitions are conditional: an update changes a row only when it is still pending and not
overdue, so a repeated click, two parallel approvals or an approval after the deadline cannot
run the same command twice. An approved confirmation keeps `resolved_at = NULL` until its
execution finishes; that is how startup recovery tells a finished command from an interrupted one.
"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from ..timeutil import format_utc, parse_utc
from .db import Database

PENDING = "pending"
APPROVED = "approved"
DENIED = "denied"
EXPIRED = "expired"

MANUAL_KINDS = ("manual_run", "manual_job", "manual_shell")
_MANUAL_KINDS_SQL = "('manual_run', 'manual_job', 'manual_shell')"   # только ручные виды; правила хранятся в этой же таблице


@dataclass(frozen=True)
class Confirmation:
    id: int
    kind: str
    def_type: str
    def_id: str
    payload: dict
    channel: str
    user_id: int
    created_at: datetime
    expires_at: datetime
    status: str
    resolved_at: datetime | None


def _confirmation(row: sqlite3.Row) -> Confirmation:
    return Confirmation(
        id=row["id"],
        kind=row["kind"],
        def_type=row["def_type"],
        def_id=row["def_id"],
        payload=json.loads(row["run_payload_json"]),
        channel=row["channel"],
        user_id=row["user_id"],
        created_at=parse_utc(row["created_at"]),
        expires_at=parse_utc(row["expires_at"]),
        status=row["status"],
        resolved_at=None if row["resolved_at"] is None else parse_utc(row["resolved_at"]),
    )


class ConfirmationRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create(
        self,
        *,
        kind: str,
        def_type: str,
        def_id: str,
        payload: dict,
        channel: str,
        user_id: int,
        created_at: datetime,
        expires_at: datetime,
    ) -> int:
        row = self._db.conn.execute(
            "INSERT INTO pending_confirmations "
            "(kind, def_type, def_id, run_payload_json, channel, user_id, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (kind, def_type, def_id, json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
             channel, user_id, format_utc(created_at), format_utc(expires_at)),
        ).fetchone()
        return row[0]

    def get(self, confirmation_id: int) -> Confirmation | None:
        row = self._db.conn.execute(
            "SELECT * FROM pending_confirmations WHERE id = ?", (confirmation_id,)).fetchone()
        return None if row is None else _confirmation(row)

    def has_rule_event(self, def_id: str, dedup_key: str) -> bool:
        """A replay of the same event must not create another approval button."""
        row = self._db.conn.execute(
            "SELECT 1 FROM pending_confirmations WHERE kind = 'rule' AND def_id = ? "
            "AND json_extract(run_payload_json, '$.dedup_key') = ? LIMIT 1",
            (def_id, dedup_key)).fetchone()
        return row is not None

    def count_live_rule_requests(self, def_id: str, now: datetime) -> int:
        return self._db.conn.execute(
            "SELECT COUNT(*) FROM pending_confirmations WHERE kind = 'rule' AND def_id = ? "
            "AND status = 'pending' AND expires_at > ?", (def_id, format_utc(now))).fetchone()[0]

    def claim(self, confirmation_id: int, status: str, *, now: datetime) -> bool:
        """pending → approved/denied, only while still pending and not overdue; True when this call won."""
        if status not in (APPROVED, DENIED):
            raise ValueError(f"claim sets approved or denied, not {status}")
        resolved = None if status == APPROVED else format_utc(now)
        cursor = self._db.conn.execute(
            "UPDATE pending_confirmations SET status = ?, resolved_at = ? "
            "WHERE id = ? AND status = 'pending' AND expires_at > ?",
            (status, resolved, confirmation_id, format_utc(now)),
        )
        return cursor.rowcount == 1

    def mark_expired(self, confirmation_id: int, *, now: datetime) -> bool:
        """pending → expired, only for an overdue row (`expires_at <= now`)."""
        cursor = self._db.conn.execute(
            "UPDATE pending_confirmations SET status = 'expired', resolved_at = ? "
            "WHERE id = ? AND status = 'pending' AND expires_at <= ?",
            (format_utc(now), confirmation_id, format_utc(now)),
        )
        return cursor.rowcount == 1

    def finish(self, confirmation_id: int, *, now: datetime) -> bool:
        """Record that the execution of an approved confirmation is over."""
        cursor = self._db.conn.execute(
            "UPDATE pending_confirmations SET resolved_at = ? "
            "WHERE id = ? AND status = 'approved' AND resolved_at IS NULL",
            (format_utc(now), confirmation_id),
        )
        return cursor.rowcount == 1

    def reject_approved(self, confirmation_id: int, *, now: datetime) -> bool:
        """An approved confirmation that must not run any more becomes denied (policy revalidation)."""
        cursor = self._db.conn.execute(
            "UPDATE pending_confirmations SET status = 'denied', resolved_at = ? "
            "WHERE id = ? AND status = 'approved' AND resolved_at IS NULL",
            (format_utc(now), confirmation_id),
        )
        return cursor.rowcount == 1

    def mark_interrupted(self, confirmation_id: int, *, now: datetime) -> bool:
        """An approved confirmation whose execution never finished becomes expired (fail-safe)."""
        cursor = self._db.conn.execute(
            "UPDATE pending_confirmations SET status = 'expired', resolved_at = ? "
            "WHERE id = ? AND status = 'approved' AND resolved_at IS NULL",
            (format_utc(now), confirmation_id),
        )
        return cursor.rowcount == 1

    def overdue_pending(
        self, *, now: datetime, kinds: tuple[str, ...] = MANUAL_KINDS,
    ) -> list[Confirmation]:
        placeholders = ", ".join("?" for _ in kinds)
        rows = self._db.conn.execute(
            "SELECT * FROM pending_confirmations WHERE status = 'pending' AND expires_at <= ? "
            f"AND kind IN ({placeholders}) ORDER BY id",
            (format_utc(now), *kinds),
        ).fetchall()
        return [_confirmation(row) for row in rows]

    def unfinished_approved(self, *, kinds: tuple[str, ...] = MANUAL_KINDS) -> list[Confirmation]:
        placeholders = ", ".join("?" for _ in kinds)
        rows = self._db.conn.execute(
            "SELECT * FROM pending_confirmations WHERE status = 'approved' AND resolved_at IS NULL "
            f"AND kind IN ({placeholders}) ORDER BY id",
            kinds,
        ).fetchall()
        return [_confirmation(row) for row in rows]

    def count_pending_for_user(self, user_id: int) -> int:
        row = self._db.conn.execute(
            "SELECT COUNT(*) FROM pending_confirmations WHERE status = 'pending' AND user_id = ? "
            f"AND kind IN {_MANUAL_KINDS_SQL}",
            (user_id,),
        ).fetchone()
        return row[0]

    def prune_resolved(self, *, before: datetime) -> int:
        cursor = self._db.conn.execute(
            "DELETE FROM pending_confirmations WHERE status != 'pending' "
            "AND resolved_at IS NOT NULL AND resolved_at < ?",
            (format_utc(before),),
        )
        return cursor.rowcount
