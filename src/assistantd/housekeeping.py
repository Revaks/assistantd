"""Retention (spec §6.4): once a day the old rows go; the dead letters stay."""

from collections.abc import Callable
from datetime import datetime, timedelta

from .config.models import RetentionConfig
from .store.confirmations import ConfirmationRepo
from .store.db import Database
from .store.outbox import OutboxRepo
from .store.processed import ProcessedRepo
from .timeutil import format_utc, utc_now


class Housekeeping:
    def __init__(
        self,
        *,
        db: Database,
        outbox: OutboxRepo,
        processed: ProcessedRepo,
        confirmations: ConfirmationRepo | None = None,
        retention: RetentionConfig,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._db = db
        self._outbox = outbox
        self._processed = processed
        self._confirmations = confirmations if confirmations is not None else ConfirmationRepo(db)
        self._retention = retention
        self._now = now

    def run_once(self, now: datetime | None = None) -> dict[str, int]:
        """Delete what is older than the retention says; return how many rows went, by table."""
        current = self._now() if now is None else now
        retention = self._retention
        events_cutoff = format_utc(current - timedelta(days=retention.events_days))
        runs_cutoff = format_utc(current - timedelta(days=retention.runs_days))
        audit_cutoff = format_utc(current - timedelta(days=retention.audit_days))
        conn = self._db.conn
        with self._db.transaction():
            events = conn.execute("DELETE FROM events WHERE ts < ?", (events_cutoff,)).rowcount
            run_steps = conn.execute(
                "DELETE FROM run_steps WHERE run_id IN "
                "(SELECT id FROM runs WHERE finished_at IS NOT NULL AND finished_at < ?)",
                (runs_cutoff,)).rowcount
            runs = conn.execute(
                "DELETE FROM runs WHERE finished_at IS NOT NULL AND finished_at < ?", (runs_cutoff,)).rowcount
            audit = conn.execute("DELETE FROM audit_log WHERE ts < ?", (audit_cutoff,)).rowcount
            outbox_sent = self._outbox.prune_sent(before=current - timedelta(days=retention.outbox_sent_days))
            processed = self._processed.prune(before=current - timedelta(days=retention.processed_messages_days))
            confirmations = self._confirmations.prune_resolved(before=current - timedelta(days=retention.runs_days))
        return {"events": events, "runs": runs, "run_steps": run_steps, "audit": audit,
                "outbox_sent": outbox_sent, "processed_messages": processed,
                "pending_confirmations": confirmations}
