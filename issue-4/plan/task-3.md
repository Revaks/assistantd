### Task 3: Database, migrations, meta and audit

**Files:**
- Create: `src/assistantd/store/__init__.py`, `src/assistantd/store/db.py`, `src/assistantd/store/migrations.py`, `src/assistantd/store/meta.py`, `src/assistantd/audit.py`, `tests/test_store.py`, `tests/test_audit.py`

**Interfaces:**
- Consumes: `timeutil.utc_now`, `timeutil.format_utc`, `timeutil.parse_utc`
- Produces:
  - `db.UnsupportedSchemaError(Exception)`
  - `db.Database(path: Path)` with `open()`, `close()`, `conn` property (`sqlite3.Connection`), `transaction()` context manager (nested calls use SAVEPOINTs)
  - `migrations.LATEST_SCHEMA_VERSION`, `migrations.MIGRATIONS`, `migrations.apply_migrations(conn)`
  - `meta.MetaRepo(db)` with `get(key: str) -> str | None`, `set(key: str, value: str) -> None`
  - `audit.redact_args(value: Any) -> Any`, `audit.AuditLogger(db, now_fn=utc_now)` with `write(*, actor, actor_id=None, action, target=None, args=None, result, detail=None, run_id=None) -> None`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_store.py
import pytest
from assistantd.store.db import Database, UnsupportedSchemaError
from assistantd.store.migrations import apply_migrations
from assistantd.store.meta import MetaRepo

EXPECTED = {"schema_migrations", "meta", "monitor_state", "reminders", "events", "runs",
            "run_steps", "definition_state", "pending_confirmations", "outbox",
            "audit_log", "processed_messages"}

def test_migrations_create_full_schema_and_are_idempotent(tmp_path):
    db = Database(tmp_path / "state.db"); db.open()
    tables = {r[0] for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert EXPECTED <= tables
    apply_migrations(db.conn)  # idempotent
    v = db.conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
    assert v == 1

def test_newer_schema_is_rejected(tmp_path):
    db = Database(tmp_path / "state.db"); db.open()
    db.conn.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
    db.conn.execute("INSERT INTO schema_migrations VALUES (99, '2026-01-01T00:00:00.000Z')")
    db.conn.commit()
    with pytest.raises(UnsupportedSchemaError):
        apply_migrations(db.conn)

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
```

```python
# tests/test_audit.py
import json
from assistantd.audit import AuditLogger, redact_args
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations

def test_redact_args_recurses():
    assert redact_args({"api_token": "x", "nested": {"Password": "y", "ok": 1}, "list": [{"secret": "z"}]}) == \
        {"api_token": "***", "nested": {"Password": "***", "ok": 1}, "list": [{"secret": "***"}]}

def test_audit_logger_persists_redacted_row(tmp_path):
    db = Database(tmp_path / "state.db"); db.open(); apply_migrations(db.conn)
    AuditLogger(db).write(actor="user", action="reminders.create", target="1",
                          args={"text": "hi", "api_token": "SHOULD_NOT_APPEAR"}, result="ok")
    row = db.conn.execute("SELECT actor, action, args_redacted_json, result FROM audit_log").fetchone()
    assert row["actor"] == "user" and row["action"] == "reminders.create" and row["result"] == "ok"
    assert "SHOULD_NOT_APPEAR" not in row["args_redacted_json"]
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest tests/test_store.py tests/test_audit.py -v`
Expected: FAIL with missing modules.

- [ ] **Step 3: Implement**

- `Database.open()` creates parent dirs (`mkdir(parents=True, exist_ok=True)`), connects with `check_same_thread=False, isolation_level=None` (autocommit; explicit transactions only via `transaction()`), sets `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA foreign_keys=ON`, `row_factory=sqlite3.Row`.
- `transaction()`: outermost uses `BEGIN IMMEDIATE` / commit / rollback; nested uses `SAVEPOINT sp_<depth>` / `RELEASE` / `ROLLBACK TO` + `RELEASE` on exception.
- Migration 1 creates all tables from spec §6.2 with exact column names, `status` CHECK constraints matching the spec's status sets, indices on `reminders(status, due_at)`, `events(ts)`, `outbox(status, next_attempt_at)`, and UNIQUE `runs.dedup_key` / `outbox.dedup_key`. `apply_migrations` creates `schema_migrations`, rejects `MAX(version) > LATEST_SCHEMA_VERSION` with `UnsupportedSchemaError`, applies pending migrations in a transaction each, inserts version row.
- `MetaRepo` uses `meta` table upsert (`INSERT ... ON CONFLICT(key) DO UPDATE`).
- `redact_args`: recursive over dict/list; dict keys matching `(?i)(token|password|secret|api_key)` get value `"***"`.
- `AuditLogger.write`: inserts `audit_log` row with `ts=format_utc(now_fn())`, `args_redacted_json=json.dumps(redact_args(args or {}), ensure_ascii=False, separators=(",", ":"))`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_store.py tests/test_audit.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assistantd/store src/assistantd/audit.py tests/test_store.py tests/test_audit.py
git commit -m "feat: add SQLite schema, migrations, meta repo and audit log"
```
