# Local Assistant Stage 1 — Foundation, Reminders, Control API Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver Stage 1 of the local assistant: an autonomous systemd user daemon with validated YAML policy, SQLite state, reminders delivered to Telegram and desktop, Unix-socket JSON-RPC CLI, optional authenticated LAN/Tailscale HTTP API, retrying outbox, startup reconciliation, and tests.

**Architecture:** Single asyncio process `assistantd` composing focused modules: pydantic/YAML config loader, SQLite migrations/repositories, generic `Scheduler` with `DueHandler`s, `ReminderService`, `OutboxSender` with pluggable transports, JSON-RPC dispatcher served over a Unix socket and optional loopback HTTP (bearer token, CIDR allowlist, rate limiting), aiogram Telegram channel, and a thin CLI. The daemon is the only SQLite writer; CLI, Telegram, and HTTP all use the same service layer.

**Tech Stack:** Python ≥ 3.12, asyncio, pydantic v2, PyYAML, SQLite (stdlib), aiogram 3.x + aiohttp, pytest + pytest-asyncio.

**Spec:** `docs/superpowers/specs/2026-12-19-local-assistant-design.md`

**Scope:** This plan implements only Stage 1 (spec §1.3, §15, first row). Stages 2–6 (monitors, rules, jobs, LLM, hardening) get separate plans after Stage 1 ships. `monitors.yaml`, `rules.yaml`, and `jobs.yaml` parsing are not part of this plan; the full database schema from spec §6.2 is created now so later stages add repositories, not migrations. This repository already contains the spec and this plan; Task 1 initializes `.venv` and runs `git init` idempotently.

## Global Constraints

- Python ≥ 3.12; package `assistantd` in `src/`; console scripts `assistantd` (daemon entry) and `assistant` (CLI).
- All timestamps stored as TEXT ISO 8601 UTC with milliseconds and trailing `Z` (e.g. `2026-12-19T09:30:00.000Z`); all datetimes in code are timezone-aware UTC unless explicitly local.
- Durations format `<int><s|m|h|d>`; `0s` is valid; negative, fractional, unknown units reject with `ValueError`.
- Config models: pydantic v2, `ConfigDict(extra="forbid", frozen=True)`; validation errors raise `ConfigError`.
- `network.http.enabled` defaults `false`, bind `127.0.0.1`, port `8787`. When enabled: `allowed_cidrs` non-empty, `token_file` inside config dir, mode `0600`, token at least 32 random bytes.
- `api_token` and `telegram_token` never appear in logs, audit rows, error messages, or YAML.
- Telegram channel accepts only private chats from `policy.telegram.allowed_user_ids`; all other updates are ignored silently.
- Reminder statuses: `pending`, `notified`, `done`, `cancelled`. Snooze returns to `pending`, increments `snooze_count`, clears `notified_at` and `misfire`.
- Outbox statuses: `pending`, `sent`, `dead`. Telegram retries up to 10 attempts with exponential backoff 5s → 1h and honors 429 `retry_after`; permanent 400/401/403 errors go `dead` immediately; desktop has one attempt; `dead` rows are never auto-deleted.
- Reminder misfire = lateness strictly greater than 60 seconds.
- Unix socket `$XDG_RUNTIME_DIR/assistantd/control.sock`, dir 0700, socket 0600, peer UID must equal daemon UID.
- systemd unit: `Type=notify`, `Restart=always`, `RestartSec=5`, `WatchdogSec=60`; `READY=1` after startup reconciliation; `WATCHDOG=1` every 20 seconds; `STOPPING=1` on shutdown.
- Defaults from spec §5.2 are used verbatim (ports, timeouts, retention, limits).

## Review Focus

Uncovered input classes / failure modes implied by the spec; each has a test in the owning task.

1. **Wall-clock jump or laptop suspend:** a reminder that became due during a clock jump must fire promptly rather than after the previously computed sleep expires — `Scheduler.run` caps waits at `max_sleep_seconds` and re-evaluates wall clock (spec §9.1). Test in Task 5.
2. **Malformed or oversized RPC/HTTP input:** invalid JSON, wrong shapes, huge lines/bodies must return JSON-RPC errors or HTTP 413/401 and must not crash the server or leak tracebacks. Tests in Tasks 8 and 9.
3. **Duplicate Telegram update after crash or offset loss:** the same `update_id` must not create a second reminder or reply (`processed_messages` dedup in the same transaction; offset saved after commit). Test in Task 10.
4. **Blank/overlong reminder text and malformed schedule arguments:** must return a clear error and create no reminder or outbox row. Tests in Tasks 6, 10, and 12.
5. **Secret leakage:** `api_token`/`telegram_token` must stay out of config error messages, logs, HTTP auth failure details, and audit rows. Tests in Tasks 2, 3, and 9.

---

### Task 1: Scaffold, paths, time utilities

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `src/assistantd/__init__.py`, `src/assistantd/paths.py`, `src/assistantd/timeutil.py`, `tests/test_paths.py`, `tests/test_timeutil.py`

**Interfaces:**
- Consumes: none
- Produces:
  - `assistantd.__version__ = "0.1.0"`
  - `paths.DataPaths` frozen dataclass with fields `config_dir`, `data_dir`, `runtime_dir`, `db_path`, `socket_path`, `telegram_token_path` (all `Path`)
  - `paths.default_paths(env: Mapping[str, str] | None = None, *, home: Path | None = None, uid: int | None = None) -> DataPaths`
  - `timeutil.utc_now() -> datetime`, `format_utc(dt: datetime) -> str`, `parse_utc(value: str) -> datetime`, `parse_duration(value: str) -> timedelta`, `parse_reminder_due(*, at: str | None, in_: str | None, now: datetime, local_tz: tzinfo | None = None) -> datetime`

- [ ] **Step 1: Initialize repository and virtualenv**

```bash
git init -b main  # idempotent; repository already exists
python3 -m venv .venv
```

Create `pyproject.toml` with setuptools backend, project `assistantd` version `0.1.0`, `requires-python = ">=3.12"`, dependencies `pydantic>=2.7,<3`, `PyYAML>=6.0`, `aiogram>=3.7,<4`, `aiohttp>=3.9,<4`; optional `dev` dependencies `pytest>=8.0`, `pytest-asyncio>=0.23`; scripts `assistantd = "assistantd.__main__:main"` and `assistant = "assistantd.cli:main"`; setuptools package discovery `where = ["src"]`; `[tool.pytest.ini_options]` with `asyncio_mode = "auto"` and `testpaths = ["tests"]`. `.gitignore` excludes `.venv/`, `__pycache__/`, `.pytest_cache/`, `*.egg-info/`, `*.db`, `*.db-wal`, `*.db-shm`.

- [ ] **Step 2: Write failing tests**

```python
# tests/test_timeutil.py
from datetime import datetime, timedelta, timezone
import pytest
from assistantd.timeutil import format_utc, parse_duration, parse_reminder_due, parse_utc

def test_parse_duration_units():
    assert parse_duration("30s") == timedelta(seconds=30)
    assert parse_duration("2h") == timedelta(hours=2)
    assert parse_duration("0s") == timedelta(0)

@pytest.mark.parametrize("bad", ["30", "1.5h", "-5m", "5x", ""])
def test_parse_duration_rejects_bad_format(bad):
    with pytest.raises(ValueError):
        parse_duration(bad)

def test_parse_reminder_due_relative():
    now = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
    assert parse_reminder_due(at=None, in_="30m", now=now) == now + timedelta(minutes=30)

def test_parse_reminder_due_naive_at_uses_local_tz():
    now = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
    due = parse_reminder_due(at="2026-12-19T12:00:00", in_=None, now=now,
                             local_tz=timezone(timedelta(hours=3)))
    assert due == datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)

def test_parse_reminder_due_requires_exactly_one():
    now = datetime(2026, 12, 19, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        parse_reminder_due(at=None, in_=None, now=now)
    with pytest.raises(ValueError):
        parse_reminder_due(at="2026-12-19T10:00:00Z", in_="30m", now=now)

def test_utc_format_roundtrip_keeps_milliseconds():
    dt = datetime(2026, 12, 19, 9, 30, 0, 123000, tzinfo=timezone.utc)
    assert format_utc(dt) == "2026-12-19T09:30:00.123Z"
    assert parse_utc("2026-12-19T09:30:00.123Z") == dt
```

```python
# tests/test_paths.py
from pathlib import Path
from assistantd.paths import default_paths

def test_default_paths_use_xdg(tmp_path):
    env = {"XDG_CONFIG_HOME": str(tmp_path / "c"), "XDG_DATA_HOME": str(tmp_path / "d"),
           "XDG_RUNTIME_DIR": str(tmp_path / "r")}
    p = default_paths(env=env, home=tmp_path / "h", uid=1000)
    assert p.config_dir == tmp_path / "c/assistantd"
    assert p.db_path == tmp_path / "d/assistantd/state.db"
    assert p.socket_path == tmp_path / "r/assistantd/control.sock"
    assert p.telegram_token_path == tmp_path / "c/assistantd/secrets/telegram_token"

def test_default_paths_fallback_runtime(tmp_path):
    p = default_paths(env={}, home=tmp_path / "h", uid=1000)
    assert p.runtime_dir == Path("/run/user/1000/assistantd")
```

- [ ] **Step 3: Run tests to verify they fail**

Run: `.venv/bin/pip install -e ".[dev]" && .venv/bin/pytest tests/test_paths.py tests/test_timeutil.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'assistantd.paths'`.

- [ ] **Step 4: Implement `paths.py` and `timeutil.py`**

`default_paths`: `config_dir = (env.get("XDG_CONFIG_HOME") or home/".config")/"assistantd"`; `data_dir = (env.get("XDG_DATA_HOME") or home/".local/share")/"assistantd"`; `db_path = data_dir/"state.db"`; `runtime_base = env.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"`; `runtime_dir = Path(runtime_base)/"assistantd"`; `socket_path = runtime_dir/"control.sock"`; `telegram_token_path = config_dir/"secrets/telegram_token"`. Default `home = Path.home()`, `uid = os.getuid()`.

`timeutil`: duration regex `^(\d+)([smhd])$`; `format_utc` converts to UTC and emits `strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"`; `parse_utc` uses `datetime.fromisoformat(value.replace("Z", "+00:00"))`, requires `tzinfo` not None, returns UTC; `parse_reminder_due` requires exactly one of `at`/`in_` (else `ValueError`), `in_` adds duration to `now`, `at` parses ISO 8601 and attaches `local_tz` (or `datetime.now().astimezone().tzinfo` if `None`) when naive, converts result to UTC.

- [ ] **Step 5: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_paths.py tests/test_timeutil.py -v`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add pyproject.toml .gitignore src/assistantd tests/test_paths.py tests/test_timeutil.py
git commit -m "chore: scaffold assistantd with paths and time utilities"
```

---

### Task 2: Policy config models and loader

**Files:**
- Create: `src/assistantd/config/__init__.py`, `src/assistantd/config/models.py`, `src/assistantd/config/loader.py`, `tests/test_config.py`

**Interfaces:**
- Consumes: `timeutil.utc_now`, `timeutil.parse_duration`
- Produces:
  - pydantic models in `models.py`: `TelegramConfig`, `DesktopConfig`, `HttpConfig`, `TailscaleConfig`, `NetworkConfig`, `ScriptSandboxConfig`, `ScriptConfig`, `SystemctlRuleConfig`, `DefaultsConfig`, `RetentionConfig`, `LlmConfig`, `PolicyConfig`
  - `loader.ConfigError(Exception)` with attribute `errors: list[str]`
  - `loader.ConfigSnapshot` frozen dataclass: `config_dir: Path`, `policy: PolicyConfig`, `config_hash: str`, `loaded_at: datetime`, `api_token: str | None`, `telegram_token: str | None`
  - `loader.ConfigLoader(config_dir: Path, *, clock: Callable[[], datetime] = utc_now)` with `snapshot` property, `load_initial() -> ConfigSnapshot`, `reload() -> ConfigSnapshot`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_config.py
import os, pytest
from assistantd.config.loader import ConfigError, ConfigLoader

def write(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.chmod(path, mode)

def test_missing_policy_uses_defaults(tmp_path):
    snap = ConfigLoader(tmp_path).load_initial()
    assert snap.policy.network.http.enabled is False
    assert snap.policy.desktop.enabled is True
    assert len(snap.config_hash) == 64 and snap.api_token is None

def test_unknown_field_rejected(tmp_path):
    write(tmp_path / "policy.yaml", "desktop:\n  bogus: 1\n")
    with pytest.raises(ConfigError) as exc:
        ConfigLoader(tmp_path).load_initial()
    assert "desktop" in " ".join(exc.value.errors)

def test_http_enabled_requires_valid_token_file(tmp_path):
    write(tmp_path / "policy.yaml", "network:\n  http:\n    enabled: true\n")
    with pytest.raises(ConfigError):
        ConfigLoader(tmp_path).load_initial()
    tok = "t" * 48
    write(tmp_path / "secrets/api_token", tok + "\n", 0o644)
    with pytest.raises(ConfigError):
        ConfigLoader(tmp_path).load_initial()
    os.chmod(tmp_path / "secrets/api_token", 0o600)
    snap = ConfigLoader(tmp_path).load_initial()
    assert snap.api_token == tok

def test_script_path_escape_and_non_executable_rejected(tmp_path):
    write(tmp_path / "scripts/ok.sh", "#!/bin/sh\n", 0o755)
    write(tmp_path / "policy.yaml", "scripts:\n  ok:\n    path: scripts/ok.sh\n")
    assert "ok" in ConfigLoader(tmp_path).load_initial().policy.scripts
    write(tmp_path / "policy.yaml", "scripts:\n  bad:\n    path: ../evil.sh\n")
    with pytest.raises(ConfigError):
        ConfigLoader(tmp_path).load_initial()
    write(tmp_path / "scripts/noexec.sh", "#!/bin/sh\n", 0o644)
    write(tmp_path / "policy.yaml", "scripts:\n  bad:\n    path: scripts/noexec.sh\n")
    with pytest.raises(ConfigError):
        ConfigLoader(tmp_path).load_initial()

def test_reload_invalid_keeps_snapshot_and_valid_updates(tmp_path):
    loader = ConfigLoader(tmp_path)
    first = loader.load_initial()
    write(tmp_path / "policy.yaml", "desktop:\n  bogus: 1\n")
    with pytest.raises(ConfigError):
        loader.reload()
    assert loader.snapshot == first
    write(tmp_path / "policy.yaml", "desktop:\n  enabled: false\n")
    second = loader.reload()
    assert second.policy.desktop.enabled is False and second.config_hash != first.config_hash
```

```python
def test_config_error_does_not_include_api_token(tmp_path):
    tok = "Z" * 40
    write(tmp_path / "secrets/api_token", tok + "\n", 0o644)
    write(tmp_path / "policy.yaml", "network:\n  http:\n    enabled: true\n")
    with pytest.raises(ConfigError) as exc:
        ConfigLoader(tmp_path).load_initial()
    assert tok not in " ".join(exc.value.errors)

def test_http_enabled_requires_nonempty_cidrs(tmp_path):
    write(tmp_path / "secrets/api_token", "t" * 48, 0o600)
    write(tmp_path / "policy.yaml", "network:\n  http:\n    enabled: true\n    allowed_cidrs: []\n")
    with pytest.raises(ConfigError):
        ConfigLoader(tmp_path).load_initial()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest tests/test_config.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'assistantd.config'`.

- [ ] **Step 3: Implement models and loader**

All models use `ConfigDict(extra="forbid", frozen=True)`. Defaults exactly from spec §5.2. Validators:
- Duration fields (`ScriptConfig.timeout`, all `DefaultsConfig` duration strings, `LlmConfig.timeout`) validate through `parse_duration`.
- `HttpConfig.allowed_cidrs`: each validated with `ipaddress.ip_network(value, strict=False)`; `port` 1–65535.
- `TelegramConfig.allowed_user_ids`: `min_length=1`.
- `SystemctlRuleConfig.actions`: non-empty list of `Literal["start", "stop", "restart"]`; `scope: Literal["system", "user"] = "system"`.

Loader:
- Missing `policy.yaml` on `load_initial()` yields default `PolicyConfig`; YAML parse errors become `ConfigError` with `file:line` when available.
- pydantic `ValidationError` transformed into `ConfigError` lines `"<loc>: <msg>"` (never echo file contents or tokens).
- Post-validation `_validate_policy(policy, config_dir) -> tuple[str | None, str | None]` (api_token, telegram_token):
  - each `scripts.<name>.path`: relative path, resolved path must stay inside `config_dir.resolve()`, be a regular executable file;
  - duplicate `(unit, scope)` in `systemctl` rejected;
  - if `network.http.enabled` and `allowed_cidrs` is empty → `ConfigError`;
  - `network.http.token_file`: relative, inside config dir; if `http.enabled` the file must exist, have mode with `mode & 0o077 == 0`, and `len(content.strip().encode()) >= 32`; return stripped token; error messages mention path/permissions/size only, never content;
  - `secrets/telegram_token`: if it exists, validate mode `mode & 0o077 == 0` and non-empty stripped content, return it; if missing return `None`;
  - API token is validated even when HTTP is disabled only for path safety (file may be absent).
- `config_hash = hashlib.sha256(policy.model_dump_json().encode()).hexdigest()`.
- `reload()` keeps previous snapshot on any error; `load_initial()` sets snapshot on success.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_config.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assistantd/config tests/test_config.py
git commit -m "feat: add policy config models and validated loader"
```

---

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

---

### Task 4: Reminder, outbox, and processed-message repositories

**Files:**
- Create: `src/assistantd/store/reminders.py`, `src/assistantd/store/outbox.py`, `src/assistantd/store/processed.py`, `tests/test_repos.py`

**Interfaces:**
- Consumes: `Database`, `format_utc`, `parse_utc`
- Produces:
  - `reminders.Reminder` frozen dataclass (`id, text, due_at, created_at, created_by, status, misfire, snooze_count, notified_at, done_at, cancelled_at`); `reminders.ReminderRepo(db)` with `add(*, text, due_at, created_by, now) -> Reminder`, `get(id) -> Reminder | None`, `list(status: str | None = None) -> list[Reminder]`, `due_pending(now) -> list[Reminder]`, `next_due_at() -> datetime | None`, `mark_notified(id, *, now, misfire) -> bool`, `mark_done(id, *, now) -> bool`, `snooze(id, *, minutes, now) -> bool`, `cancel(id, *, now) -> bool`, `count_by_status() -> dict[str, int]`
  - `outbox.OutboxMessage` frozen dataclass (`id, channel, payload: dict, dedup_key, status, attempts, next_attempt_at, last_error, created_at, sent_at`); `outbox.OutboxRepo(db)` with `enqueue(*, channel, payload, dedup_key=None, now) -> int | None`, `get(id) -> OutboxMessage | None`, `due(now, *, limit=50) -> list[OutboxMessage]`, `next_due_at() -> datetime | None`, `mark_sent(id, *, now) -> None`, `schedule_retry(id, *, attempts, next_attempt_at, error) -> None`, `mark_dead(id, *, attempts, error) -> None`, `count_pending() -> int`, `count_dead() -> int`, `prune_sent(*, before) -> int`
  - `processed.ProcessedRepo(db)` with `mark_once(channel, external_id, now) -> bool`, `prune(*, before) -> int`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_repos.py
from datetime import datetime, timedelta, timezone
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.reminders import ReminderRepo
from assistantd.store.outbox import OutboxRepo
from assistantd.store.processed import ProcessedRepo

NOW = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)

def make_db(tmp_path):
    db = Database(tmp_path / "state.db"); db.open(); apply_migrations(db.conn); return db

def test_reminder_lifecycle(tmp_path):
    db = make_db(tmp_path); repo = ReminderRepo(db)
    r = repo.add(text="tea", due_at=NOW + timedelta(minutes=5), created_by="user", now=NOW)
    assert repo.due_pending(NOW) == [] and repo.next_due_at() == r.due_at
    assert repo.mark_notified(r.id, now=NOW + timedelta(minutes=5), misfire=False) is True
    assert repo.mark_notified(r.id, now=NOW + timedelta(minutes=6), misfire=False) is False
    assert repo.snooze(r.id, minutes=10, now=NOW + timedelta(minutes=6)) is True
    r2 = repo.get(r.id)
    assert r2.status == "pending" and r2.snooze_count == 1 and r2.notified_at is None
    assert r2.due_at == NOW + timedelta(minutes=16)
    assert repo.mark_done(r.id, now=NOW + timedelta(minutes=7)) is True
    assert repo.mark_done(r.id, now=NOW + timedelta(minutes=8)) is False
    assert repo.count_by_status()["done"] == 1

def test_outbox_dedup_and_queries(tmp_path):
    db = make_db(tmp_path); repo = OutboxRepo(db)
    first = repo.enqueue(channel="desktop", payload={"text": "a"}, dedup_key="k1", now=NOW)
    assert first is not None
    assert repo.enqueue(channel="desktop", payload={"text": "b"}, dedup_key="k1", now=NOW) is None
    m = repo.get(first)
    assert m.payload == {"text": "a"} and m.status == "pending"
    repo.schedule_retry(first, attempts=1, next_attempt_at=NOW + timedelta(seconds=5), error="net")
    assert repo.due(NOW) == []
    assert len(repo.due(NOW + timedelta(seconds=5))) == 1
    repo.mark_sent(first, now=NOW + timedelta(seconds=6))
    assert repo.get(first).status == "sent" and repo.prune_sent(before=NOW + timedelta(days=8)) == 1

def test_processed_mark_once(tmp_path):
    db = make_db(tmp_path); repo = ProcessedRepo(db)
    assert repo.mark_once("telegram", "42", NOW) is True
    assert repo.mark_once("telegram", "42", NOW) is False
    assert repo.prune(before=NOW + timedelta(days=8)) == 1
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest tests/test_repos.py -v`
Expected: FAIL with missing modules.

- [ ] **Step 3: Implement repositories**

- All date comparisons use `format_utc` strings (fixed-width UTC format sorts lexicographically) and `parse_utc` on read.
- `mark_notified`: conditional `UPDATE ... WHERE id=? AND status='pending'`, returns `rowcount == 1`.
- `mark_done`/`snooze`/`cancel`: `WHERE status IN ('pending','notified')`; snooze checks `1 <= minutes <= 10080` (else raises `ValueError`), sets `due_at=now+minutes`, `status='pending'`, `snooze_count=snooze_count+1`, `notified_at=NULL`, `misfire=0`; returns `rowcount == 1`.
- `outbox.enqueue`: catches `sqlite3.IntegrityError` on `dedup_key` and returns `None`; stores payload with `json.dumps(..., ensure_ascii=False, separators=(",", ":"))`.
- `due`: `status='pending' AND next_attempt_at <= ? ORDER BY next_attempt_at, id LIMIT ?`.
- `next_due_at`: min `next_attempt_at` where `status='pending'`; `prune_sent`: delete `status='sent' AND sent_at < before`.
- `processed.mark_once`: `INSERT OR IGNORE INTO processed_messages ...`, returns `cursor.rowcount == 1`; `prune` deletes `processed_at < before`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_repos.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assistantd/store tests/test_repos.py
git commit -m "feat: add reminder, outbox and processed repositories"
```

---

### Task 5: Generic scheduler

**Files:**
- Create: `src/assistantd/scheduler.py`, `tests/test_scheduler.py`

**Interfaces:**
- Consumes: `timeutil.utc_now`
- Produces:
  - `scheduler.DueHandler` Protocol: `next_due() -> datetime | None`; `async def fire_due(now: datetime) -> None`
  - `scheduler.Scheduler(handlers: Sequence[DueHandler], *, now: Callable[[], datetime] = utc_now, max_sleep_seconds: float = 60.0)` with `wake() -> None`, `stop() -> None`, `async tick(now: datetime | None = None) -> float | None`, `async run() -> None`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_scheduler.py
import asyncio
from datetime import datetime, timedelta, timezone
from assistantd.scheduler import Scheduler

T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)

class Handler:
    def __init__(self, due=None): self.due, self.fired = due, []
    def next_due(self): return self.due
    async def fire_due(self, now):
        self.fired.append(now)
        if self.due and self.due <= now: self.due = None

async def test_tick_fires_due_and_returns_delay():
    h = Handler(T0 + timedelta(seconds=30))
    s = Scheduler([h], now=lambda: T0)
    assert await s.tick(T0) == 30.0 and h.fired == []
    h.due = T0 - timedelta(seconds=1)
    assert await s.tick(T0) == None and h.fired == [T0]

async def test_tick_returns_none_without_deadlines():
    s = Scheduler([Handler()], now=lambda: T0)
    assert await s.tick(T0) is None

async def test_handler_exception_does_not_stop_other_handlers():
    class Bad(Handler):
        async def fire_due(self, now): raise RuntimeError("boom")
    good = Handler(T0)
    s = Scheduler([Bad(T0), good], now=lambda: T0)
    assert await s.tick(T0) is None
    assert good.fired == [T0]

async def test_run_fires_when_woken_and_detects_clock_jump():
    now = {"t": T0}
    h = Handler()
    s = Scheduler([h], now=lambda: now["t"], max_sleep_seconds=0.01)
    task = asyncio.create_task(s.run())
    await asyncio.sleep(0.02)
    h.due = now["t"] + timedelta(seconds=120)   # far in the future
    s.wake()
    await asyncio.sleep(0.02)
    now["t"] = h.due + timedelta(seconds=1)      # wall clock jumps forward
    for _ in range(50):
        if h.fired: break
        await asyncio.sleep(0.01)
    s.stop(); await asyncio.wait_for(task, 1.0)
    assert h.fired == [now["t"]]
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest tests/test_scheduler.py -v`
Expected: FAIL with missing module.

- [ ] **Step 3: Implement `Scheduler`**

`tick(now=None)`: use `now or self._now()`; for each handler call `fire_due(current)` inside `try/except Exception: log exception and continue`; then compute earliest `next_due()` across handlers; return `max(0.0, (earliest - current).total_seconds())` or `None`.

`run()` loop until `_stopped`: `self._wake.clear()`, `delay = await self.tick()`, if `delay is None`: wait on `_wake`; else `await asyncio.wait_for(self._wake.wait(), timeout=min(delay, self._max_sleep_seconds))` catching `TimeoutError`. `wake()` sets `_wake`; `stop()` sets `_stopped` and wakes.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_scheduler.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assistantd/scheduler.py tests/test_scheduler.py
git commit -m "feat: add wakeable scheduler with bounded sleep and clock-jump handling"
```

---

### Task 6: Reminder service and delivery

**Files:**
- Create: `src/assistantd/reminders.py`, `tests/test_reminders.py`

**Interfaces:**
- Consumes: `Database`, `Reminder`, `ReminderRepo`, `OutboxRepo`, `AuditLogger`, `format_utc`, `utc_now`, `DueHandler`
- Produces:
  - `ReminderNotFoundError(Exception)`, `InvalidReminderStateError(Exception)`
  - `ReminderService(*, db, repo, outbox, desktop_enabled: Callable[[], bool], telegram_enabled: Callable[[], bool], now: Callable[[], datetime] = utc_now, audit: AuditLogger | None = None, on_change: Callable[[], None] = lambda: None, on_outbox: Callable[[], None] = lambda: None)`
    - `create(*, text: str, due_at: datetime, created_by: str) -> Reminder`
    - `list(status: str | None = None) -> list[Reminder]`
    - `done(reminder_id: int, *, actor_id: str = "user") -> Reminder`
    - `snooze(reminder_id: int, minutes: int, *, actor_id: str = "user") -> Reminder`
    - `cancel(reminder_id: int, *, actor_id: str = "user") -> Reminder`
    - `count_by_status() -> dict[str, int]`
    - `async fire_due(now: datetime) -> None`, `next_due() -> datetime | None`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_reminders.py
from datetime import datetime, timedelta, timezone
import pytest
from assistantd.audit import AuditLogger
from assistantd.reminders import ReminderService, ReminderNotFoundError, InvalidReminderStateError
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.reminders import ReminderRepo
from assistantd.store.outbox import OutboxRepo

T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)

def make(tmp_path, desktop=True, telegram=True):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    repo, outbox = ReminderRepo(db), OutboxRepo(db)
    svc = ReminderService(db=db, repo=repo, outbox=outbox,
                          desktop_enabled=lambda: desktop, telegram_enabled=lambda: telegram,
                          now=lambda: T0, audit=AuditLogger(db, now_fn=lambda: T0))
    return svc, repo, outbox, db

async def test_fire_due_enqueues_both_channels_once(tmp_path):
    svc, repo, outbox, db = make(tmp_path)
    r = svc.create(text="tea", due_at=T0, created_by="user")
    await svc.fire_due(T0)
    assert repo.get(r.id).status == "notified"
    msgs = outbox.due(T0 + timedelta(seconds=1))
    assert {m.channel for m in msgs} == {"telegram", "desktop"}
    tg = next(m for m in msgs if m.channel == "telegram").payload
    cb = [b["callback_data"] for row in tg["inline_keyboard"] for b in row]
    assert cb == [f"reminder:done:{r.id}", f"reminder:snooze:{r.id}:10", f"reminder:snooze:{r.id}:60"]
    await svc.fire_due(T0)
    assert len(outbox.due(T0 + timedelta(seconds=1))) == 2

async def test_misfire_flag_and_text_after_60s(tmp_path):
    svc, repo, outbox, db = make(tmp_path)
    svc.create(text="late", due_at=T0, created_by="user")
    await svc.fire_due(T0 + timedelta(seconds=60))
    assert repo.list()[0].misfire is False
    svc2, repo2, outbox2, db2 = make(tmp_path / "b")
    svc2.create(text="late", due_at=T0, created_by="user")
    await svc2.fire_due(T0 + timedelta(seconds=61))
    assert repo2.list()[0].misfire is True
    text = next(m for m in outbox2.due(T0 + timedelta(minutes=2)) if m.channel == "desktop").payload["text"]
    assert text.startswith("⏰ Пропущено")

def test_validation_and_state_errors(tmp_path):
    svc, repo, outbox, db = make(tmp_path)
    with pytest.raises(ValueError): svc.create(text="   ", due_at=T0, created_by="user")
    with pytest.raises(ValueError): svc.create(text="x" * 4097, due_at=T0, created_by="user")
    r = svc.create(text="ok", due_at=T0, created_by="user")
    svc.snooze(r.id, 10, actor_id="telegram")
    assert repo.get(r.id).snooze_count == 1
    svc.done(r.id)
    with pytest.raises(InvalidReminderStateError): svc.cancel(r.id)
    with pytest.raises(ReminderNotFoundError): svc.done(9999)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest tests/test_reminders.py -v`
Expected: FAIL with missing module.

- [ ] **Step 3: Implement `ReminderService`**

- `create`: `text = text.strip()`; reject empty or `len > 4096` with `ValueError`; require aware `due_at`, convert to UTC; inside `with db.transaction()` insert via repo and write audit `actor="user", actor_id=created_by, action="reminders.create", target=str(id), result="ok"`; call `on_change()` after the transaction exits.
- `done`/`snooze`/`cancel`: inside `with db.transaction()` call repo method; if `False`, raise `ReminderNotFoundError` when `get(id) is None` else `InvalidReminderStateError`; write audit action `reminders.done|snooze|cancel`, `actor_id=actor_id`; `snooze` lets repo `ValueError` for bad minutes propagate (validate `minutes` 1..10080).
- `fire_due(now)`: for each `repo.due_pending(now)`: `misfire = (now - due_at) > timedelta(seconds=60)`; in transaction: `mark_notified(id, now=now, misfire=misfire)` (skip if False); display text = original text prefixed with `"⏰ Пропущено (было " + due_at.astimezone().strftime("%Y-%m-%d %H:%M") + "): "` when misfire; if `telegram_enabled()` enqueue payload `{"text": display, "inline_keyboard": [[{"text": "Готово", "callback_data": f"reminder:done:{id}"}], [{"text": "Отложить 10 мин", "callback_data": f"reminder:snooze:{id}:10"}, {"text": "Отложить 1 ч", "callback_data": f"reminder:snooze:{id}:60"}]]}`; if `desktop_enabled()` enqueue payload `{"text": display, "severity": "warning" if misfire else "info"}`. After a transaction that enqueued at least one message, call `on_outbox()` so the sender wakes.
- `next_due()` delegates to `repo.next_due_at()`; `count_by_status()` delegates to repo.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_reminders.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assistantd/reminders.py tests/test_reminders.py
git commit -m "feat: add reminder service with transactional delivery and misfire handling"
```

---

### Task 7: Delivery base, desktop channel, outbox sender

**Files:**
- Create: `src/assistantd/channels/__init__.py`, `src/assistantd/channels/base.py`, `src/assistantd/channels/desktop.py`, `src/assistantd/outbox_sender.py`, `tests/test_desktop.py`, `tests/test_outbox_sender.py`

**Interfaces:**
- Consumes: `Database`, `OutboxMessage`, `OutboxRepo`, `AuditLogger`, `utc_now`
- Produces:
  - `channels.base.DeliveryError(Exception)` with `retryable: bool = True`, `retry_after: float | None = None`; `PermanentDeliveryError(DeliveryError)` (`retryable=False`); `OutboxTransport` Protocol with `async send(payload: dict) -> None`
  - `channels.desktop.DesktopChannel(*, enabled: bool, binary: str = "notify-send", runner: Callable[[list[str], dict[str, str]], Awaitable[int]] | None = None, env: Mapping[str, str] | None = None)` with `async send(payload: dict) -> None`
  - `outbox_sender.OutboxSender(*, db, repo, transports: Mapping[str, OutboxTransport], now_fn: Callable[[], datetime] = utc_now, audit: AuditLogger | None = None, max_attempts: int = 10)` with `wake()`, `stop()`, `async process_due(now: datetime | None = None) -> int`, `next_due() -> datetime | None`, `async run() -> None`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_desktop.py
import pytest
from assistantd.channels.desktop import DesktopChannel
from assistantd.channels.base import DeliveryError

async def test_desktop_command_and_urgency():
    calls = []
    async def runner(argv, env): calls.append((argv, env)); return 0
    ch = DesktopChannel(enabled=True, runner=runner, env={"XDG_RUNTIME_DIR": "/run/user/1"})
    await ch.send({"text": "hello", "severity": "critical"})
    argv, env = calls[0]
    assert argv[:3] == ["notify-send", "--app-name=assistantd", "--urgency"]
    assert argv[3] == "critical" and argv[4] == "hello"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1/bus"

async def test_desktop_failure_raises_permanent():
    async def runner(argv, env): return 1
    ch = DesktopChannel(enabled=True, runner=runner)
    with pytest.raises(DeliveryError) as exc:
        await ch.send({"text": "x", "severity": "info"})
    assert exc.value.retryable is False
```

```python
# tests/test_outbox_sender.py
from datetime import datetime, timedelta, timezone
from assistantd.outbox_sender import OutboxSender
from assistantd.channels.base import DeliveryError, PermanentDeliveryError
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo

T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)

class Transport:
    def __init__(self, errors=None): self.errors, self.sent = list(errors or []), []
    async def send(self, payload):
        if self.errors:
            e = self.errors.pop(0)
            if e: raise e
        self.sent.append(payload)

def make(tmp_path, transports, max_attempts=10):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    repo = OutboxRepo(db)
    return repo, OutboxSender(db=db, repo=repo, transports=transports, now_fn=lambda: T0, max_attempts=max_attempts)

async def test_retry_backoff_then_dead(tmp_path):
    tr = Transport([DeliveryError("net")] * 3)
    repo, sender = make(tmp_path, {"telegram": tr})
    mid = repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    assert await sender.process_due(T0) == 1
    m = repo.get(mid); assert m.attempts == 1 and m.next_attempt_at == T0 + timedelta(seconds=5)
    assert await sender.process_due(T0) == 0
    for delay in (5, 10, 20):
        repo.schedule_retry(mid, attempts=repo.get(mid).attempts, next_attempt_at=T0 + timedelta(seconds=delay), error="net")
    # 10 attempts end in dead
    repo2, sender2 = make(tmp_path / "b", {"telegram": Transport([DeliveryError("e")] * 10)}, max_attempts=10)
    m2 = repo2.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    for i in range(10):
        await sender2.process_due(repo2.get(m2).next_attempt_at)
    assert repo2.get(m2).status == "dead"
    assert await sender2.process_due(T0 + timedelta(days=1)) == 0

async def test_permanent_error_and_desktop_single_attempt(tmp_path):
    repo, sender = make(tmp_path, {"telegram": Transport([PermanentDeliveryError("bad")]),
                                   "desktop": Transport([DeliveryError("no notify-send")])})
    tg = repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    ds = repo.enqueue(channel="desktop", payload={"text": "y"}, now=T0)
    await sender.process_due(T0)
    assert repo.get(tg).status == "dead" and repo.get(ds).status == "dead"

async def test_retry_after_honored(tmp_path):
    tr = Transport([DeliveryError("429", retry_after=30)])
    repo, sender = make(tmp_path, {"telegram": tr})
    mid = repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    await sender.process_due(T0)
    assert repo.get(mid).next_attempt_at == T0 + timedelta(seconds=30)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest tests/test_desktop.py tests/test_outbox_sender.py -v`
Expected: FAIL with missing modules.

- [ ] **Step 3: Implement**

- `DesktopChannel.send`: if `not enabled` raise `PermanentDeliveryError("desktop disabled")`; build argv `[binary, "--app-name=assistantd", "--urgency", urgency, text]` with `severity` mapping `info→low`, `warning→normal`, `critical→critical` (default `info`); env copy of `env` or `os.environ`; if `DBUS_SESSION_BUS_ADDRESS` missing and `XDG_RUNTIME_DIR` set, set `DBUS_SESSION_BUS_ADDRESS="unix:path=<XDG_RUNTIME_DIR>/bus"`; default runner executes `asyncio.create_subprocess_exec(*argv, env=env)` and returns `returncode`; any OSError/non-zero/exception becomes `PermanentDeliveryError(str(exc))`.
- `OutboxSender.process_due(now=None)`: `now = now or self._now()`; iterate `repo.due(now)`; pop transport by `msg.channel` (missing transport → `mark_dead` with error `"no transport"`); call `await transport.send(msg.payload)`; success → `repo.mark_sent(id, now=now)`; `DeliveryError`:
  - `attempts = msg.attempts + 1`;
  - `dead` if `msg.channel == "desktop"` or `not err.retryable` or `attempts >= max_attempts`: `repo.mark_dead(id, attempts=attempts, error=str(err))`, write audit `action="outbox.dead"`, `target=str(id)`;
  - else delay = `err.retry_after` if not None else `min(3600.0, 5.0 * 2 ** (attempts - 1))`; `repo.schedule_retry(id, attempts=attempts, next_attempt_at=now + timedelta(seconds=delay), error=str(err))`.
  - Unexpected non-`DeliveryError` exception is logged and treated as a retryable `DeliveryError(str(exc))`.
- `run()`/`wake()`/`stop()`: same wakeable loop shape as `Scheduler`, sleeping until `min(delay, 60.0)` or when `next_due()` is None until woken.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_desktop.py tests/test_outbox_sender.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assistantd/channels src/assistantd/outbox_sender.py tests/test_desktop.py tests/test_outbox_sender.py
git commit -m "feat: add desktop channel and retrying outbox sender"
```

---

### Task 8: JSON-RPC dispatcher and Unix-socket server

**Files:**
- Create: `src/assistantd/rpc.py`, `src/assistantd/channels/unix_server.py`, `tests/test_rpc.py`, `tests/test_unix_server.py`

**Interfaces:**
- Consumes: none beyond stdlib
- Produces:
  - `rpc` constants `JSONRPC_PARSE_ERROR=-32700`, `JSONRPC_INVALID_REQUEST=-32600`, `JSONRPC_METHOD_NOT_FOUND=-32601`, `JSONRPC_INVALID_PARAMS=-32602`, `JSONRPC_INTERNAL_ERROR=-32603`, `APP_ERR_NOT_FOUND=-32001`, `APP_ERR_INVALID_STATE=-32002`, `APP_ERR_CONFIG=-32003`
  - `rpc.RpcError(Exception)` with `code: int`, `message: str`, `data: Any | None = None`
  - `rpc.RpcDispatcher` with `register(method: str, handler: Callable[[dict], Any]) -> None`, `async dispatch(method: str, params: dict) -> Any`, `async handle_line(raw: bytes | str) -> bytes`
  - `channels.unix_server.UnixRpcServer(socket_path: Path, dispatcher: RpcDispatcher, *, max_line_bytes: int = 1_048_576)` with `async start()`, `async stop()`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_rpc.py
import json, pytest
from assistantd.rpc import RpcDispatcher, RpcError, JSONRPC_INVALID_REQUEST, JSONRPC_METHOD_NOT_FOUND, JSONRPC_INTERNAL_ERROR

async def test_dispatcher_roundtrip_and_errors():
    d = RpcDispatcher()
    async def add(p): return p["a"] + p["b"]
    d.register("add", add)
    ok = json.loads(await d.handle_line('{"jsonrpc":"2.0","id":1,"method":"add","params":{"a":1,"b":2}}'))
    assert ok == {"jsonrpc": "2.0", "id": 1, "result": 3}
    pe = json.loads(await d.handle_line("not json"))
    assert pe["error"]["code"] == -32700 and pe["id"] is None
    ir = json.loads(await d.handle_line('{"id":2,"method":"add"}'))
    assert ir["error"]["code"] == JSONRPC_INVALID_REQUEST
    nf = json.loads(await d.handle_line('{"jsonrpc":"2.0","id":3,"method":"nope","params":{}}'))
    assert nf["error"]["code"] == JSONRPC_METHOD_NOT_FOUND

async def test_rpc_error_and_internal_error_do_not_leak():
    d = RpcDispatcher()
    def bad(p): raise RuntimeError("secret detail")
    def known(p): raise RpcError(-32001, "not found")
    d.register("bad", bad); d.register("known", known)
    r = json.loads(await d.handle_line('{"jsonrpc":"2.0","id":1,"method":"bad","params":{}}'))
    assert r["error"] == {"code": JSONRPC_INTERNAL_ERROR, "message": "Internal error"}
    r2 = json.loads(await d.handle_line('{"jsonrpc":"2.0","id":2,"method":"known","params":{}}'))
    assert r2["error"] == {"code": -32001, "message": "not found"}
```

```python
# tests/test_unix_server.py
import asyncio, json, os, socket, stat
from assistantd.rpc import RpcDispatcher
from assistantd.channels.unix_server import UnixRpcServer

async def test_unix_server_serves_multiple_requests_and_permissions(tmp_path):
    d = RpcDispatcher(); d.register("ping", lambda p: {"pong": p.get("n", 0)})
    sock = tmp_path / "run/control.sock"
    srv = UnixRpcServer(sock, d); await srv.start()
    assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
    r, w = await asyncio.open_unix_connection(str(sock))
    w.write(b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"n":1}}\n')
    w.write(b'{"jsonrpc":"2.0","id":2,"method":"ping","params":{"n":2}}\n'); await w.drain()
    assert json.loads(await r.readline())["result"] == {"pong": 1}
    assert json.loads(await r.readline())["result"] == {"pong": 2}
    w.close(); await w.wait_closed()
    # oversized line closes only that connection; server still serves next client
    r2, w2 = await asyncio.open_unix_connection(str(sock))
    try:
        w2.write(b"x" * (2 * 1024 * 1024) + b"\n"); await w2.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    try:
        await r2.read()
    except (BrokenPipeError, ConnectionResetError):
        pass
    w2.close()
    r3, w3 = await asyncio.open_unix_connection(str(sock))
    w3.write(b'{"jsonrpc":"2.0","id":3,"method":"ping","params":{}}\n'); await w3.drain()
    assert json.loads(await r3.readline())["result"] == {"pong": 0}
    w3.close(); await w3.wait_closed(); await srv.stop()
    assert not sock.exists()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest tests/test_rpc.py tests/test_unix_server.py -v`
Expected: FAIL with missing modules.

- [ ] **Step 3: Implement**

- `RpcDispatcher.handle_line`: decode JSON (parse error → `-32700`, id null); request must be dict with `jsonrpc == "2.0"`, string `method`, dict `params` or absent, and `id` present (else `-32600`, preserve id if scalar present); unknown method → `-32601`; handler may be sync or async (use `inspect.isawaitable`); handler `RpcError` → error with code/message/data; pydantic `ValidationError` → `-32602` with concise message; any other exception → log traceback and return `-32603` with message exactly `"Internal error"`. Responses encoded UTF-8 JSON one line.
- `UnixRpcServer.start`: create parent dir with mode 0700; if socket path exists: unlink only if it is a socket (`stat.S_ISSOCK`), else raise `RuntimeError`; start `asyncio.start_unix_server` with `limit=max_line_bytes`; `os.chmod(socket_path, 0o600)`. For each client: verify peer UID via `writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))`, unpack `(pid, uid, gid)`; close without response if `uid != os.getuid()`. Read lines; ignore blank lines; on `ValueError`/`LimitOverrunError` from oversized line close that connection only; otherwise `resp = await dispatcher.handle_line(line)`; write `resp + b"\n"` and drain. `stop()` closes server, awaits `wait_closed()`, unlinks socket if present.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_rpc.py tests/test_unix_server.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assistantd/rpc.py src/assistantd/channels/unix_server.py tests/test_rpc.py tests/test_unix_server.py
git commit -m "feat: add JSON-RPC dispatcher and secured Unix socket server"
```

---

### Task 9: HTTP RPC server with token, CIDR allowlist, and rate limiting

**Files:**
- Create: `src/assistantd/channels/http_server.py`, `tests/test_http_server.py`

**Interfaces:**
- Consumes: `RpcDispatcher`, `AuditLogger`
- Produces:
  - `http_server.AuthRateLimiter(*, limit: int = 10, window_seconds: float = 60.0, monotonic: Callable[[], float] = time.monotonic)` with `is_limited(key: str) -> bool`, `record_failure(key: str) -> None`
  - `http_server.HttpRpcServer(*, host: str, port: int, dispatcher: RpcDispatcher, token: str, allowed_cidrs: Sequence[str], audit: AuditLogger | None = None, rate_limiter: AuthRateLimiter | None = None)` with `async start()`, `async stop()`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_http_server.py
import socket
from aiohttp import ClientSession
from assistantd.audit import AuditLogger
from assistantd.channels.http_server import AuthRateLimiter, HttpRpcServer
from assistantd.rpc import RpcDispatcher
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

async def test_http_auth_cidr_and_rate_limit(tmp_path):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    d = RpcDispatcher(); d.register("ping", lambda p: {"ok": True})
    token = "a" * 48; port = free_port()
    srv = HttpRpcServer(host="127.0.0.1", port=port, dispatcher=d, token=token,
                        allowed_cidrs=["127.0.0.1/32"], audit=AuditLogger(db))
    await srv.start()
    body = '{"jsonrpc":"2.0","id":1,"method":"ping","params":{}}'
    url = f"http://127.0.0.1:{port}/rpc"
    async with ClientSession() as s:
        async with s.post(url, data=body) as r: assert r.status == 401
        async with s.post(url, data=body, headers={"Authorization": "Bearer " + token}) as r:
            assert r.status == 200 and (await r.json())["result"] == {"ok": True}
        for _ in range(10):
            await s.post(url, data=body, headers={"Authorization": "Bearer wrong"})
        async with s.post(url, data=body, headers={"Authorization": "Bearer " + token}) as r:
            assert r.status == 429
    rows = db.conn.execute("SELECT action, detail, args_redacted_json FROM audit_log WHERE action='http.auth_failed'").fetchall()
    assert len(rows) >= 1 and all(token not in str(dict(r)) for r in rows)
    await srv.stop()

async def test_http_rejects_ip_outside_cidrs_and_oversized_body(tmp_path):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    d = RpcDispatcher(); port = free_port()
    srv = HttpRpcServer(host="127.0.0.1", port=port, dispatcher=d, token="b" * 48,
                        allowed_cidrs=["10.0.0.0/8"], audit=AuditLogger(db))
    await srv.start()
    async with ClientSession() as s:
        async with s.post(f"http://127.0.0.1:{port}/rpc", data="{}",
                          headers={"Authorization": "Bearer " + "b" * 48}) as r:
            assert r.status == 403
    await srv.stop()
    port2 = free_port()
    srv2 = HttpRpcServer(host="127.0.0.1", port=port2, dispatcher=d, token="b" * 48,
                         allowed_cidrs=["127.0.0.1/32"])
    await srv2.start()
    async with ClientSession() as s:
        async with s.post(f"http://127.0.0.1:{port2}/rpc", data=b"x" * (1_200_000),
                          headers={"Authorization": "Bearer " + "b" * 48}) as r:
            assert r.status == 413
    await srv2.stop()

def test_rate_limiter_window_resets():
    t = {"v": 0.0}
    rl = AuthRateLimiter(limit=2, window_seconds=60, monotonic=lambda: t["v"])
    rl.record_failure("ip"); rl.record_failure("ip")
    assert rl.is_limited("ip") is True
    t["v"] = 61.0
    assert rl.is_limited("ip") is False
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest tests/test_http_server.py -v`
Expected: FAIL with missing module.

- [ ] **Step 3: Implement**

- aiohttp app with `client_max_size=1_048_576`, route `POST /rpc` only (other routes/methods 404/405). On request: parse `request.remote` as IP; if not in any `ipaddress.ip_network(c, strict=False)` from `allowed_cidrs` → `web.json_response({"error": "forbidden"}, status=403)`; if `rate_limiter.is_limited(ip)` → status 429 with `Retry-After: 60`; check `Authorization` header equals `f"Bearer {token}"` via `hmac.compare_digest`; missing/wrong → `rate_limiter.record_failure(ip)`, `audit.write(actor="system", action="http.auth_failed", target=ip, result="denied", detail="invalid bearer token")` (never include token), log warning, return 401 with `WWW-Authenticate: Bearer`; success -> `data = await request.read()`, `resp = await dispatcher.handle_line(data)`, return `web.Response(body=resp, content_type="application/json", status=200)`.
- `AuthRateLimiter`: dict `key -> deque[float]` of failure timestamps; `is_limited` evicts timestamps older than `window_seconds` and returns `len >= limit`; `record_failure` appends current monotonic time.
- `start()` builds `web.AppRunner(app, access_log=None)`, `TCPSite(runner, host, port)`, stores runner; `stop()` `await runner.cleanup()`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_http_server.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assistantd/channels/http_server.py tests/test_http_server.py
git commit -m "feat: add authenticated HTTP JSON-RPC server with CIDR filter and rate limit"
```

---

### Task 10: Telegram command parser and handler

**Files:**
- Create: `src/assistantd/channels/telegram_commands.py`, `tests/test_telegram_commands.py`

**Interfaces:**
- Consumes: `Database`, `ReminderService`, `OutboxRepo`, `ProcessedRepo`, `AuditLogger`, `utc_now`, `parse_reminder_due`, `parse_duration`
- Produces:
  - `ParsedCommand` frozen dataclass: `kind: Literal["status","reminders","remind_in","remind_at","cancel","help","unknown"]`, `text: str = ""`, `duration: str | None = None`, `at: str | None = None`, `reminder_id: int | None = None`
  - `parse_command(text: str) -> ParsedCommand`
  - `TelegramCommandHandler(*, db, reminders, outbox, processed, allowed_user_ids: set[int], status_provider: Callable[[], str], audit: AuditLogger | None = None, now: Callable[[], datetime] = utc_now, on_change: Callable[[], None] = lambda: None, on_outbox: Callable[[], None] = lambda: None)` with public attribute `allowed_user_ids`; `async handle_update(*, update_id: int, user_id: int, chat_id: int, chat_type: str, text: str | None = None, callback_data: str | None = None) -> bool`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_telegram_commands.py
from datetime import datetime, timedelta, timezone
import pytest
from assistantd.channels.telegram_commands import TelegramCommandHandler, parse_command
from assistantd.reminders import ReminderService
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo
from assistantd.store.processed import ProcessedRepo
from assistantd.store.reminders import ReminderRepo

T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)

def test_parse_command_variants():
    assert parse_command("/status@bot").kind == "status"
    assert parse_command("/remind in 30m Позвонить маме") == parse_command("/REMIND in 30m Позвонить маме")
    c = parse_command("/remind in 30m Позвонить маме")
    assert (c.kind, c.duration, c.text) == ("remind_in", "30m", "Позвонить маме")
    c2 = parse_command("/remind at 2026-12-20T09:00:00+03:00 Созвон")
    assert (c2.kind, c2.at, c2.text) == ("remind_at", "2026-12-20T09:00:00+03:00", "Созвон")
    assert parse_command("/cancel 42").reminder_id == 42
    assert parse_command("hello").kind == "unknown"

def make(tmp_path, allowed={1}):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    repo, outbox = ReminderRepo(db), OutboxRepo(db)
    svc = ReminderService(db=db, repo=repo, outbox=outbox,
                          desktop_enabled=lambda: True, telegram_enabled=lambda: True,
                          now=lambda: T0)
    h = TelegramCommandHandler(db=db, reminders=svc, outbox=outbox, processed=ProcessedRepo(db),
                               allowed_user_ids=set(allowed), status_provider=lambda: "STATUS",
                               now=lambda: T0)
    return h, svc, repo, outbox, db

async def test_allowed_user_remind_and_duplicate_update(tmp_path):
    h, svc, repo, outbox, db = make(tmp_path)
    ok = await h.handle_update(update_id=10, user_id=1, chat_id=1, chat_type="private",
                               text="/remind in 30m tea")
    assert ok is True
    assert repo.list()[0].text == "tea" and repo.list()[0].created_by == "telegram"
    msgs = outbox.due(T0 + timedelta(seconds=1))
    assert len(msgs) == 1 and msgs[0].channel == "telegram" and msgs[0].payload["chat_id"] == 1
    assert await h.handle_update(update_id=10, user_id=1, chat_id=1, chat_type="private",
                                 text="/remind in 30m tea") is False
    assert len(repo.list()) == 1

async def test_foreign_user_and_group_ignored(tmp_path):
    h, svc, repo, outbox, db = make(tmp_path, allowed={1})
    assert await h.handle_update(update_id=1, user_id=2, chat_id=2, chat_type="private",
                                 text="/remind in 1m x") is False
    assert await h.handle_update(update_id=2, user_id=1, chat_id=-5, chat_type="group",
                                 text="/status") is False
    assert repo.list() == [] and outbox.count_pending() == 0

async def test_invalid_remind_replies_usage_and_creates_nothing(tmp_path):
    h, svc, repo, outbox, db = make(tmp_path)
    assert await h.handle_update(update_id=3, user_id=1, chat_id=1, chat_type="private",
                                 text="/remind in 30x bad") is True
    assert repo.list() == []
    msg = outbox.due(T0 + timedelta(seconds=1))[0]
    assert "Ошибка" in msg.payload["text"] and msg.payload["chat_id"] == 1

async def test_buttons_done_and_snooze(tmp_path):
    h, svc, repo, outbox, db = make(tmp_path)
    await h.handle_update(update_id=4, user_id=1, chat_id=1, chat_type="private", text="/remind in 1m x")
    rid = repo.list()[0].id
    await h.handle_update(update_id=5, user_id=1, chat_id=1, chat_type="private",
                          callback_data=f"reminder:snooze:{rid}:10")
    assert repo.get(rid).snooze_count == 1
    await h.handle_update(update_id=6, user_id=1, chat_id=1, chat_type="private",
                          callback_data=f"reminder:done:{rid}")
    assert repo.get(rid).status == "done"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest tests/test_telegram_commands.py -v`
Expected: FAIL with missing module.

- [ ] **Step 3: Implement**

- `parse_command`: strip text; must start with `/`; split command word from first whitespace; strip `@botname` suffix; lowercase command. Recognize `/status`, `/reminders`, `/help` only with no args; `/cancel <int>`; `/remind in <duration-token> <non-empty text>`; `/remind at <iso-token> <non-empty text>`; anything else `unknown`. Do not validate duration/ISO inside `parse_command` (handler does and replies error).
- `handle_update`: if `chat_type != "private"` or `user_id not in self.allowed_user_ids` return `False`. Inside `with db.transaction():`: `now = self._now()`; if not `processed.mark_once("telegram", str(update_id), now)` return `False`; determine reply; enqueue reply via `outbox.enqueue(channel="telegram", payload={"text": reply, "chat_id": chat_id}, now=now)` when reply non-empty; return `True` after commit. Handler calls `reminders.create/done/snooze/cancel` (nested savepoints okay), mapping `ReminderNotFoundError`, `InvalidReminderStateError`, `ValueError` to friendly Russian replies containing `"Ошибка"` and no traceback. `text` command dispatch: `status` → `status_provider()`; `reminders` → lines `#<id> <due_at ISO> <text>` for pending/notified or `"Активных напоминаний нет."`; `remind_in`/`remind_at` → `parse_reminder_due(at=..., in_=..., now=now)`, on success reply `"✅ Напоминание #<id> создано на <due_at ISO>"`; `cancel` → `reminders.cancel`; `unknown` → usage/help text. `callback_data`: `reminder:done:<id>` → `reminders.done(id, actor_id="telegram")`; `reminder:snooze:<id>:<minutes>` → `reminders.snooze(id, int(minutes), actor_id="telegram")`; malformed/unknown callbacks get error reply. `on_change()` is called after the transaction commits if a reminder was created/snoozed/cancelled; `on_outbox()` is called after commit whenever a reply was enqueued.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_telegram_commands.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assistantd/channels/telegram_commands.py tests/test_telegram_commands.py
git commit -m "feat: add Telegram command parser and transactional update handler"
```

---

### Task 11: Telegram channel (aiogram polling and sending)

**Files:**
- Create: `src/assistantd/channels/telegram.py`, `tests/test_telegram.py`

**Interfaces:**
- Consumes: `TelegramCommandHandler`, `MetaRepo`, `channels.base.{DeliveryError, PermanentDeliveryError}`
- Produces:
  - `TelegramChannel(*, token: str, allowed_user_ids: set[int], handler: TelegramCommandHandler, meta: MetaRepo, bot: Any | None = None, poll_timeout: int = 25, error_backoff: float = 5.0)` with `async start()`, `async stop()`, `async check() -> str`, `async send(payload: dict) -> None`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_telegram.py
import asyncio, json
from types import SimpleNamespace
from assistantd.channels.telegram import TelegramChannel
from assistantd.channels.base import DeliveryError, PermanentDeliveryError
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.meta import MetaRepo

class FakeSession:
    async def close(self): pass

class FakeBot:
    def __init__(self, updates=()): self.updates, self.sent, self.offset, self.session = list(updates), [], None, FakeSession()
    async def get_updates(self, offset=None, timeout=25):
        if not self.updates: await asyncio.sleep(0.01); return []
        batch, self.updates = self.updates, []; self.offset = offset; return batch
    async def send_message(self, **kw): self.sent.append(kw)
    async def answer_callback_query(self, cid): pass
    async def get_me(self): return SimpleNamespace(username="assistant_bot")

async def test_polling_processes_update_and_persists_offset(tmp_path):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    class H:
        def __init__(self): self.calls = []
        async def handle_update(self, **kw): self.calls.append(kw); return True
    bot = FakeBot([SimpleNamespace(update_id=77, message=SimpleNamespace(
        text="/status", chat=SimpleNamespace(id=5, type="private"),
        from_user=SimpleNamespace(id=1)), callback_query=None)])
    ch = TelegramChannel(token="t", allowed_user_ids={1}, handler=H(), meta=MetaRepo(db), bot=bot, poll_timeout=0)
    await ch.start()
    for _ in range(50):
        if MetaRepo(db).get("telegram_offset") == "78": break
        await asyncio.sleep(0.01)
    await ch.stop()
    assert MetaRepo(db).get("telegram_offset") == "78"
    assert ch.handler.calls[0]["update_id"] == 77 and ch.handler.calls[0]["text"] == "/status"

async def test_send_maps_keyboard_truncates_and_broadcasts(tmp_path):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    bot = FakeBot()
    ch = TelegramChannel(token="t", allowed_user_ids={1, 2}, handler=None, meta=MetaRepo(db), bot=bot)
    await ch.send({"text": "x" * 5000, "inline_keyboard": [[{"text": "OK", "callback_data": "c:1"}]]})
    assert len(bot.sent) == 2 and bot.sent[0]["chat_id"] in (1, 2)
    assert len(bot.sent[0]["text"]) <= 4096 and bot.sent[0]["reply_markup"] is not None
    await ch.send({"text": "only", "chat_id": 2})
    assert bot.sent[-1]["chat_id"] == 2
    async def fail(**kw): raise PermanentDeliveryError("forbidden")
    bot.send_message = fail
    try:
        await ch.send({"text": "z"})
        assert False
    except DeliveryError as e:
        assert e.retryable is False

async def test_check_returns_username(tmp_path):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    ch = TelegramChannel(token="t", allowed_user_ids={1}, handler=None, meta=MetaRepo(db), bot=FakeBot())
    assert await ch.check() == "assistant_bot"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest tests/test_telegram.py -v`
Expected: FAIL with missing module.

- [ ] **Step 3: Implement**

- If `bot is None`, create `aiogram.Bot(token=token)`. `start()` reads offset from `meta.get("telegram_offset")`, starts background `_poll_loop` task. Loop: `updates = await bot.get_updates(offset=offset or None, timeout=poll_timeout)`; for each update: extract message or callback query fields (`user_id`, `chat_id`, `chat_type`, `text`, `callback_data`); call `await handler.handle_update(update_id=update.update_id, user_id=..., chat_id=..., chat_type=..., text=..., callback_data=...)` (if handler None, skip); if callback query, best-effort `await bot.answer_callback_query(cb.id)`; then `offset = update.update_id + 1`; `meta.set("telegram_offset", str(offset))` after handler returns (handler transaction committed). On exception from `get_updates`, log warning and `await asyncio.sleep(error_backoff)`. `stop()` cancels task, awaits it suppressing `CancelledError`, closes `bot.session` if it has `close`. `check()`: `me = await bot.get_me(); return me.username`; map exceptions to `DeliveryError`.
- `send(payload)`: text `payload["text"]`, truncate to 4096 chars by `text[:4095] + "…"` if longer; build `InlineKeyboardMarkup` from `payload.get("inline_keyboard")` (list of rows of `{"text","callback_data"}`); targets = `[payload["chat_id"]]` if present else `sorted(self.allowed_user_ids)` (empty → raise `PermanentDeliveryError`); for each target call `await bot.send_message(chat_id=target, text=text, reply_markup=markup)`; catch `DeliveryError` re-raise; `aiogram.exceptions.TelegramRetryAfter` → `DeliveryError(str(e), retryable=True, retry_after=float(e.retry_after))`; `TelegramNetworkError` → retryable `DeliveryError`; `TelegramUnauthorizedError`/`TelegramForbiddenError`/`TelegramBadRequest` → `PermanentDeliveryError`; other exceptions → retryable `DeliveryError`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_telegram.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assistantd/channels/telegram.py tests/test_telegram.py
git commit -m "feat: add aiogram Telegram polling channel and outbound sender"
```

---

### Task 12: RPC API methods

**Files:**
- Create: `src/assistantd/api.py`, `tests/test_api.py`

**Interfaces:**
- Consumes: `ConfigLoader`, `ConfigSnapshot`, `ConfigError`, `Database`, `ReminderService`, `OutboxRepo`, `AuditLogger`, `RpcDispatcher`, `RpcError`, app error codes, `utc_now`, `format_utc`
- Produces:
  - `api.Api(*, version: str, started_at: datetime, loader: ConfigLoader, db: Database, reminders: ReminderService, outbox: OutboxRepo, audit: AuditLogger, status_extra: Callable[[], dict[str, Any]] = lambda: {}, reload_config: Callable[[], Awaitable[ConfigSnapshot]] | None = None, doctor_checks: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None, now: Callable[[], datetime] = utc_now)` with `register(dispatcher: RpcDispatcher) -> None`, `status() -> dict[str, Any]`, `status_summary() -> str`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_api.py
import json
from datetime import datetime, timedelta, timezone
import pytest
from assistantd.api import Api
from assistantd.audit import AuditLogger
from assistantd.config.loader import ConfigLoader, ConfigError
from assistantd.reminders import ReminderService
from assistantd.rpc import RpcDispatcher
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo
from assistantd.store.reminders import ReminderRepo

T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)

def make(tmp_path, reload_config=None, checks=None):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    loader = ConfigLoader(tmp_path); loader.load_initial()
    repo, outbox = ReminderRepo(db), OutboxRepo(db)
    svc = ReminderService(db=db, repo=repo, outbox=outbox, desktop_enabled=lambda: True,
                          telegram_enabled=lambda: True, now=lambda: T0)
    api = Api(version="0.1.0", started_at=T0, loader=loader, db=db, reminders=svc, outbox=outbox,
              audit=AuditLogger(db), status_extra=lambda: {"channels": {"desktop": True}},
              reload_config=reload_config, doctor_checks=checks, now=lambda: T0)
    d = RpcDispatcher(); api.register(d)
    return d, db, outbox, repo

async def call(d, method, params=None, id=1):
    raw = json.dumps({"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}})
    return json.loads(await d.handle_line(raw))

async def test_reminders_roundtrip_and_errors(tmp_path):
    d, db, outbox, repo = make(tmp_path)
    r = await call(d, "reminders.add", {"text": "tea", "in": "30m"})
    rid = r["result"]["id"]; assert r["result"]["text"] == "tea"
    assert (await call(d, "reminders.list"))["result"][0]["id"] == rid
    assert (await call(d, "reminders.snooze", {"id": rid, "minutes": 10}))["result"]["ok"] is True
    assert (await call(d, "reminders.done", {"id": rid}))["result"]["ok"] is True
    assert (await call(d, "reminders.done", {"id": rid}))["error"]["code"] == -32002
    assert (await call(d, "reminders.done", {"id": 999}))["error"]["code"] == -32001
    assert (await call(d, "reminders.add", {"text": " ", "in": "5m"}))["error"]["code"] == -32602
    assert (await call(d, "reminders.add", {"text": "x", "in": "5m", "at": "2026-12-19T10:00:00Z"}))["error"]["code"] == -32602

async def test_status_and_summary(tmp_path):
    d, db, outbox, repo = make(tmp_path)
    st = (await call(d, "system.status"))["result"]
    assert st["version"] == "0.1.0" and st["config_hash"] and st["counts"]["pending_reminders"] == 0
    assert st["channels"] == {"desktop": True}

async def test_config_reload_and_error_mapping(tmp_path):
    snap_box = {}
    async def ok_reload(): return ConfigLoader(tmp_path).load_initial()
    d, *_ = make(tmp_path, reload_config=ok_reload)
    assert (await call(d, "config.reload"))["result"]["reloaded"] is True
    async def bad_reload(): raise ConfigError(["desktop: bad"])
    d2, *_ = make(tmp_path / "b", reload_config=bad_reload)
    err = (await call(d2, "config.reload"))["error"]
    assert err["code"] == -32003 and "desktop: bad" in err["message"]
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest tests/test_api.py -v`
Expected: FAIL with missing module.

- [ ] **Step 3: Implement**

- Parameter models in `api.py` with pydantic `extra="forbid"`: `RemindersAddParams(text: str, at: str | None = None, in_: str | None = Field(default=None, alias="in"))` with `populate_by_name=True`; list params `status: str | None` (allowed `pending/notified/done/cancelled` else `RpcError(-32602...)`); id params `id: int`; snooze adds `minutes: int`.
- `system.status` returns `{"version", "uptime_seconds": int((now()-started_at).total_seconds()), "config_hash": loader.snapshot.config_hash, "counts": {...}, "channels": ...}` merged with `status_extra()`; counts: `pending_reminders` and `notified_reminders` from `reminders.count_by_status()`, `outbox_pending` from `outbox.count_pending()`, `queued_runs` from `SELECT COUNT(*) FROM runs WHERE status='queued'`, `active_alerts` from `SELECT COUNT(*) FROM monitor_state WHERE status IN ('warn','crit','unknown')`.
- `reminders.add`: validate params; `parse_reminder_due(at=p.at, in_=p.in_, now=now())` catching `ValueError`; call `reminders.create(text=p.text, due_at=due, created_by="user")`; catch `ValueError` → `RpcError(-32602, str(e))`; return serialized reminder dict (`id, text, due_at format_utc, status, created_by, misfire, snooze_count`).
- `reminders.list`: serialize list. `done`/`cancel`/`snooze`: map `ReminderNotFoundError → RpcError(APP_ERR_NOT_FOUND, ...)`, `InvalidReminderStateError → RpcError(APP_ERR_INVALID_STATE, ...)`, `ValueError → RpcError(-32602, ...)`; return `{"ok": True}`.
- `config.reload`: if `reload_config is None` call `loader.reload()`, else await `reload_config()`; catch `ConfigError` → `RpcError(APP_ERR_CONFIG, "; ".join(e.errors))`; return `{"reloaded": True, "config_hash": snap.config_hash}`.
- `doctor`: `checks = await doctor_checks()` if provided else `[]`; return `{"checks": checks}`.
- `status_summary()`: multi-line human-readable text with version, reminder counts, outbox pending, channel booleans from `status()["channels"]`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_api.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assistantd/api.py tests/test_api.py
git commit -m "feat: add RPC API methods for reminders, status, config reload and doctor"
```

---

### Task 13: Structured logging and housekeeping

**Files:**
- Create: `src/assistantd/logging_setup.py`, `src/assistantd/housekeeping.py`, `tests/test_logging_setup.py`, `tests/test_housekeeping.py`

**Interfaces:**
- Consumes: `Database`, `OutboxRepo`, `ProcessedRepo`, `RetentionConfig`, `utc_now`, `format_utc`
- Produces:
  - `logging_setup.JsonFormatter(logging.Formatter)` and `configure_logging(level: str = "INFO") -> None`
  - `housekeeping.Housekeeping(*, db: Database, outbox: OutboxRepo, processed: ProcessedRepo, retention: RetentionConfig, now: Callable[[], datetime] = utc_now)` with `run_once(now: datetime | None = None) -> dict[str, int]`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_logging_setup.py
import json, logging
from assistantd.logging_setup import JsonFormatter

def test_json_formatter_fields():
    fmt = JsonFormatter()
    rec = logging.LogRecord("assistantd.scheduler", logging.INFO, __file__, 1, "tick", (), None)
    rec.event = "scheduler.tick"; rec.run_id = "r1"
    out = json.loads(fmt.format(rec))
    assert out["level"] == "INFO" and out["component"] == "scheduler"
    assert out["event"] == "scheduler.tick" and out["msg"] == "tick" and out["run_id"] == "r1"
    assert out["ts"].endswith("Z")
```

```python
# tests/test_housekeeping.py
from datetime import datetime, timedelta, timezone
from assistantd.config.models import RetentionConfig
from assistantd.housekeeping import Housekeeping
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo
from assistantd.store.processed import ProcessedRepo

T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)

def test_housekeeping_prunes_only_expired_and_keeps_dead(tmp_path):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    outbox, processed = OutboxRepo(db), ProcessedRepo(db)
    old = T0 - timedelta(days=200)
    sent = outbox.enqueue(channel="desktop", payload={"text": "a"}, now=old)
    outbox.mark_sent(sent, now=old)
    dead = outbox.enqueue(channel="telegram", payload={"text": "b"}, now=old)
    outbox.mark_dead(dead, attempts=10, error="x")
    fresh = outbox.enqueue(channel="desktop", payload={"text": "c"}, now=T0)
    processed.mark_once("telegram", "1", old)
    hk = Housekeeping(db=db, outbox=outbox, processed=processed, retention=RetentionConfig())
    res = hk.run_once(T0)
    assert outbox.get(sent) is None and outbox.get(fresh) is not None and outbox.get(dead) is not None
    assert res["outbox_sent"] == 1 and res["processed_messages"] == 1
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest tests/test_logging_setup.py tests/test_housekeeping.py -v`
Expected: FAIL with missing modules.

- [ ] **Step 3: Implement**

- `JsonFormatter.format`: output JSON object with `ts=format_utc(datetime.now(timezone.utc))`, `level=record.levelname`, `component=record.name.removeprefix("assistantd.")`, `event=getattr(record, "event", "")`, `msg=record.getMessage()`, optional `run_id`, `def_id`, `monitor_id` when present as attributes, `error=formatException(record.exc_info)` when `record.exc_info`. `configure_logging`: `logging.basicConfig(level=level, stream=sys.stdout, force=True)` with formatter on root handler, and set `aiogram`/`aiohttp` loggers to WARNING.
- `Housekeeping.run_once(now=None)`: cutoff per retention: prune `events` where `ts < now-events_days`, `run_steps` belonging to finished runs older than `runs_days`, then those `runs` (finished_at not null and < cutoff), `audit_log` where `ts < now-audit_days`, `outbox.prune_sent(before=now-outbox_sent_days)`, `processed.prune(before=now-processed_messages_days)`; return dict with counts `events, runs, run_steps, audit, outbox_sent, processed_messages`. Never delete `dead` outbox rows.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_logging_setup.py tests/test_housekeeping.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assistantd/logging_setup.py src/assistantd/housekeeping.py tests/test_logging_setup.py tests/test_housekeeping.py
git commit -m "feat: add JSON logging and retention housekeeping"
```

---

### Task 14: Daemon lifecycle, startup reconciliation, doctor, systemd unit

**Files:**
- Create: `src/assistantd/systemd_notify.py`, `src/assistantd/daemon.py`, `src/assistantd/__main__.py`, `systemd/assistantd.service`, `tests/test_systemd_notify.py`, `tests/test_daemon.py`

**Interfaces:**
- Consumes: all previous modules: `default_paths`, `DataPaths`, `ConfigLoader`, `ConfigSnapshot`, `ConfigError`, `Database`, `apply_migrations`, `MetaRepo`, `AuditLogger`, `ReminderRepo`, `OutboxRepo`, `ProcessedRepo`, `Scheduler`, `ReminderService`, `OutboxSender`, `OutboxTransport`, `DesktopChannel`, `TelegramCommandHandler`, `TelegramChannel`, `RpcDispatcher`, `UnixRpcServer`, `HttpRpcServer`, `Api`, `Housekeeping`, `JsonFormatter`, `sd_notify`, `utc_now`, `format_utc`
- Produces:
  - `systemd_notify.sd_notify(state: str, *, notify_socket: str | None = None) -> None`
  - `daemon.Daemon(paths: DataPaths, *, outbox_transports: Mapping[str, OutboxTransport] | None = None, notify: Callable[[str], None] | None = None)` with `async start()`, `async run()`, `async stop()`, `async reload_config() -> ConfigSnapshot`, `async run_doctor() -> list[dict[str, Any]]`, property `snapshot -> ConfigSnapshot`
  - `daemon.run_daemon(paths: DataPaths) -> int` (async)
  - `__main__.main(argv: list[str] | None = None) -> int` supporting `run` (calls `asyncio.run(run_daemon(default_paths()))`) and `version`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_systemd_notify.py
import socket
from assistantd.systemd_notify import sd_notify

def test_sd_notify_sends_datagram(tmp_path):
    path = tmp_path / "notify.sock"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM); s.bind(str(path)); s.settimeout(1)
    sd_notify("READY=1", notify_socket=str(path))
    assert s.recv(1024) == b"READY=1"
    s.close()
    sd_notify("WATCHDOG=1", notify_socket=str(tmp_path / "missing.sock"))  # no exception
```

```python
# tests/test_daemon.py
import asyncio, json, os
from pathlib import Path
from assistantd.daemon import Daemon
from assistantd.paths import default_paths

class FakeTransport:
    def __init__(self): self.sent = []
    async def send(self, payload): self.sent.append(payload)

def paths(tmp_path):
    p = default_paths(env={"XDG_CONFIG_HOME": str(tmp_path / "c"),
                           "XDG_DATA_HOME": str(tmp_path / "d"),
                           "XDG_RUNTIME_DIR": str(tmp_path / "r")}, home=tmp_path, uid=os.getuid())
    return p

async def rpc(sock, method, params=None, id=1):
    r, w = await asyncio.open_unix_connection(str(sock))
    w.write((json.dumps({"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}) + "\n").encode())
    await w.drain(); resp = json.loads(await r.readline()); w.close(); await w.wait_closed(); return resp

async def test_daemon_reminder_roundtrip_and_clean_shutdown(tmp_path):
    p = paths(tmp_path); tr = FakeTransport(); notes = []
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=notes.append)
    await d.start()
    r = await rpc(p.socket_path, "reminders.add", {"text": "tea", "in": "0s"})
    rid = r["result"]["id"]
    for _ in range(100):
        if tr.sent: break
        await asyncio.sleep(0.01)
    assert tr.sent and tr.sent[0]["text"] == "tea" and "READY=1" in notes
    assert (await rpc(p.socket_path, "reminders.list"))["result"][0]["status"] == "notified"
    await d.stop()
    assert "STOPPING=1" in notes

async def test_startup_reconciliation_misfire_and_unclean_restart(tmp_path):
    p = paths(tmp_path); tr = FakeTransport()
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d.start(); await d.stop()
    # insert overdue pending reminder and interrupted run, then simulate unclean shutdown
    import sqlite3
    from assistantd.timeutil import format_utc
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    con = sqlite3.connect(p.db_path)
    con.execute("INSERT INTO reminders(text,due_at,created_at,created_by,status,misfire,snooze_count) VALUES (?,?,?,?,?,?,?)",
                ("old", format_utc(now - timedelta(minutes=5)), format_utc(now), "user", "pending", 0, 0))
    con.execute("INSERT INTO runs(id,def_type,def_id,trigger_type,status,created_at) VALUES ('r1','job','j','manual','running',?)", (format_utc(now),))
    con.execute("UPDATE meta SET value='0' WHERE key='last_shutdown_clean'"); con.commit(); con.close()
    tr2 = FakeTransport()
    d2 = Daemon(p, outbox_transports={"desktop": tr2}, notify=lambda s: None)
    await d2.start()
    for _ in range(100):
        if len(tr2.sent) >= 2: break
        await asyncio.sleep(0.01)
    assert any(m["text"].startswith("⏰ Пропущено") for m in tr2.sent)
    assert any("перезапуск после сбоя" in m["text"] for m in tr2.sent)
    con = sqlite3.connect(p.db_path)
    assert con.execute("SELECT status FROM runs WHERE id='r1'").fetchone()[0] == "interrupted"
    con.close(); await d2.stop()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest tests/test_systemd_notify.py tests/test_daemon.py -v`
Expected: FAIL with missing modules.

- [ ] **Step 3: Implement**

`sd_notify`: send over `AF_UNIX SOCK_DGRAM` to `notify_socket or os.environ.get("NOTIFY_SOCKET")`; if absent return; abstract sockets starting with `@` map to `"\0" + rest`; swallow `OSError` (log debug).

`Daemon`:
- `start()`:
  1. Ensure config/data/runtime dirs exist with modes 0700 where applicable (`config_dir.mkdir(parents=True, exist_ok=True)`, `data_dir`/`runtime_dir` chmod 0700); create `ConfigLoader(paths.config_dir).load_initial()` (errors propagate out of `start`).
  2. `Database(paths.db_path).open()`; `apply_migrations(db.conn)`; `now = utc_now()`; `meta = MetaRepo(db)`.
  3. Track first start: `first_started_at = meta.get("first_started_at")`; `was_unclean = meta.get("last_shutdown_clean") == "0"` and `first_started_at is not None`; if `first_started_at is None`: `meta.set("first_started_at", format_utc(now))`; `meta.set("last_shutdown_clean", "0")`.
  4. Determine active flags: `desktop_enabled = snapshot.policy.desktop.enabled`; `telegram_token = snapshot.telegram_token` and `telegram_enabled = snapshot.policy.telegram is not None and telegram_token is not None`.
  5. Create repos `reminder_repo`, `outbox_repo`, `processed_repo` and `AuditLogger(db)`, then `ReminderService(db=db, repo=reminder_repo, outbox=outbox_repo, desktop_enabled=lambda: self._desktop_enabled, telegram_enabled=lambda: self._telegram_enabled, on_change=self._wake_scheduler, on_outbox=self._wake_outbox, audit=audit)`; both wake helpers no-op while the corresponding worker attribute is `None`.
  6. Startup reconciliation:
     - UPDATE `runs` SET `status='interrupted'`, `finished_at=now`, `error='interrupted'` WHERE `status IN ('queued','running')`, and mark their unfinished run_steps (`finished_at IS NULL`) `status='failed'`, `error='interrupted'`; if affected > 0 enqueue warning notification to enabled channels (helper below).
     - `await reminders.fire_due(now)` (delivers overdue pending with misfire rule).
     - If `was_unclean`: enqueue warning `"assistantd: перезапуск после сбоя"` to enabled channels.
  7. Build channels: `DesktopChannel(enabled=desktop_enabled)`; if telegram enabled create `TelegramCommandHandler` (with `status_provider=lambda: self._api.status_summary()` (evaluated on request after `_api` exists), allowed ids `set(snapshot.policy.telegram.allowed_user_ids)`, `on_change=self._wake_scheduler`, `on_outbox=self._wake_outbox`) and `TelegramChannel`; transports dict `{"desktop": desktop, optional "telegram": telegram}` updated with injected `outbox_transports` keys (injection replaces transport for that channel); `OutboxSender(db=db, repo=outbox_repo, transports=transports, audit=audit)`.
  8. `RpcDispatcher`; `Api(version=__version__, started_at=started_at, loader=self._loader, db=db, reminders=reminders, outbox=outbox_repo, audit=audit, status_extra=self._channels_status, reload_config=self.reload_config, doctor_checks=self.run_doctor)`; register; `UnixRpcServer(paths.socket_path, dispatcher)`; if `policy.network.http.enabled` create `HttpRpcServer(host=bind, port=port, dispatcher=dispatcher, token=snapshot.api_token, allowed_cidrs=..., audit=audit)`.
  9. `Scheduler([reminders], now=utc_now)` plus `Housekeeping` periodic task: build `Housekeeping(db=db, outbox=outbox, processed=processed, retention=self._snapshot.policy.retention)` fresh from the current snapshot, run `run_once(utc_now())` once at startup (after reconciliation), then loop `await asyncio.sleep(86400)` and run again with the then-current snapshot; create task.
  10. Start servers (Unix, HTTP if enabled), scheduler task, outbox sender task, Telegram `await channel.start()`; start watchdog task (`while True: await asyncio.sleep(20); self._notify("WATCHDOG=1")`); then `self._notify("READY=1")`. Any code path that enqueues outbox rows outside `ReminderService`/Telegram handler (startup reconciliation crash/interrupted alerts, config error alerts) must call `self._wake_outbox()` after commit. Cleanup partial resources on exception during start (close db/servers) and re-raise.
- Notification helper: enqueue to `desktop` if `desktop_enabled` and to `telegram` if `telegram_enabled`, payloads with `severity="warning"` (desktop), `dedup_key=None` unless given.
- `run()`: `await self.start()`, wait on internal stop event, then `await self.stop()`. `stop()` idempotent: set stop event; `self._notify("STOPPING=1")`; cancel/stop scheduler, outbox sender, housekeeping task, watchdog task, HTTP server, Unix server, Telegram channel; set `meta.set("last_shutdown_clean", "1")`; close DB; shield cleanup so DB close happens.
- `reload_config()`: call `ConfigLoader.reload()`; on `ConfigError` log error, enqueue critical alert with `dedup_key=f"config-error:{sha256(str(e))[:16]}:{current_utc_hour}"`, re-raise; on success update snapshot/flags; update TelegramCommandHandler and TelegramChannel `allowed_user_ids` if they exist; if HTTP settings or `api_token` changed: stop old HTTP server and start a new one if enabled (start failure logs, enqueues critical alert, leaves server None); if Telegram token/enabled/disabled changed: stop old channel, create and start new if enabled; return snapshot. If called before start, raise `RuntimeError`.
- `run_doctor()` returns checks:
  - `config` ok true detail hash;
  - `database` (`SELECT 1`);
  - `scripts` all configured scripts exist+executable;
  - `api_token` ok true if HTTP disabled, else file permissions/size already valid;
  - `http_server` disabled → ok true detail `"disabled"`; enabled → ok `self._http_server is not None`, detail `bind:port`;
  - `telegram` disabled → ok true detail `"disabled"`; enabled → `await channel.check()`, ok true detail username, on error ok false detail str(exc) (never token);
  - `desktop` disabled → ok true detail `"disabled"`; enabled → `shutil.which("notify-send") is not None`;
  - `outbox` ok `count_dead()==0`, detail `"pending=N dead=M"`.
- `run_daemon(paths)`: `configure_logging()`; create `Daemon`; register signal handlers on running loop: `SIGTERM`/`SIGINT` → `asyncio.create_task(daemon.stop())`; `SIGHUP` → `asyncio.create_task(_reload())` where `_reload` catches `ConfigError` and logs; `await daemon.run()`; return 0. Config error during `start` logged concise, return 1. `__main__.main`: argparse subcommands `run`, `version`; `version` prints `assistantd.__version__`; no args prints help and returns 2.
- `systemd/assistantd.service`:
```ini
[Unit]
Description=assistantd local assistant
Wants=network-online.target
After=network-online.target

[Service]
Type=notify
ExecStart=%h/.local/bin/assistantd run
Restart=always
RestartSec=5
WatchdogSec=60

[Install]
WantedBy=default.target
```
- `__main__` console entry calls `sys.exit(main())`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_systemd_notify.py tests/test_daemon.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assistantd/systemd_notify.py src/assistantd/daemon.py src/assistantd/__main__.py systemd/assistantd.service tests/test_systemd_notify.py tests/test_daemon.py
git commit -m "feat: add daemon lifecycle, reconciliation, doctor and systemd integration"
```

---

### Task 15: Thin CLI and end-to-end flow

**Files:**
- Create: `src/assistantd/cli.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: `default_paths`, `DataPaths`, `rpc` (via socket JSON-RPC), `daemon.Daemon`, `paths`
- Produces:
  - `cli.ControlClient(socket_path: Path)` with `call(method: str, params: dict | None = None, *, timeout: float = 10.0) -> Any` (sync socket; raises `RpcCallError(code, message)` for JSON-RPC errors and `ConnectionError`/`OSError` for transport errors)
  - `cli.main(argv: list[str] | None = None) -> int`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_cli.py
import asyncio, json, os, socket, threading
import pytest
from assistantd.cli import ControlClient, main
from assistantd.daemon import Daemon
from assistantd.paths import default_paths

class FakeClient:
    def __init__(self): self.calls = []
    def call(self, method, params=None, **kw):
        self.calls.append((method, params))
        if method == "reminders.add": return {"id": 1, "text": params["text"], "due_at": "2026-12-19T09:30:00.000Z", "status": "pending"}
        if method == "doctor": return {"checks": [{"name": "db", "ok": True, "detail": "ok"}]}
        return {}

def test_cli_remind_and_methods(capsys):
    c = FakeClient()
    assert main(["remind", "tea", "--in", "30m"], client_factory=lambda: c) == 0
    assert c.calls[0][0] == "reminders.add" and c.calls[0][1] == {"text": "tea", "in": "30m"}
    assert main(["reminders", "snooze", "5", "10"], client_factory=lambda: c) == 0
    assert c.calls[-1] == ("reminders.snooze", {"id": 5, "minutes": 10})
    assert main(["doctor"], client_factory=lambda: c) == 0
    assert "db" in capsys.readouterr().out
    assert main(["remind", "tea"], client_factory=lambda: c) == 2  # missing --in/--at

async def test_cli_end_to_end_against_daemon(tmp_path, capsys):
    p = default_paths(env={"XDG_CONFIG_HOME": str(tmp_path / "c"), "XDG_DATA_HOME": str(tmp_path / "d"),
                           "XDG_RUNTIME_DIR": str(tmp_path / "r")}, home=tmp_path, uid=os.getuid())
    class T:
        async def send(self, payload): pass
    d = Daemon(p, outbox_transports={"desktop": T()}, notify=lambda s: None)
    await d.start()
    try:
        res = await asyncio.to_thread(main, ["status"], client_factory=lambda: ControlClient(p.socket_path))
        assert res == 0 and "0.1.0" in capsys.readouterr().out
    finally:
        await d.stop()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest tests/test_cli.py -v`
Expected: FAIL with missing module `assistantd.cli`.

- [ ] **Step 3: Implement**

- `ControlClient.call`: connect `socket.AF_UNIX` to `socket_path` with timeout; send JSON-RPC `{"jsonrpc":"2.0","id":1,"method":...,"params":...}` + `\n`; read line; parse; if `error` present raise `RpcCallError(code, message)`; return `result`. `main(argv=None, *, client_factory=None) -> int`: argparse subcommands (wrap `parse_args` so `SystemExit` from argparse is converted into its exit code, making `main` always return an int):
  - `status` → `system.status`; print version, counts, channels.
  - `remind TEXT (--in DUR | --at TS)` → exactly one required (argparse `add_mutually_exclusive_group(required=True)`); call `reminders.add` with `text` and `in`/`at`; print `#id <due_at>`; invalid args exit code 2 (argparse default).
  - `reminders list [--status S]`, `reminders done ID`, `reminders snooze ID MINUTES`, `reminders cancel ID`; print human-readable result.
  - `reload` → `config.reload`; print hash.
  - `doctor` → `doctor`; print each check as `OK/FAIL name: detail`; return 0 only if all ok else 1.
  - On `RpcCallError`/connection errors print message to stderr and return 1. `client_factory` defaults to `lambda: ControlClient(default_paths().socket_path)`. `main` returns int, and the console script wrapper does `sys.exit(main())`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_cli.py -v`
Expected: PASS.

- [ ] **Step 5: Run full test suite**

Run: `.venv/bin/pytest -v`
Expected: all tests PASS.

- [ ] **Step 6: Commit**

```bash
git add src/assistantd/cli.py tests/test_cli.py
git commit -m "feat: add CLI client for status, reminders, reload and doctor"
```

---

## Stage 1 Definition of Done

- `.venv/bin/pytest` passes all tests.
- `python -m assistantd version` prints `0.1.0`.
- With a temporary XDG dir, `Daemon.start()` creates the socket and SQLite schema, accepts `reminders.add`, delivers via enabled channels, and survives stop/start; overdue reminders arrive prefixed `⏰ Пропущено`, and an unclean shutdown produces the restart notification.
- Enabling `network.http` without a valid 0600 token or with an empty CIDR list fails config validation; HTTP requests require the bearer token and an allowed source CIDR; repeated bad tokens return 429 and are audited without the token.
- `systemd/assistantd.service` matches spec §4.2 (`Type=notify`, `Restart=always`, `RestartSec=5`, `WatchdogSec=60`).
- All Review Focus tests exist and pass: clock-jump wake (Task 5), malformed/oversized RPC and HTTP input (Tasks 8, 9), duplicate Telegram updates (Task 10), reminder input validation (Tasks 6, 10, 12), secret non-leakage (Tasks 2, 3, 9).
