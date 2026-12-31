import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from assistantd.audit import AuditLogger
from assistantd.channels.base import DeliveryError, PermanentDeliveryError
from assistantd.outbox_sender import OutboxSender
from assistantd.scheduler import DueHandler
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo

T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
T0_TEXT = "2026-12-19T09:00:00.000Z"
SECOND = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)


# --- tests from the plan ---------------------------------------------------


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


# --- helpers ---------------------------------------------------------------


def built(path, transports, max_attempts=10, audit=AuditLogger, **sender_options):
    """The plan's make(), plus the database and an audit logger.

    `audit` is None for no audit, a class to be built on the database, or a ready object.
    """
    db = Database(path / "built.db"); db.open(); apply_migrations(db.conn)
    repo = OutboxRepo(db)
    logger = None if audit is None else audit(db, now_fn=lambda: T0) if isinstance(audit, type) else audit
    sender = OutboxSender(db=db, repo=repo, transports=transports, now_fn=lambda: T0, max_attempts=max_attempts,
                          audit=logger, **sender_options)
    return SimpleNamespace(db=db, repo=repo, sender=sender)


def audit_rows(db):
    return [dict(row) for row in db.conn.execute("SELECT * FROM audit_log ORDER BY id")]


# --- delivered -------------------------------------------------------------


async def test_a_delivered_message_is_marked_sent_with_the_time_it_was_sent(tmp_path):
    tr = Transport()
    r = built(tmp_path, {"telegram": tr})
    mid = r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    assert r.sender.next_due() == T0
    assert await r.sender.process_due(T0 + MINUTE) == 1
    assert tr.sent == [{"text": "x"}]
    m = r.repo.get(mid)
    assert (m.status, m.sent_at, m.attempts, m.last_error) == ("sent", T0 + MINUTE, 0, None)
    assert r.sender.next_due() is None and audit_rows(r.db) == []     # a delivered message is no event


async def test_messages_are_sent_one_after_another_in_queue_order(tmp_path):
    events = []
    class Slow(Transport):
        async def send(self, payload):
            events.append("start " + payload["text"])
            await asyncio.sleep(0.01)
            events.append("end " + payload["text"])
            self.sent.append(payload)
    r = built(tmp_path, {"telegram": Slow()})
    for text in "abc": r.repo.enqueue(channel="telegram", payload={"text": text}, now=T0)
    assert await r.sender.process_due(T0) == 3
    assert events == [f"{phase} {text}" for text in "abc" for phase in ("start", "end")]


async def test_a_message_that_is_not_due_yet_is_left_alone(tmp_path):
    tr = Transport()
    r = built(tmp_path, {"telegram": tr})
    r.repo.enqueue(channel="telegram", payload={"text": "later"}, now=T0 + HOUR)
    assert await r.sender.process_due(T0) == 0 and tr.sent == []
    assert r.sender.next_due() == T0 + HOUR


async def test_without_a_time_the_clock_of_the_sender_is_used(tmp_path):
    tr = Transport()
    r = built(tmp_path, {"telegram": tr})
    r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    assert await r.sender.process_due() == 1 and tr.sent == [{"text": "x"}]


async def test_one_call_handles_one_batch_of_fifty(tmp_path):
    tr = Transport()
    r = built(tmp_path, {"telegram": tr})
    for _ in range(51): r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    assert await r.sender.process_due(T0) == 50
    assert await r.sender.process_due(T0) == 1 and len(tr.sent) == 51


# --- retried ---------------------------------------------------------------


async def test_each_retry_waits_twice_as_long_up_to_an_hour(tmp_path):
    r = built(tmp_path, {"telegram": Transport([DeliveryError("net")] * 13)}, max_attempts=13)
    mid = r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    delays, when = [], T0
    for _ in range(12):
        await r.sender.process_due(when)
        m = r.repo.get(mid)
        delays.append((m.next_attempt_at - when).total_seconds())
        when = m.next_attempt_at
    assert delays == [5, 10, 20, 40, 80, 160, 320, 640, 1280, 2560, 3600, 3600]
    assert (m.status, m.attempts) == ("pending", 12)
    await r.sender.process_due(when)
    assert (r.repo.get(mid).status, r.repo.get(mid).attempts) == ("dead", 13)


async def test_the_pause_the_receiver_asks_for_wins_over_the_backoff(tmp_path):
    tr = Transport([DeliveryError("net"), DeliveryError("429", retry_after=7)])
    r = built(tmp_path, {"telegram": tr})
    mid = r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    await r.sender.process_due(T0)
    await r.sender.process_due(T0 + 5 * SECOND)
    assert r.repo.get(mid).next_attempt_at == T0 + 12 * SECOND       # asked for 7 s, not 10 s


@pytest.mark.parametrize("retry_after", [0, -3, float("nan")])
async def test_a_pause_that_is_not_a_positive_number_is_ignored(tmp_path, retry_after):
    r = built(tmp_path, {"telegram": Transport([DeliveryError("429", retry_after=retry_after)])})
    mid = r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    await r.sender.process_due(T0)
    assert r.repo.get(mid).next_attempt_at == T0 + 5 * SECOND


async def test_a_very_long_pause_is_capped_at_an_hour(tmp_path):
    r = built(tmp_path, {"telegram": Transport([DeliveryError("429", retry_after=10 ** 12)])})
    mid = r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    await r.sender.process_due(T0)
    assert r.repo.get(mid).next_attempt_at == T0 + HOUR


async def test_an_unexpected_error_is_retried_and_its_text_is_not_kept(tmp_path, caplog):
    marker = "FAKE-TOKEN-MARKER"
    class Broken(Transport):
        async def send(self, payload): raise RuntimeError(f"request failed: https://api.example/{marker}/sendMessage")
    r = built(tmp_path, {"telegram": Broken()})
    mid = r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    with caplog.at_level(logging.ERROR, logger="assistantd.outbox_sender"):
        assert await r.sender.process_due(T0) == 1
    m = r.repo.get(mid)
    assert (m.status, m.attempts, m.next_attempt_at) == ("pending", 1, T0 + 5 * SECOND)
    assert "RuntimeError" in m.last_error and marker not in m.last_error
    assert "RuntimeError" in caplog.text and marker not in caplog.text


async def test_a_retry_is_reported_without_the_audit_log(tmp_path, caplog):
    r = built(tmp_path, {"telegram": Transport([DeliveryError("connection reset")])})
    r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    with caplog.at_level(logging.WARNING, logger="assistantd.outbox_sender"):
        await r.sender.process_due(T0)
    assert "connection reset" in caplog.text and audit_rows(r.db) == []


# --- dead ------------------------------------------------------------------


async def test_a_message_without_a_transport_is_dead_without_an_attempt(tmp_path):
    r = built(tmp_path, {"desktop": Transport()})
    mid = r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    assert await r.sender.process_due(T0) == 1
    m = r.repo.get(mid)
    assert (m.status, m.attempts, m.last_error) == ("dead", 0, "no transport")
    assert r.sender.next_due() is None


async def test_the_last_allowed_attempt_is_the_one_that_kills(tmp_path):
    for max_attempts in (1, 2, 3):
        r = built(tmp_path / str(max_attempts), {"telegram": Transport([DeliveryError("net")] * max_attempts)},
                  max_attempts=max_attempts)
        mid = r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
        for attempt in range(1, max_attempts + 1):
            await r.sender.process_due(r.repo.get(mid).next_attempt_at)
            m = r.repo.get(mid)
            assert (m.status, m.attempts, m.last_error) == (
                "dead" if attempt == max_attempts else "pending", attempt, "net")


async def test_every_dead_letter_leaves_one_audit_row(tmp_path):
    r = built(tmp_path, {"telegram": Transport([PermanentDeliveryError("403 Forbidden: bot was blocked by the user")]),
                         "desktop": Transport([DeliveryError("notify-send exited with status 1")])})
    tg = r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0 + MINUTE)
    ds = r.repo.enqueue(channel="desktop", payload={"text": "y"}, now=T0)
    await r.sender.process_due(T0 + MINUTE)
    keys = ("ts", "actor", "action", "target", "args_redacted_json", "result", "detail")
    assert [tuple(row[k] for k in keys) for row in audit_rows(r.db)] == [
        (T0_TEXT, "system", "outbox.dead", str(ds), '{"channel":"desktop"}', "error", "notify-send exited with status 1"),
        (T0_TEXT, "system", "outbox.dead", str(tg), '{"channel":"telegram"}', "error", "403 Forbidden: bot was blocked by the user"),
    ]
    assert r.repo.count_dead() == 2 and r.sender.next_due() is None


class ExplodingAudit:
    def write(self, **kwargs): raise RuntimeError("disk full")


async def test_a_dead_letter_and_its_audit_row_are_written_together_or_not_at_all(tmp_path):
    r = built(tmp_path, {"telegram": Transport([PermanentDeliveryError("bad")])}, audit=ExplodingAudit())
    mid = r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    with pytest.raises(RuntimeError): await r.sender.process_due(T0)
    assert r.repo.get(mid).status == "pending" and r.repo.count_dead() == 0


async def test_a_dead_message_does_not_stop_the_next_one(tmp_path):
    r = built(tmp_path, {"telegram": Transport([PermanentDeliveryError("bad")]), "desktop": Transport()})
    tg = r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    ds = r.repo.enqueue(channel="desktop", payload={"text": "y"}, now=T0)
    assert await r.sender.process_due(T0) == 2
    assert r.repo.get(tg).status == "dead" and r.repo.get(ds).status == "sent"


# --- a transport that does not answer, a message that is gone ---------------


class Silent(Transport):
    async def send(self, payload): await asyncio.sleep(3600)


async def test_a_transport_that_does_not_answer_cannot_hold_the_loop(tmp_path, caplog):
    r = built(tmp_path, {"telegram": Silent()}, send_timeout=0.02)
    mid = r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    with caplog.at_level(logging.WARNING, logger="assistantd.outbox_sender"):
        assert await asyncio.wait_for(r.sender.process_due(T0), 1.0) == 1
    m = r.repo.get(mid)
    assert (m.status, m.attempts, m.next_attempt_at) == ("pending", 1, T0 + 5 * SECOND)
    assert "within 0.02" in m.last_error and audit_rows(r.db) == []


async def test_a_message_discarded_while_its_send_was_in_flight_leaves_no_trace(tmp_path):
    class Discarding(Transport):
        async def send(self, payload):
            r.repo.discard_pending("reminder:7")        # the user finished the reminder meanwhile
            raise PermanentDeliveryError("too late")
    r = built(tmp_path, {"telegram": Discarding()})
    r.repo.enqueue(channel="telegram", payload={"text": "x"}, dedup_key="reminder:7:0:telegram", now=T0)
    assert await r.sender.process_due(T0) == 1
    assert audit_rows(r.db) == [] and r.repo.count_dead() == 0


# --- run loop --------------------------------------------------------------


def running(path, transports):
    """A sender whose loop is a task; returns (sender, repo, task)."""
    db = Database(path / "run.db"); db.open(); apply_migrations(db.conn)
    repo = OutboxRepo(db)
    sender = OutboxSender(db=db, repo=repo, transports=transports, now_fn=lambda: T0)
    return SimpleNamespace(sender=sender, repo=repo, task=asyncio.create_task(sender.run()))


async def finish(r):
    r.sender.stop()
    await asyncio.wait_for(r.task, 1.0)


async def test_run_delivers_what_is_queued_later_once_woken(tmp_path):
    tr = Transport()
    r = running(tmp_path, {"telegram": tr})
    try:
        await asyncio.sleep(0.02)
        assert r.sender.next_due() is None and not r.task.done()
        r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
        r.sender.wake()
        for _ in range(100):
            if tr.sent: break
            await asyncio.sleep(0.01)
        assert tr.sent == [{"text": "x"}]
    finally:
        await finish(r)


async def test_stop_ends_a_sender_waiting_for_a_distant_deadline(tmp_path):
    r = running(tmp_path, {"telegram": Transport()})
    try:
        r.repo.enqueue(channel="telegram", payload={"text": "later"}, now=T0 + timedelta(days=1))
        await asyncio.sleep(0.02)
        assert not r.task.done()
    finally:
        await finish(r)


async def test_a_sender_stopped_before_it_runs_returns_at_once(tmp_path):
    db = Database(tmp_path / "early.db"); db.open(); apply_migrations(db.conn)
    sender = OutboxSender(db=db, repo=OutboxRepo(db), transports={"telegram": Transport()}, now_fn=lambda: T0)
    sender.wake()                                       # harmless before the loop exists
    sender.stop()
    await asyncio.wait_for(sender.run(), 1.0)


def test_the_sender_is_a_due_handler(tmp_path):
    assert isinstance(built(tmp_path, {}).sender, DueHandler)


async def test_a_transport_that_swallows_the_cancellation_does_not_mark_the_message_sent(tmp_path):
    entered = asyncio.Event()

    class Swallowing:
        async def send(self, payload):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return                                      # as a careless transport might

    repo, sender = make(tmp_path, {"desktop": Swallowing()})
    mid = repo.enqueue(channel="desktop", payload={"text": "x"}, now=T0)
    task = asyncio.create_task(sender.process_due(T0))
    await asyncio.wait_for(entered.wait(), 5.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert repo.get(mid).status == "pending"                # it never left: not 'sent'


async def test_transport_ignoring_first_cancellation_cannot_trap_delivery(tmp_path):
    entered = asyncio.Event()
    finished = asyncio.Event()

    class Stubborn:
        async def send(self, payload):
            entered.set()
            try:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    await asyncio.Event().wait()
            finally:
                finished.set()

    r = built(tmp_path, {"telegram": Stubborn()}, send_timeout=.02)
    mid = r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    async with asyncio.timeout(2):
        assert await r.sender.process_due(T0) == 1
        await finished.wait()
    assert r.repo.get(mid).status == "pending"
    assert r.repo.get(mid).attempts == 1

    # Cancel before the timeout: leave the row pending and don't count an attempt.
    entered.clear()
    finished.clear()
    r2 = built(tmp_path / "abort", {"telegram": Stubborn()}, send_timeout=30)
    mid2 = r2.repo.enqueue(channel="telegram", payload={"text": "y"}, now=T0)
    task = asyncio.create_task(r2.sender.process_due(T0))
    async with asyncio.timeout(2):
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await finished.wait()
    assert r2.repo.get(mid2).status == "pending" and r2.repo.get(mid2).attempts == 0


async def test_unexpected_transport_cancellation_is_retried(tmp_path):
    class Cancelling:
        async def send(self, payload):
            raise asyncio.CancelledError

    r = built(tmp_path, {"telegram": Cancelling()})
    mid = r.repo.enqueue(channel="telegram", payload={"text": "x"}, now=T0)
    assert await r.sender.process_due(T0) == 1
    assert r.repo.get(mid).status == "pending" and r.repo.get(mid).attempts == 1


async def test_paused_channel_preserves_pending_until_reenabled(tmp_path):
    db = Database(tmp_path / "state.db")
    db.open()
    repo = OutboxRepo(db)
    desktop, telegram = Transport(), Transport()
    transports = {"desktop": desktop}
    paused = True
    sender = OutboxSender(db=db, repo=repo, transports=transports,
                          now_fn=lambda: T0, channel_paused=lambda ch: ch == "telegram" and paused)
    mid = repo.enqueue(channel="telegram", payload={"text": "wait"}, now=T0)
    repo.enqueue(channel="desktop", payload={"text": "now"}, now=T0)
    task = asyncio.create_task(sender.run())
    try:
        async with asyncio.timeout(2):
            while not desktop.sent:
                await asyncio.sleep(.01)
            assert repo.get(mid).status == "pending" and repo.get(mid).attempts == 0
            transports["telegram"] = telegram
            paused = False
            sender.wake()
            while not telegram.sent:
                await asyncio.sleep(.01)
        assert repo.get(mid).status == "sent"
    finally:
        sender.stop()
        await asyncio.wait_for(task, 2)
        db.close()
