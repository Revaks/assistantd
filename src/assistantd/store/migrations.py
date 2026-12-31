"""Versioned SQLite migrations for the full Stage 1 schema (spec §6.1–§6.2)."""

import sqlite3
from dataclasses import dataclass

from ..timeutil import format_utc, utc_now


class UnsupportedSchemaError(Exception):
    """The database was written by a newer assistantd; this version refuses to touch it."""

    def __init__(self, version: int) -> None:
        super().__init__(
            f"database schema version {version} is newer than the supported "
            f"{LATEST_SCHEMA_VERSION}; upgrade assistantd")


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    statements: tuple[str, ...]


# Column names and order follow the table in spec §6.2 exactly; later stages add
# repositories, not tables. Timestamps are TEXT ISO 8601 UTC, JSON fields are TEXT.
_STAGE1_SCHEMA = (
    """CREATE TABLE meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    """CREATE TABLE monitor_state (
        monitor_id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        since TEXT,
        value_json TEXT,
        details_json TEXT,
        last_checked_at TEXT,
        last_error TEXT,
        consecutive_errors INTEGER NOT NULL DEFAULT 0,
        pending_status TEXT,
        pending_since TEXT,
        last_notified_level TEXT,
        last_notified_at TEXT
    )""",
    """CREATE TABLE reminders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        text TEXT NOT NULL,
        due_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        created_by TEXT NOT NULL DEFAULT 'user',
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'notified', 'done', 'cancelled')),
        misfire INTEGER NOT NULL DEFAULT 0,
        snooze_count INTEGER NOT NULL DEFAULT 0,
        notified_at TEXT,
        done_at TEXT,
        cancelled_at TEXT
    )""",
    "CREATE INDEX reminders_status_due_idx ON reminders (status, due_at)",
    """CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        type TEXT NOT NULL,
        payload_json TEXT NOT NULL
    )""",
    "CREATE INDEX events_ts_idx ON events (ts)",
    """CREATE TABLE runs (
        id TEXT PRIMARY KEY,
        def_type TEXT NOT NULL,
        def_id TEXT NOT NULL,
        trigger_type TEXT NOT NULL,
        trigger_event_id INTEGER,
        dedup_key TEXT,
        status TEXT NOT NULL DEFAULT 'queued'
            CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'interrupted',
                              'dry_run', 'cancelled')),
        params_json TEXT,
        error TEXT,
        created_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        CONSTRAINT runs_dedup_key UNIQUE (dedup_key)
    )""",
    """CREATE TABLE run_steps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
        step_index INTEGER NOT NULL,
        name TEXT NOT NULL,
        tool TEXT NOT NULL,
        args_json TEXT,
        status TEXT NOT NULL
            CHECK (status IN ('succeeded', 'failed', 'skipped', 'dry_run')),
        exit_code INTEGER,
        stdout_tail TEXT,
        stderr_tail TEXT,
        error TEXT,
        started_at TEXT,
        finished_at TEXT,
        duration_ms INTEGER
    )""",
    "CREATE INDEX run_steps_run_idx ON run_steps (run_id)",
    """CREATE TABLE definition_state (
        def_type TEXT NOT NULL,
        def_id TEXT NOT NULL,
        disabled INTEGER NOT NULL DEFAULT 0,
        disabled_reason TEXT,
        consecutive_failures INTEGER NOT NULL DEFAULT 0,
        last_run_at TEXT,
        anchor_at TEXT,
        PRIMARY KEY (def_type, def_id)
    )""",
    """CREATE TABLE pending_confirmations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        def_type TEXT NOT NULL,
        def_id TEXT NOT NULL,
        run_payload_json TEXT NOT NULL,
        channel TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'approved', 'denied', 'expired')),
        resolved_at TEXT
    )""",
    """CREATE TABLE outbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        channel TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        dedup_key TEXT,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'sent', 'dead')),
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at TEXT NOT NULL,
        last_error TEXT,
        created_at TEXT NOT NULL,
        sent_at TEXT,
        CONSTRAINT outbox_dedup_key UNIQUE (dedup_key)
    )""",
    "CREATE INDEX outbox_status_next_idx ON outbox (status, next_attempt_at)",
    """CREATE TABLE audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        actor TEXT NOT NULL,
        actor_id TEXT,
        action TEXT NOT NULL,
        target TEXT,
        args_redacted_json TEXT,
        result TEXT NOT NULL,
        detail TEXT,
        run_id TEXT
    )""",
    "CREATE INDEX audit_log_ts_idx ON audit_log (ts)",
    """CREATE TABLE processed_messages (
        channel TEXT NOT NULL,
        external_id TEXT NOT NULL,
        processed_at TEXT NOT NULL,
        PRIMARY KEY (channel, external_id)
    )""",
)

MIGRATIONS: tuple[Migration, ...] = (Migration(1, "stage1_full_schema", _STAGE1_SCHEMA), Migration(2, "manual_access_codes", (
    """CREATE TABLE otp_codes (id INTEGER PRIMARY KEY AUTOINCREMENT, code_hash TEXT NOT NULL UNIQUE,
       label TEXT NOT NULL, max_uses INTEGER NOT NULL, used_count INTEGER NOT NULL DEFAULT 0,
       ttl_seconds INTEGER NOT NULL, created_at TEXT NOT NULL, first_used_at TEXT, expires_at TEXT, revoked_at TEXT)""",
    "CREATE TABLE otp_failures (user_id INTEGER NOT NULL, failed_at TEXT NOT NULL)",
    "CREATE INDEX otp_failures_user_time ON otp_failures (user_id, failed_at)",
    "CREATE TABLE otp_locks (user_id INTEGER PRIMARY KEY, locked_until TEXT NOT NULL)",
)))
LATEST_SCHEMA_VERSION = MIGRATIONS[-1].version


def apply_migrations(conn: sqlite3.Connection) -> None:
    """Bring `conn` up to LATEST_SCHEMA_VERSION; each migration commits on its own or not at all."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
    newest = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
    if newest is not None and newest > LATEST_SCHEMA_VERSION:
        raise UnsupportedSchemaError(newest)
    applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
    for migration in MIGRATIONS:
        if migration.version in applied:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in migration.statements:
                conn.execute(statement)
            conn.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                         (migration.version, format_utc(utc_now())))
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
