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
