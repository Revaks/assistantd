"""Hardening regressions: load, network failure, recovery, diagnostics."""
import asyncio
import signal
import subprocess
import sys
from datetime import datetime, timedelta, timezone

from assistantd.channels.base import DeliveryError
from assistantd.config.loader import ConfigLoader
from assistantd.diagnostics import check_config, private_path_problem, recent_errors
from assistantd.outbox_sender import OutboxSender
from assistantd.reminders import ReminderService
from assistantd.scheduler import Scheduler
from assistantd.store.db import Database
from assistantd.store.outbox import OutboxRepo
from assistantd.store.reminders import ReminderRepo
from assistantd.store.runs import RunRepo

T0 = datetime(2026, 12, 19, 9, tzinfo=timezone.utc)


class Receiver:
    def __init__(self):
        self.sent = []

    async def send(self, payload):
        self.sent.append(payload["text"])


async def test_hundred_reminders_during_telegram_outage_and_restart(tmp_path):
    db = Database(tmp_path / "state.db")
    db.open()
    outbox = OutboxRepo(db)
    reminders = ReminderService(
        db=db, repo=ReminderRepo(db), outbox=outbox, now=lambda: T0,
        desktop_enabled=lambda: True, telegram_enabled=lambda: True)
    for i in range(100):
        reminders.create(text=f"reminder-{i}", due_at=T0, created_by="test")

    entered, release = asyncio.Event(), asyncio.Event()

    class Offline:
        async def send(self, payload):
            entered.set()
            await release.wait()
            raise DeliveryError("network offline")

    desktop, telegram = Receiver(), Receiver()
    sender = OutboxSender(
        db=db, repo=outbox, now_fn=lambda: T0,
        transports={"desktop": desktop, "telegram": Offline()})
    scheduler = Scheduler([reminders], now=lambda: T0)
    await scheduler.tick()
    assert len(reminders.list("notified")) == 100
    task = asyncio.create_task(sender.run())
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            # Telegram is still stuck on its first message; desktop must drain all 100.
            while len(desktop.sent) != 100:
                await asyncio.sleep(.01)
            assert outbox.count_pending() == 100
            assert len(set(desktop.sent)) == 100
            # The normal scheduler continues to run while the delivery is blocked.
            reminders.create(text="one more", due_at=T0, created_by="test")
            await scheduler.tick()
            sender.wake()
            while len(desktop.sent) != 101:
                await asyncio.sleep(.01)
            assert len(reminders.list("notified")) == 101
            release.set()
            while db.conn.execute(
                "SELECT COUNT(*) FROM outbox WHERE channel='telegram' AND attempts=1"
            ).fetchone()[0] != 101:
                await asyncio.sleep(.01)
    finally:
        sender.stop()
        await asyncio.wait_for(task, 5)
    assert outbox.count_pending() == 101
    assert outbox.count_dead() == 0
    db.close()

    # Retry all persisted Telegram messages after reopening SQLite.
    db.open()
    later = T0 + timedelta(seconds=5)
    sender = OutboxSender(db=db, repo=OutboxRepo(db), now_fn=lambda: later,
                          transports={"desktop": desktop, "telegram": telegram})
    await reminders.fire_due(later, at_start=True)
    for _ in range(4):
        await sender.process_due(later)
    assert len(telegram.sent) == len(set(telegram.sent)) == 101
    assert len(desktop.sent) == 101
    assert sender.next_due() is None
    assert db.conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT dedup_key) FROM outbox WHERE status='sent'"
    ).fetchone()[:] == (202, 202)
    db.close()


async def test_discarded_row_in_due_batch_is_never_delivered(tmp_path):
    db = Database(tmp_path / "state.db")
    db.open()
    outbox = OutboxRepo(db)
    sent = []

    class CancelLater:
        async def send(self, payload):
            sent.append(payload["text"])
            outbox.discard_pending("reminder:2")

    for i in (1, 2):
        outbox.enqueue(channel="telegram", payload={"text": str(i)}, now=T0,
                       dedup_key=f"reminder:{i}:0:telegram")
    sender = OutboxSender(db=db, repo=outbox, transports={"telegram": CancelLater()},
                          now_fn=lambda: T0)
    assert await sender.process_due(T0) == 1
    assert sent == ["1"]
    db.close()


async def test_retry_deadline_measured_after_slow_failure(tmp_path):
    db = Database(tmp_path / "state.db")
    db.open()
    repo = OutboxRepo(db)
    now = T0

    class SlowFailure:
        async def send(self, payload):
            nonlocal now
            now += timedelta(seconds=30)
            raise DeliveryError("offline")

    mid = repo.enqueue(channel="telegram", payload={"text": "x"}, now=now)
    sender = OutboxSender(db=db, repo=repo, transports={"telegram": SlowFailure()},
                          now_fn=lambda: now)
    await sender.process_due(T0)
    assert repo.get(mid).next_attempt_at == T0 + timedelta(seconds=35)
    db.close()


def test_committed_work_survives_sigkill_without_replaying_run(tmp_path):
    path = tmp_path / "state.db"
    child = r"""
import os, signal, sys
from datetime import datetime, timezone
from pathlib import Path
from assistantd.store.db import Database
from assistantd.store.runs import RunRepo
from assistantd.store.outbox import OutboxRepo
from assistantd.store.reminders import ReminderRepo
db = Database(Path(sys.argv[1])); db.open()
now = datetime(2026, 12, 19, 9, tzinfo=timezone.utc)
runs = RunRepo(db)
with db.transaction():
    rid = runs.create(def_type="rule", def_id="test", trigger_type="event",
                      dedup_key="test:1", created_at=now)
    runs.claim_next(now)
    runs.start_step(run_id=rid, step_index=0, name="action", tool="notify", args={}, now=now)
    OutboxRepo(db).enqueue(channel="telegram", payload={"text": "queued"}, now=now, dedup_key="notice:1")
    ReminderRepo(db).add(text="pending", due_at=now, created_by="test", now=now)
os.kill(os.getpid(), signal.SIGKILL)
"""
    result = subprocess.run([sys.executable, "-c", child, str(path)], timeout=15)
    assert result.returncode == -signal.SIGKILL
    db = Database(path)
    db.open()
    runs = RunRepo(db)
    assert runs.interrupt_unfinished(T0) == 1
    assert runs.interrupt_unfinished(T0) == 0
    run = runs.find_by_dedup_key("test:1")
    assert run.status == "interrupted" and runs.steps(run.id)[0].error == "interrupted"
    assert runs.claim_next(T0) is None
    assert runs.create(def_type="rule", def_id="test", trigger_type="event",
                       dedup_key="test:1", created_at=T0) is None
    assert OutboxRepo(db).count_pending() == 1
    assert len(ReminderRepo(db).due_pending(T0)) == 1
    assert db.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    db.close()


def test_doctor_disk_validation_is_read_only_and_history_is_redacted(tmp_path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    loader = ConfigLoader(cfg)
    active = loader.load_initial()
    assert check_config(loader, active)["ok"]
    (cfg / "policy.yaml").write_text("desktop: {enabled: false}\n")
    assert "reload required" in check_config(loader, active)["detail"]
    assert loader.snapshot is active
    (cfg / "policy.yaml").write_text("desktop: [")
    assert "invalid on disk" in check_config(loader, active)["detail"]
    assert loader.snapshot is active

    db = Database(tmp_path / "state.db")
    db.open()
    path = tmp_path / "state.db"
    assert private_path_problem(path, mode=0o600, kind="file") is None
    path.chmod(0o644)
    assert "0644" in private_path_problem(path, mode=0o600, kind="file")
    assert path.stat().st_mode & 0o777 == 0o644
    secret = "123456789:abcdefghijklmnopqrstuvwxyz_ABCD"
    outbox = OutboxRepo(db)
    mid = outbox.enqueue(channel="telegram", payload={"text": "hidden payload"}, now=T0)
    outbox.mark_dead(mid, attempts=1, error="token=" + secret)
    history = recent_errors(db, active)
    assert "outbox" in history["detail"]
    assert secret not in history["detail"] and "hidden payload" not in history["detail"]
    db.close()
