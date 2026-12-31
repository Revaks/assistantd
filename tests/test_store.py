import os
import sqlite3
import stat
from contextlib import ExitStack
from pathlib import Path

import pytest

from assistantd.store import migrations as migrations_module
from assistantd.store.db import Database, UnsupportedSchemaError
from assistantd.store.migrations import LATEST_SCHEMA_VERSION, MIGRATIONS, Migration, apply_migrations
from assistantd.store.meta import MetaRepo

EXPECTED = {"schema_migrations", "meta", "monitor_state", "reminders", "events", "runs",
            "run_steps", "definition_state", "pending_confirmations", "outbox",
            "audit_log", "processed_messages"}

# Column names and order exactly as spec §6.2 lists them.
SPEC_COLUMNS = {
    "schema_migrations": ["version", "applied_at"],
    "meta": ["key", "value"],
    "monitor_state": ["monitor_id", "status", "since", "value_json", "details_json", "last_checked_at",
                      "last_error", "consecutive_errors", "pending_status", "pending_since",
                      "last_notified_level", "last_notified_at"],
    "reminders": ["id", "text", "due_at", "created_at", "created_by", "status", "misfire",
                  "snooze_count", "notified_at", "done_at", "cancelled_at"],
    "events": ["id", "ts", "type", "payload_json"],
    "runs": ["id", "def_type", "def_id", "trigger_type", "trigger_event_id", "dedup_key", "status",
             "params_json", "error", "created_at", "started_at", "finished_at"],
    "run_steps": ["id", "run_id", "step_index", "name", "tool", "args_json", "status", "exit_code",
                  "stdout_tail", "stderr_tail", "error", "started_at", "finished_at", "duration_ms"],
    "definition_state": ["def_type", "def_id", "disabled", "disabled_reason", "consecutive_failures",
                         "last_run_at", "anchor_at"],
    "pending_confirmations": ["id", "kind", "def_type", "def_id", "run_payload_json", "channel",
                              "user_id", "created_at", "expires_at", "status", "resolved_at"],
    "outbox": ["id", "channel", "payload_json", "dedup_key", "status", "attempts", "next_attempt_at",
               "last_error", "created_at", "sent_at"],
    "audit_log": ["id", "ts", "actor", "actor_id", "action", "target", "args_redacted_json", "result",
                  "detail", "run_id"],
    "processed_messages": ["channel", "external_id", "processed_at"],
}

TS = "2026-12-19T09:00:00.000Z"
STATUS_INSERTS = {
    "reminders": "INSERT INTO reminders (text, due_at, created_at, status) VALUES ('x', ?, ?, ?)",
    "runs": "INSERT INTO runs (id, def_type, def_id, trigger_type, created_at, status) "
            "VALUES (?, 'job', 'j', 'manual', ?, ?)",
    "run_steps": "INSERT INTO run_steps (run_id, step_index, name, tool, status) VALUES ('r', 0, 'n', 'notify', ?)",
    "outbox": "INSERT INTO outbox (channel, payload_json, next_attempt_at, created_at, status) "
              "VALUES ('desktop', '{}', ?, ?, ?)",
    "pending_confirmations": "INSERT INTO pending_confirmations (kind, def_type, def_id, run_payload_json, "
                             "channel, user_id, created_at, expires_at, status) "
                             "VALUES ('run', 'job', 'j', '{}', 'telegram', 1, ?, ?, ?)",
}
STATUS_SETS = {
    "reminders": {"pending", "notified", "done", "cancelled"},
    "runs": {"queued", "running", "succeeded", "failed", "interrupted", "dry_run", "cancelled"},
    "run_steps": {"succeeded", "failed", "skipped", "dry_run"},
    "outbox": {"pending", "sent", "dead"},
    "pending_confirmations": {"pending", "approved", "denied", "expired"},
}


def open_db(tmp_path, name="state.db"):
    db = Database(tmp_path / name)
    db.open()
    return db


def tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def insert_status(conn, table, status):
    if table == "run_steps":
        conn.execute("INSERT OR IGNORE INTO runs (id, def_type, def_id, trigger_type, created_at) "
                     "VALUES ('r', 'job', 'j', 'manual', ?)", [TS])
    if table == "runs":
        params = [f"r-{status}", TS]
    else:
        params = [TS] * (STATUS_INSERTS[table].count("?") - 1)
    conn.execute(STATUS_INSERTS[table], params + [status])


def index_columns(conn, table):
    result = set()
    for index in conn.execute(f"PRAGMA index_list({table})"):
        if index["origin"] == "c":
            result.add(tuple(row["name"] for row in conn.execute(f"PRAGMA index_info({index['name']})")))
    return result


# --- tests from the plan ---------------------------------------------------


def test_migrations_create_full_schema_and_are_idempotent(tmp_path):
    db = Database(tmp_path / "state.db"); db.open()
    tables_ = {r[0] for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert EXPECTED <= tables_
    apply_migrations(db.conn)  # idempotent
    v = db.conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
    assert v == LATEST_SCHEMA_VERSION


def test_newer_schema_is_rejected(tmp_path):
    path = tmp_path / "state.db"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
    raw.execute("INSERT INTO schema_migrations VALUES (99, '2026-01-01T00:00:00.000Z')")
    raw.commit(); raw.close()
    foreign = sqlite3.connect(path)
    with pytest.raises(UnsupportedSchemaError):
        apply_migrations(foreign)
    assert "99" in str(UnsupportedSchemaError(99))
    foreign.close()
    with pytest.raises(UnsupportedSchemaError):
        Database(path).open()
    # The newer database is left exactly as it was found.
    raw = sqlite3.connect(path)
    assert {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {"schema_migrations"}
    assert raw.execute("SELECT version, applied_at FROM schema_migrations").fetchall() == [(99, "2026-01-01T00:00:00.000Z")]
    raw.close()


def test_transaction_rolls_back_nested_savepoint(tmp_path):
    db = Database(tmp_path / "state.db"); db.open()
    meta = MetaRepo(db)
    with db.transaction():
        meta.set("a", "1")
        with pytest.raises(RuntimeError):
            with db.transaction():
                meta.set("b", "2")
                raise RuntimeError("x")
    assert meta.get("a") == "1" and meta.get("b") is None


# --- schema contract (spec §6.2) -------------------------------------------


def test_schema_has_exactly_the_twelve_spec_tables_with_exact_columns(tmp_path):
    conn = open_db(tmp_path).conn
    assert tables(conn) - {"sqlite_sequence", "otp_codes", "otp_failures", "otp_locks"} == EXPECTED == set(SPEC_COLUMNS)
    for table, columns in SPEC_COLUMNS.items():
        assert [row[1] for row in conn.execute(f"PRAGMA table_info({table})")] == columns, table


@pytest.mark.parametrize("table", sorted(STATUS_SETS))
def test_status_check_constraints_match_the_spec(tmp_path, table):
    conn = open_db(tmp_path).conn
    for status in sorted(STATUS_SETS[table]):
        insert_status(conn, table, status)
    for status in ("snoozed", "FAILED", "", "done"):
        if status not in STATUS_SETS[table]:
            with pytest.raises(sqlite3.IntegrityError):
                insert_status(conn, table, status)
    stored = {row[0] for row in conn.execute(f"SELECT DISTINCT status FROM {table}")}
    assert stored == STATUS_SETS[table]


def test_dedup_keys_are_unique_but_nulls_may_repeat(tmp_path):
    conn = open_db(tmp_path).conn
    add = ("INSERT INTO outbox (channel, payload_json, dedup_key, next_attempt_at, created_at) "
           "VALUES ('desktop', '{}', ?, ?, ?)")
    conn.execute(add, ["k", TS, TS])
    with pytest.raises(sqlite3.IntegrityError) as exc:
        conn.execute(add, ["k", TS, TS])
    assert_is_unique_violation(exc.value, "outbox.dedup_key")
    conn.execute(add, [None, TS, TS])
    conn.execute(add, [None, TS, TS])
    run = ("INSERT INTO runs (id, def_type, def_id, trigger_type, created_at, dedup_key) "
           "VALUES (?, 'job', 'j', 'manual', ?, ?)")
    conn.execute(run, ["r1", TS, "k"])
    with pytest.raises(sqlite3.IntegrityError) as exc:
        conn.execute(run, ["r2", TS, "k"])
    assert_is_unique_violation(exc.value, "runs.dedup_key")
    conn.execute(run, ["r3", TS, None])
    conn.execute(run, ["r4", TS, None])


def assert_is_unique_violation(error, column):
    assert error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE
    assert str(error) == f"UNIQUE constraint failed: {column}"


def test_run_steps_are_deleted_with_their_run(tmp_path):
    conn = open_db(tmp_path).conn
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    insert_status(conn, "run_steps", "succeeded")
    insert_status(conn, "run_steps", "failed")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO run_steps (run_id, step_index, name, tool, status) "
                     "VALUES ('missing', 0, 'n', 'notify', 'succeeded')")
    conn.execute("DELETE FROM runs WHERE id = 'r'")
    assert conn.execute("SELECT COUNT(*) FROM run_steps").fetchone()[0] == 0


def test_indices_from_spec_exist(tmp_path):
    conn = open_db(tmp_path).conn
    assert ("status", "due_at") in index_columns(conn, "reminders")
    assert ("ts",) in index_columns(conn, "events")
    assert ("status", "next_attempt_at") in index_columns(conn, "outbox")


def test_reminder_ids_are_never_reused(tmp_path):
    conn = open_db(tmp_path).conn
    first = conn.execute("INSERT INTO reminders (text, due_at, created_at) VALUES ('a', ?, ?) "
                         "RETURNING id", [TS, TS]).fetchone()[0]
    conn.execute("DELETE FROM reminders")
    second = conn.execute("INSERT INTO reminders (text, due_at, created_at) VALUES ('b', ?, ?) "
                          "RETURNING id", [TS, TS]).fetchone()[0]
    assert second > first


# --- migrations ------------------------------------------------------------


def test_migrations_are_contiguous_and_end_at_the_latest_version():
    versions = [migration.version for migration in MIGRATIONS]
    assert versions == list(range(1, LATEST_SCHEMA_VERSION + 1)) == [1, 2]


def test_failed_migration_is_not_recorded_and_can_be_retried(tmp_path, monkeypatch):
    db = open_db(tmp_path)
    good = Migration(LATEST_SCHEMA_VERSION + 1, "good", ("CREATE TABLE extra (id INTEGER PRIMARY KEY)",))
    broken = Migration(LATEST_SCHEMA_VERSION + 1, "broken", ("CREATE TABLE extra (id INTEGER PRIMARY KEY",))
    monkeypatch.setattr(migrations_module, "MIGRATIONS", MIGRATIONS + (broken,))
    with pytest.raises(sqlite3.Error):
        apply_migrations(db.conn)
    assert db.conn.in_transaction is False
    assert db.conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == LATEST_SCHEMA_VERSION
    assert "extra" not in tables(db.conn)
    monkeypatch.setattr(migrations_module, "MIGRATIONS", MIGRATIONS + (good,))
    apply_migrations(db.conn)
    assert db.conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == LATEST_SCHEMA_VERSION + 1
    assert "extra" in tables(db.conn)


def test_migration_records_the_applied_at_timestamp(tmp_path):
    row = open_db(tmp_path).conn.execute("SELECT version, applied_at FROM schema_migrations ORDER BY version DESC LIMIT 1").fetchone()
    assert row[0] == LATEST_SCHEMA_VERSION
    assert len(row[1]) == 24 and row[1].endswith("Z") and row[1][10] == "T"


# --- Database: open/close and permissions ----------------------------------


def test_open_twice_and_use_after_close_are_rejected(tmp_path):
    db = Database(tmp_path / "state.db")
    with pytest.raises(RuntimeError):
        _ = db.conn
    db.open()
    with pytest.raises(RuntimeError):
        db.open()
    db.close()
    db.close()
    with pytest.raises(RuntimeError):
        _ = db.conn


def test_in_memory_database_needs_no_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = Database(Path(":memory:"))
    db.open()
    assert EXPECTED <= tables(db.conn)
    assert list(tmp_path.iterdir()) == []


def test_database_directory_and_files_are_owner_only_regardless_of_umask(tmp_path):
    previous = os.umask(0o022)
    db_path = tmp_path / "nested" / "data" / "state.db"
    db = Database(db_path)
    try:
        db.open()
    finally:
        os.umask(previous)
    db.close()
    assert stat.S_IMODE(db_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600


def test_wal_files_inherit_the_owner_only_mode_and_vanish_on_close(tmp_path):
    previous = os.umask(0o022)
    db = Database(tmp_path / "state.db")
    try:
        db.open()
        with db.transaction():
            MetaRepo(db).set("k", "v")
        wal = Path(str(tmp_path / "state.db") + "-wal")
        assert wal.exists()
        assert stat.S_IMODE(wal.stat().st_mode) == 0o600
    finally:
        db.close()
        os.umask(previous)
    assert not wal.exists()


def test_existing_database_with_wider_permissions_is_tightened(tmp_path):
    path = tmp_path / "state.db"
    path.write_bytes(b"")
    os.chmod(path, 0o664)
    open_db(tmp_path).close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


# --- Database: transactions ------------------------------------------------


def test_top_level_commit_is_durable_and_rollback_discards(tmp_path):
    db = open_db(tmp_path)
    meta = MetaRepo(db)
    with db.transaction():
        meta.set("kept", "1")
    with pytest.raises(RuntimeError):
        with db.transaction():
            meta.set("dropped", "2")
            raise RuntimeError("boom")
    assert meta.get("kept") == "1" and meta.get("dropped") is None
    db.close()
    db = open_db(tmp_path)
    assert MetaRepo(db).get("kept") == "1" and MetaRepo(db).get("dropped") is None


def test_nested_commit_is_held_until_the_outer_commit(tmp_path):
    db = open_db(tmp_path)
    meta = MetaRepo(db)
    with pytest.raises(RuntimeError):
        with db.transaction():
            with db.transaction():
                meta.set("x", "1")
                with db.transaction():
                    meta.set("y", "2")
            assert all_present(meta, "x", "y")
            raise RuntimeError("abort everything")
    assert meta.get("x") is None and meta.get("y") is None


def all_present(meta, *keys):
    return all(meta.get(key) is not None for key in keys)


def test_nested_rollback_keeps_outer_writes_and_the_outer_transaction_open(tmp_path):
    db = open_db(tmp_path)
    meta = MetaRepo(db)
    with db.transaction():
        meta.set("outer", "1")
        with pytest.raises(ValueError):
            with db.transaction():
                meta.set("inner", "2")
                raise ValueError("only this savepoint")
        assert meta.get("outer") == "1" and meta.get("inner") is None
        assert db.conn.in_transaction is True
        with db.transaction():
            meta.set("after", "3")
    assert (meta.get("outer"), meta.get("inner"), meta.get("after")) == ("1", None, "3")
    assert db.conn.in_transaction is False


def test_transaction_depth_recovers_after_failures_at_every_level(tmp_path):
    db = open_db(tmp_path)
    meta = MetaRepo(db)
    for depth in (1, 2, 3):
        with pytest.raises(RuntimeError):
            with db.transaction():
                with nested(db, depth - 1):
                    raise RuntimeError(f"depth {depth}")
        assert db.conn.in_transaction is False
        with db.transaction():
            meta.set("n", str(depth))
        assert meta.get("n") == str(depth)
        assert db.conn.in_transaction is False


def test_outer_transaction_takes_the_write_lock_at_once_even_after_a_failed_one(tmp_path):
    # BEGIN IMMEDIATE, not a deferred SAVEPOINT: another writer must wait from the first statement,
    # and a failed transaction must not leave the next one starting as a nested one.
    db = open_db(tmp_path)
    other = sqlite3.connect(tmp_path / "state.db", timeout=0.05)
    with pytest.raises(RuntimeError):
        with db.transaction():
            raise RuntimeError("leave no transaction depth behind")
    with db.transaction():
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            other.execute("INSERT INTO meta (key, value) VALUES ('x', 'y')")
    assert db.conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0] == 0
    other.close()


def nested(db, depth):
    stack = ExitStack()
    for _ in range(depth):
        stack.enter_context(db.transaction())
    return stack


def test_database_defaults_are_wal_normal_and_row_factories(tmp_path):
    db = open_db(tmp_path)
    assert db.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert db.conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    assert db.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    row = db.conn.execute("SELECT 1 AS one")
    assert row.fetchone()["one"] == 1


# --- MetaRepo --------------------------------------------------------------


def test_meta_upsert_is_visible_to_other_repositories_on_the_same_database(tmp_path):
    db = open_db(tmp_path)
    meta = MetaRepo(db)
    assert meta.get("missing") is None
    meta.set("k", "1")
    meta.set("k", "2")
    assert MetaRepo(db).get("k") == "2"
    assert db.conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0] == 1


def test_a_symlinked_database_file_is_refused(tmp_path):
    target = tmp_path / "elsewhere.db"
    link = tmp_path / "s.db"
    os.symlink(target, link)
    with pytest.raises(RuntimeError, match="symbolic link"):
        Database(link).open()
    assert not target.exists()                              # nothing was created through the link
