"""runs and run_steps tables (spec §6.2, §8.2): the run queue and the history of chain steps."""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..timeutil import format_utc, parse_utc
from .db import Database

ACTIVE_STATUSES = ("queued", "running")


@dataclass(frozen=True)
class Run:
    id: str
    def_type: str
    def_id: str
    trigger_type: str
    trigger_event_id: int | None
    dedup_key: str | None
    status: str
    params: dict[str, Any] | None
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "def_type": self.def_type,
            "def_id": self.def_id,
            "trigger_type": self.trigger_type,
            "trigger_event_id": self.trigger_event_id,
            "dedup_key": self.dedup_key,
            "status": self.status,
            "params": self.params,
            "error": self.error,
            "created_at": format_utc(self.created_at),
            "started_at": None if self.started_at is None else format_utc(self.started_at),
            "finished_at": None if self.finished_at is None else format_utc(self.finished_at),
        }


@dataclass(frozen=True)
class RunStep:
    id: int
    run_id: str
    step_index: int
    name: str
    tool: str
    args: dict[str, Any] | None
    status: str
    exit_code: int | None
    stdout_tail: str | None
    stderr_tail: str | None
    error: str | None
    started_at: datetime | None
    finished_at: datetime | None
    duration_ms: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "run_id": self.run_id,
            "step_index": self.step_index,
            "name": self.name,
            "tool": self.tool,
            "args": self.args,
            "status": self.status,
            "exit_code": self.exit_code,
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
            "error": self.error,
            "started_at": None if self.started_at is None else format_utc(self.started_at),
            "finished_at": None if self.finished_at is None else format_utc(self.finished_at),
            "duration_ms": self.duration_ms,
        }


def _run(row: sqlite3.Row) -> Run:
    return Run(
        id=row["id"], def_type=row["def_type"], def_id=row["def_id"],
        trigger_type=row["trigger_type"], trigger_event_id=row["trigger_event_id"],
        dedup_key=row["dedup_key"], status=row["status"],
        params=None if row["params_json"] is None else json.loads(row["params_json"]),
        error=row["error"], created_at=parse_utc(row["created_at"]),
        started_at=None if row["started_at"] is None else parse_utc(row["started_at"]),
        finished_at=None if row["finished_at"] is None else parse_utc(row["finished_at"]),
    )


def _step(row: sqlite3.Row) -> RunStep:
    return RunStep(
        id=row["id"], run_id=row["run_id"], step_index=row["step_index"], name=row["name"],
        tool=row["tool"], args=None if row["args_json"] is None else json.loads(row["args_json"]),
        status=row["status"], exit_code=row["exit_code"], stdout_tail=row["stdout_tail"],
        stderr_tail=row["stderr_tail"], error=row["error"],
        started_at=None if row["started_at"] is None else parse_utc(row["started_at"]),
        finished_at=None if row["finished_at"] is None else parse_utc(row["finished_at"]),
        duration_ms=row["duration_ms"],
    )


def _json(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class RunRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create(
        self,
        *,
        def_type: str,
        def_id: str,
        trigger_type: str,
        trigger_event_id: int | None = None,
        dedup_key: str | None = None,
        status: str = "queued",
        params: dict[str, Any] | None = None,
        error: str | None = None,
        created_at: datetime,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
        run_id: str | None = None,
    ) -> str | None:
        """Insert a run; None when `dedup_key` already exists (the run already happened)."""
        identifier = str(uuid.uuid4()) if run_id is None else run_id
        try:
            self._db.conn.execute(
                "INSERT INTO runs "
                "(id, def_type, def_id, trigger_type, trigger_event_id, dedup_key, status, "
                "params_json, error, created_at, started_at, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (identifier, def_type, def_id, trigger_type, trigger_event_id, dedup_key, status,
                 _json(params), error, format_utc(created_at),
                 None if started_at is None else format_utc(started_at),
                 None if finished_at is None else format_utc(finished_at)),
            )
        except sqlite3.IntegrityError:
            if dedup_key is not None:
                seen = self._db.conn.execute(
                    "SELECT 1 FROM runs WHERE dedup_key = ?", (dedup_key,)).fetchone()
                if seen is not None:
                    return None
            raise
        return identifier

    def get(self, run_id: str) -> Run | None:
        row = self._db.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return None if row is None else _run(row)

    def list(
        self, *, limit: int = 50, def_type: str | None = None, def_id: str | None = None,
    ) -> list[Run]:
        sql = "SELECT * FROM runs"
        clauses: list[str] = []
        params: list[Any] = []
        if def_type is not None:
            clauses.append("def_type = ?")
            params.append(def_type)
        if def_id is not None:
            clauses.append("def_id = ?")
            params.append(def_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(limit)
        return [_run(row) for row in self._db.conn.execute(sql, params).fetchall()]

    def find_by_dedup_key(self, dedup_key: str) -> Run | None:
        row = self._db.conn.execute(
            "SELECT * FROM runs WHERE dedup_key = ?", (dedup_key,)).fetchone()
        return None if row is None else _run(row)

    def active_for(self, def_type: str, def_id: str) -> Run | None:
        row = self._db.conn.execute(
            "SELECT * FROM runs WHERE def_type = ? AND def_id = ? AND status IN ('queued', 'running') "
            "ORDER BY created_at LIMIT 1", (def_type, def_id)).fetchone()
        return None if row is None else _run(row)

    def count_started_since(self, def_type: str, def_id: str, since: datetime) -> int:
        row = self._db.conn.execute(
            "SELECT COUNT(*) FROM runs WHERE def_type = ? AND def_id = ? AND started_at IS NOT NULL "
            "AND started_at >= ? AND status NOT IN ('dry_run', 'cancelled')",
            (def_type, def_id, format_utc(since))).fetchone()
        return int(row[0])

    def claim_next(self, now: datetime, *, exclude_defs: object = ()) -> Run | None:
        """Take the oldest queued run (FIFO) and mark it running.

        `exclude_defs` holds "def_type:def_id" keys already executing (the executor passes the
        jobs currently running): those queued runs wait for a later claim instead of running
        in parallel with themselves.
        """
        excluded = sorted(str(key) for key in exclude_defs)  # type: ignore[arg-type]
        sql = "SELECT * FROM runs WHERE status = 'queued'"
        params: list[Any] = []
        if excluded:
            sql += " AND (def_type || ':' || def_id) NOT IN (%s)" % ", ".join("?" for _ in excluded)
            params.extend(excluded)
        sql += " ORDER BY created_at, rowid LIMIT 1"
        row = self._db.conn.execute(sql, params).fetchone()
        if row is None:
            return None
        cursor = self._db.conn.execute(
            "UPDATE runs SET status = 'running', started_at = ? WHERE id = ? AND status = 'queued'",
            (format_utc(now), row["id"]))
        if cursor.rowcount != 1:
            return None
        return self.get(row["id"])

    def interrupt_unfinished(self, now: datetime) -> int:
        """Recover abandoned runs after a restart without repeating external actions."""
        with self._db.transaction():
            self._db.conn.execute(
                "UPDATE run_steps SET status = 'failed', error = 'interrupted' "
                "WHERE finished_at IS NULL AND run_id IN "
                "(SELECT id FROM runs WHERE status IN ('queued', 'running'))")
            cursor = self._db.conn.execute(
                "UPDATE runs SET status = 'interrupted', finished_at = ?, error = 'interrupted' "
                "WHERE status IN ('queued', 'running')", (format_utc(now),))
            return cursor.rowcount

    def finish(
        self, run_id: str, status: str, *, now: datetime, error: str | None = None,
        clear_started: bool = False,
    ) -> bool:
        if status not in ("succeeded", "failed", "interrupted", "cancelled", "dry_run"):
            raise ValueError(f"unexpected final run status: {status}")
        cursor = self._db.conn.execute(
            "UPDATE runs SET status = ?, error = ?, "
            "started_at = CASE WHEN ? THEN NULL ELSE started_at END, finished_at = ? "
            "WHERE id = ? AND status = 'running'",
            (status, error, int(clear_started), format_utc(now), run_id))
        return cursor.rowcount == 1

    # --- steps ---------------------------------------------------------------

    def start_step(
        self, *, run_id: str, step_index: int, name: str, tool: str, args: dict[str, Any] | None,
        now: datetime,
    ) -> int:
        """Insert a step before it runs; an unfinished row is marked failed/interrupted on startup."""
        row = self._db.conn.execute(
            "INSERT INTO run_steps (run_id, step_index, name, tool, args_json, status, started_at) "
            "VALUES (?, ?, ?, ?, ?, 'failed', ?) RETURNING id",
            (run_id, step_index, name, tool, _json(args), format_utc(now))).fetchone()
        return row[0]

    def finish_step(
        self, step_id: int, *, status: str, now: datetime, exit_code: int | None = None,
        stdout_tail: str | None = None, stderr_tail: str | None = None, error: str | None = None,
        duration_ms: int | None = None,
    ) -> None:
        self._db.conn.execute(
            "UPDATE run_steps SET status = ?, exit_code = ?, stdout_tail = ?, stderr_tail = ?, "
            "error = ?, finished_at = ?, duration_ms = ? WHERE id = ?",
            (status, exit_code, stdout_tail, stderr_tail, error, format_utc(now), duration_ms, step_id))

    def insert_step(
        self, *, run_id: str, step_index: int, name: str, tool: str, args: dict[str, Any] | None,
        status: str, now: datetime, error: str | None = None,
    ) -> int:
        """Insert a step that did not run (skipped or dry_run), with no start/finish times."""
        row = self._db.conn.execute(
            "INSERT INTO run_steps (run_id, step_index, name, tool, args_json, status, error, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (run_id, step_index, name, tool, _json(args), status, error, format_utc(now))).fetchone()
        return row[0]

    def steps(self, run_id: str) -> list[RunStep]:
        rows = self._db.conn.execute(
            "SELECT * FROM run_steps WHERE run_id = ? ORDER BY step_index, id", (run_id,)).fetchall()
        return [_step(row) for row in rows]
