import dataclasses
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from assistantd.audit import AuditLogger
from assistantd.reminders import ReminderService, ReminderNotFoundError, InvalidReminderStateError
from assistantd.scheduler import DueHandler
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo
from assistantd.store.reminders import ReminderRepo

T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
SECOND = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)
MAX_SNOOZE = 7 * 24 * 60


def make(tmp_path, desktop=True, telegram=True, **overrides):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    repo, outbox = ReminderRepo(db), OutboxRepo(db)
    svc = ReminderService(**(dict(
        db=db, repo=repo, outbox=outbox, desktop_enabled=lambda: desktop, telegram_enabled=lambda: telegram,
        now=lambda: T0, audit=AuditLogger(db, now_fn=lambda: T0)) | overrides))
    return svc, repo, outbox, db


def rig(path, desktop=True, telegram=True, **overrides):
    """The plan's make(), with counters on the two wake callbacks."""
    svc, repo, outbox, db = make(path, desktop, telegram,
                                 on_change=lambda: counts.changes.append(1),
                                 on_outbox=lambda: counts.wakes.append(1), **overrides)
    counts = SimpleNamespace(svc=svc, repo=repo, outbox=outbox, db=db, changes=[], wakes=[])
    return counts


def audit_rows(db):
    return [dict(row) for row in db.conn.execute("SELECT * FROM audit_log ORDER BY id")]


def committed(path, table, column):
    """What another connection sees: committed rows only."""
    with closing(sqlite3.connect(path / "s.db")) as other:
        return [row[0] for row in other.execute(f"SELECT {column} FROM {table} ORDER BY id")]


# --- tests from the plan ---------------------------------------------------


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


# --- create ----------------------------------------------------------------


def test_create_returns_the_stored_reminder_stripped_and_pending(tmp_path):
    svc, repo, *_ = make(tmp_path)
    r = svc.create(text="  tea  ", due_at=T0 + 5 * MINUTE, created_by="alice")
    assert dataclasses.astuple(r) == dataclasses.astuple(repo.get(r.id))
    assert (r.text, r.status, r.snooze_count, r.misfire) == ("tea", "pending", 0, False)
    assert (r.due_at, r.created_at, r.created_by) == (T0 + 5 * MINUTE, T0, "alice")
    assert svc.next_due() == T0 + 5 * MINUTE


def test_create_measures_the_text_after_stripping(tmp_path):
    svc, *_ = make(tmp_path)
    longest = svc.create(text="x" * 4096, due_at=T0, created_by="user")
    padded = svc.create(text="x" * 4096 + "   ", due_at=T0, created_by="user")
    assert len(longest.text) == len(padded.text) == 4096


@pytest.mark.parametrize("text", [None, 123, ["tea"], "", " \t\n "])
def test_create_rejects_text_that_is_not_a_non_empty_string(tmp_path, text):
    svc, repo, *_ = make(tmp_path)
    with pytest.raises(ValueError): svc.create(text=text, due_at=T0, created_by="user")
    assert repo.list() == []


def test_create_requires_an_aware_due_time_and_stores_it_in_utc(tmp_path):
    svc, *_ = make(tmp_path)
    with pytest.raises(ValueError, match="timezone-aware"):
        svc.create(text="tea", due_at=T0.replace(tzinfo=None), created_by="user")
    for due_at in ("2026-12-19T09:00:00Z", 123, None):
        with pytest.raises(ValueError): svc.create(text="tea", due_at=due_at, created_by="user")
    plus5 = timezone(timedelta(hours=5))
    r = svc.create(text="tea", due_at=T0.astimezone(plus5), created_by="user")
    assert r.due_at == T0 and r.due_at.tzinfo == timezone.utc


def test_the_audit_log_is_optional(tmp_path):
    svc, repo, outbox, db = make(tmp_path, audit=None)
    r = svc.create(text="tea", due_at=T0, created_by="user")
    svc.done(r.id)
    assert audit_rows(db) == []


# --- done, snooze, cancel --------------------------------------------------


def test_changes_are_audited_with_who_made_them(tmp_path):
    svc, repo, outbox, db = make(tmp_path)
    a = svc.create(text="tea", due_at=T0, created_by="alice")
    svc.done(a.id, actor_id="telegram")
    b = svc.create(text="more", due_at=T0, created_by="bob")
    svc.snooze(b.id, 10, actor_id="telegram")
    svc.cancel(b.id, actor_id="api")
    keys = ("ts", "actor", "actor_id", "action", "target", "args_redacted_json", "result")
    assert [tuple(row[k] for k in keys) for row in audit_rows(db)] == [
        ("2026-12-19T09:00:00.000Z", "user", "alice", "reminders.create", str(a.id), "{}", "ok"),
        ("2026-12-19T09:00:00.000Z", "user", "telegram", "reminders.done", str(a.id), "{}", "ok"),
        ("2026-12-19T09:00:00.000Z", "user", "bob", "reminders.create", str(b.id), "{}", "ok"),
        ("2026-12-19T09:00:00.000Z", "user", "telegram", "reminders.snooze", str(b.id), '{"minutes":10}', "ok"),
        ("2026-12-19T09:00:00.000Z", "user", "api", "reminders.cancel", str(b.id), "{}", "ok"),
    ]


def test_done_returns_the_finished_reminder_with_the_time_of_the_clock(tmp_path):
    svc, repo, *_ = make(tmp_path, now=lambda: T0 + 30 * MINUTE)
    a = svc.create(text="tea", due_at=T0, created_by="user")
    done = svc.done(a.id)
    assert done == repo.get(a.id)
    assert (done.status, done.done_at, done.cancelled_at, done.notified_at) == ("done", T0 + 30 * MINUTE, None, None)


def test_cancel_returns_the_cancelled_reminder(tmp_path):
    svc, repo, *_ = make(tmp_path)
    a = svc.create(text="tea", due_at=T0, created_by="user")
    cancelled = svc.cancel(a.id)
    assert cancelled == repo.get(a.id)
    assert (cancelled.status, cancelled.cancelled_at) == ("cancelled", T0)
    assert svc.next_due() is None


def test_a_missing_reminder_is_reported_apart_from_a_finished_one(tmp_path):
    svc, repo, outbox, db = make(tmp_path)
    changes = (svc.done, svc.cancel, lambda reminder_id: svc.snooze(reminder_id, 10))
    for change in changes:
        with pytest.raises(ReminderNotFoundError): change(9999)
    a = svc.create(text="tea", due_at=T0, created_by="user")
    svc.done(a.id)
    b = svc.create(text="more", due_at=T0, created_by="user")
    svc.cancel(b.id)
    for change in changes:
        with pytest.raises(InvalidReminderStateError): change(a.id)
        with pytest.raises(InvalidReminderStateError): change(b.id)
    assert len(audit_rows(db)) == 4          # two creates, one done, one cancel: nothing for the refusals


async def test_a_notified_reminder_can_still_be_done_snoozed_or_cancelled(tmp_path):
    svc, repo, *_ = make(tmp_path)
    for text in ("a", "b", "c"): svc.create(text=text, due_at=T0, created_by="user")
    await svc.fire_due(T0)
    a, b, c = repo.list()
    assert svc.done(a.id).status == "done"
    assert svc.snooze(b.id, 5).status == "pending"
    assert svc.cancel(c.id).status == "cancelled"


async def test_snooze_moves_the_reminder_and_clears_the_notification(tmp_path):
    r = rig(tmp_path)
    a = r.svc.create(text="tea", due_at=T0 - 2 * MINUTE, created_by="user")
    await r.svc.fire_due(T0)                            # two minutes late: flagged as a misfire
    assert r.repo.get(a.id).misfire is True
    r.changes.clear()
    moved = r.svc.snooze(a.id, 10, actor_id="telegram")
    assert (moved.status, moved.snooze_count, moved.misfire, moved.notified_at) == ("pending", 1, False, None)
    assert moved.due_at == T0 + 10 * MINUTE and r.svc.next_due() == T0 + 10 * MINUTE
    assert r.changes == [1]


@pytest.mark.parametrize("minutes", [1, MAX_SNOOZE])
def test_snooze_accepts_both_ends_of_its_range(tmp_path, minutes):
    svc, *_ = make(tmp_path)
    a = svc.create(text="tea", due_at=T0, created_by="user")
    assert svc.snooze(a.id, minutes).due_at == T0 + minutes * MINUTE


@pytest.mark.parametrize("minutes", [0, -1, MAX_SNOOZE + 1])
def test_snooze_rejects_minutes_out_of_range_and_leaves_the_reminder_alone(tmp_path, minutes):
    r = rig(tmp_path)
    a = r.svc.create(text="tea", due_at=T0, created_by="user")
    r.changes.clear(); rows = audit_rows(r.db)
    with pytest.raises(ValueError): r.svc.snooze(a.id, minutes)
    assert r.repo.get(a.id) == a and r.changes == [] and audit_rows(r.db) == rows


def test_the_scheduler_is_woken_once_per_successful_change(tmp_path):
    r = rig(tmp_path)
    a = r.svc.create(text="a", due_at=T0, created_by="user")
    r.svc.snooze(a.id, 5)
    r.svc.done(a.id)
    b = r.svc.create(text="b", due_at=T0, created_by="user")
    r.svc.cancel(b.id)
    assert r.changes == [1, 1, 1, 1, 1]
    assert r.wakes == []


class ExplodingAudit:
    def write(self, **kwargs): raise RuntimeError("disk full")


def test_a_failed_audit_row_takes_the_change_with_it(tmp_path):
    r = rig(tmp_path, audit=ExplodingAudit())
    with pytest.raises(RuntimeError): r.svc.create(text="tea", due_at=T0, created_by="user")
    assert r.repo.list() == [] and r.changes == []


def test_the_scheduler_is_woken_only_once_each_change_is_committed(tmp_path):
    seen = []
    svc, repo, outbox, db = make(tmp_path, on_change=lambda: seen.append(committed(tmp_path, "reminders", "status")))
    a = svc.create(text="tea", due_at=T0, created_by="user")
    svc.done(a.id)
    assert seen == [["pending"], ["done"]]


# --- fire_due --------------------------------------------------------------


async def test_fire_due_works_by_the_time_it_is_given_not_by_the_service_clock(tmp_path):
    r = rig(tmp_path)                                  # the service clock stands at T0
    a = r.svc.create(text="tea", due_at=T0 + 30 * SECOND, created_by="user")
    await r.svc.fire_due(T0 + MINUTE)                  # the scheduler's clock: half a minute late
    assert r.repo.get(a.id).notified_at == T0 + MINUTE
    assert r.outbox.due(T0 + MINUTE) != []


async def test_fire_due_builds_the_two_payloads(tmp_path):
    r = rig(tmp_path)
    a = r.svc.create(text="tea", due_at=T0 - 30 * SECOND, created_by="user")
    await r.svc.fire_due(T0)                            # half a minute late is still on time
    telegram, desktop = r.outbox.due(T0)
    assert desktop.channel == "desktop" and desktop.payload == {"text": "tea", "severity": "info"}
    assert telegram.channel == "telegram" and telegram.payload["text"] == "tea"
    assert [[b["text"] for b in row] for row in telegram.payload["inline_keyboard"]] == [
        ["Готово"], ["Отложить 10 мин"], ["Отложить 1 ч"]]
    assert [b["callback_data"] for row in telegram.payload["inline_keyboard"] for b in row] == [
        f"reminder:done:{a.id}", f"reminder:snooze:{a.id}:10", f"reminder:snooze:{a.id}:60"]
    notified = r.repo.get(a.id)
    assert (notified.status, notified.notified_at, notified.misfire) == ("notified", T0, False)
    assert r.wakes == [1]


async def test_the_sender_is_woken_only_once_the_messages_are_committed(tmp_path):
    seen = []
    svc, repo, outbox, db = make(tmp_path, on_outbox=lambda: seen.append(committed(tmp_path, "outbox", "channel")))
    svc.create(text="tea", due_at=T0, created_by="user")
    await svc.fire_due(T0)
    assert seen == [["telegram", "desktop"]]


async def test_a_late_reminder_says_when_it_was_due_in_local_time(tmp_path):
    r = rig(tmp_path)
    r.svc.create(text="tea", due_at=T0, created_by="user")
    await r.svc.fire_due(T0 + 61 * SECOND)
    prefix = "⏰ Пропущено (было " + T0.astimezone().strftime("%Y-%m-%d %H:%M") + "): "
    late = r.repo.list()[0]
    assert (late.notified_at, late.misfire) == (T0 + 61 * SECOND, True)
    messages = r.outbox.due(T0 + 2 * MINUTE)
    assert next(m.payload for m in messages if m.channel == "desktop") == {"text": prefix + "tea", "severity": "warning"}
    assert next(m.payload["text"] for m in messages if m.channel == "telegram") == prefix + "tea"


@pytest.mark.parametrize("desktop,telegram,channels",
                         [(True, False, {"desktop"}), (False, True, {"telegram"}), (False, False, set())])
async def test_only_the_enabled_channels_get_a_message(tmp_path, desktop, telegram, channels):
    r = rig(tmp_path, desktop=desktop, telegram=telegram)
    a = r.svc.create(text="tea", due_at=T0, created_by="user")
    await r.svc.fire_due(T0)
    assert {m.channel for m in r.outbox.due(T0)} == channels
    assert r.repo.get(a.id).status == "notified"     # it does not wait for a channel to be switched on
    assert len(r.wakes) == len(channels)


async def test_due_reminders_are_served_in_the_order_of_their_deadlines(tmp_path):
    r = rig(tmp_path, telegram=False)
    r.svc.create(text="later", due_at=T0, created_by="user")
    r.svc.create(text="earlier", due_at=T0 - MINUTE, created_by="user")
    await r.svc.fire_due(T0)
    assert [m.payload["text"] for m in r.outbox.due(T0)] == ["earlier", "later"]
    assert len(r.wakes) == 2


async def test_a_reminder_finished_meanwhile_is_not_delivered(tmp_path):
    r = rig(tmp_path)
    a = r.svc.create(text="tea", due_at=T0, created_by="user")
    due_pending = r.repo.due_pending
    def listed_then_finished_by_the_user(now):
        due = due_pending(now)
        r.svc.done(a.id)
        return due
    r.repo.due_pending = listed_then_finished_by_the_user
    await r.svc.fire_due(T0)
    assert r.outbox.due(T0) == [] and r.wakes == [] and r.repo.get(a.id).status == "done"


def failing_enqueue(**kwargs):
    raise sqlite3.OperationalError("disk I/O error")


async def test_a_reminder_whose_message_cannot_be_queued_stays_pending(tmp_path):
    r = rig(tmp_path)
    a = r.svc.create(text="tea", due_at=T0, created_by="user")
    r.outbox.enqueue = failing_enqueue
    with pytest.raises(sqlite3.OperationalError): await r.svc.fire_due(T0)
    assert r.repo.get(a.id).status == "pending" and r.outbox.due(T0) == [] and r.wakes == []


async def test_fire_due_with_nothing_to_do_touches_nothing(tmp_path):
    r = rig(tmp_path)
    r.svc.create(text="tea", due_at=T0 + MINUTE, created_by="user")
    await r.svc.fire_due(T0)
    assert r.outbox.due(T0) == [] and r.wakes == [] and r.svc.next_due() == T0 + MINUTE


async def test_fire_due_rejects_a_clock_without_a_timezone(tmp_path):
    svc, repo, *_ = make(tmp_path)
    svc.create(text="tea", due_at=T0, created_by="user")
    with pytest.raises(ValueError, match="timezone-aware"): await svc.fire_due(T0.replace(tzinfo=None))
    assert repo.list()[0].status == "pending"


# --- messages left over from an earlier notification ------------------------


async def test_snoozing_drops_what_is_still_waiting_from_the_earlier_notification(tmp_path):
    r = rig(tmp_path)
    mine = r.svc.create(text="mine", due_at=T0, created_by="user")
    other = r.svc.create(text="other", due_at=T0, created_by="user")
    await r.svc.fire_due(T0)
    def message(key): return next(m for m in r.outbox.due(T0) if m.dedup_key == key)
    delivered = message(f"reminder:{mine.id}:0:desktop").id
    r.outbox.mark_sent(delivered, now=T0)                          # already shown on the desktop
    r.outbox.mark_dead(message(f"reminder:{other.id}:0:desktop").id, attempts=1, error="x")
    # the telegram message of each reminder is still waiting for a retry
    r.svc.snooze(mine.id, 10)
    assert [m.dedup_key for m in r.outbox.due(T0)] == [f"reminder:{other.id}:0:telegram"]
    assert r.outbox.get(delivered).status == "sent" and r.outbox.count_dead() == 1
    await r.svc.fire_due(T0 + 10 * MINUTE)                         # the new notification is a new message
    assert sorted(m.dedup_key for m in r.outbox.due(T0 + 10 * MINUTE)) == [
        f"reminder:{mine.id}:1:desktop", f"reminder:{mine.id}:1:telegram", f"reminder:{other.id}:0:telegram"]


@pytest.mark.parametrize("finish", ["done", "cancel"])
async def test_finishing_a_reminder_drops_what_is_still_waiting_for_it(tmp_path, finish):
    r = rig(tmp_path)
    a = r.svc.create(text="a", due_at=T0, created_by="user")
    b = r.svc.create(text="b", due_at=T0, created_by="user")
    await r.svc.fire_due(T0)
    getattr(r.svc, finish)(a.id)
    assert {m.dedup_key for m in r.outbox.due(T0)} == {f"reminder:{b.id}:0:desktop", f"reminder:{b.id}:0:telegram"}


# --- read helpers ----------------------------------------------------------


def test_list_and_count_follow_the_repository(tmp_path):
    svc, *_ = make(tmp_path)
    svc.create(text="a", due_at=T0 + MINUTE, created_by="user")
    b = svc.create(text="b", due_at=T0, created_by="user")
    svc.done(b.id)
    assert [x.text for x in svc.list()] == ["b", "a"]
    assert [x.id for x in svc.list("done")] == [b.id]
    assert svc.list("cancelled") == []
    assert svc.count_by_status() == {"pending": 1, "notified": 0, "done": 1, "cancelled": 0}


async def test_next_due_follows_the_pending_reminders_only(tmp_path):
    r = rig(tmp_path)
    assert r.svc.next_due() is None
    r.svc.create(text="a", due_at=T0 + 5 * MINUTE, created_by="user")
    b = r.svc.create(text="b", due_at=T0 + MINUTE, created_by="user")
    assert r.svc.next_due() == T0 + MINUTE
    r.svc.cancel(b.id)
    assert r.svc.next_due() == T0 + 5 * MINUTE
    await r.svc.fire_due(T0 + 5 * MINUTE)
    assert r.svc.next_due() is None


def test_the_service_is_a_due_handler(tmp_path):
    svc, *_ = make(tmp_path)
    assert isinstance(svc, DueHandler)


async def test_fire_due_at_start_counts_even_a_small_lateness_as_missed(tmp_path):
    r = rig(tmp_path)
    r.svc.create(text="tea", due_at=T0, created_by="user")
    await r.svc.fire_due(T0 + 30 * SECOND, at_start=True)
    late = r.repo.list()[0]
    assert (late.status, late.misfire) == ("notified", True)
    desktop = next(m for m in r.outbox.due(T0 + 2 * MINUTE) if m.channel == "desktop")
    assert desktop.payload["text"].startswith("⏰ Пропущено") and desktop.payload["severity"] == "warning"
    running = rig(tmp_path / "b")                           # the same lateness while running is no misfire
    running.svc.create(text="tea", due_at=T0, created_by="user")
    await running.svc.fire_due(T0 + 30 * SECOND)
    assert running.repo.list()[0].misfire is False
