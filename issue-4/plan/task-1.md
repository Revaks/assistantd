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
