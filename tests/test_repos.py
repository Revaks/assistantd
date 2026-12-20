import dataclasses
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxMessage, OutboxRepo
from assistantd.store.processed import ProcessedRepo
from assistantd.store.reminders import Reminder, ReminderRepo

NOW = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
SECOND = timedelta(seconds=1)


def make_db(tmp_path):
    db = Database(tmp_path / "state.db"); db.open(); apply_migrations(db.conn); return db


# --- tests from the plan ---------------------------------------------------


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


# --- ReminderRepo ----------------------------------------------------------


def test_add_returns_the_stored_row_with_defaults(tmp_path):
    repo = ReminderRepo(make_db(tmp_path))
    due = NOW + timedelta(minutes=5)
    r = repo.add(text="tea", due_at=due, created_by="telegram", now=NOW)
    assert dataclasses.is_dataclass(r) and isinstance(r, Reminder)
    assert r == Reminder(id=1, text="tea", due_at=due, created_at=NOW, created_by="telegram",
                         status="pending", misfire=False, snooze_count=0, notified_at=None,
                         done_at=None, cancelled_at=None)
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.status = "done"
    assert repo.get(999) is None


def test_non_utc_inputs_are_stored_as_utc_and_read_back_as_utc(tmp_path):
    db = make_db(tmp_path)
    repo = ReminderRepo(db)
    plus_three = timezone(timedelta(hours=3))
    due = datetime(2026, 12, 19, 12, 0, 0, 123456, tzinfo=plus_three)
    created = datetime(2026, 12, 19, 11, 0, tzinfo=plus_three)
    r = repo.add(text="tea", due_at=due, created_by="user", now=created)
    assert db.conn.execute("SELECT due_at, created_at FROM reminders").fetchone()[:] == (
        "2026-12-19T09:00:00.123Z", "2026-12-19T08:00:00.000Z")
    assert r.due_at == datetime(2026, 12, 19, 9, 0, 0, 123000, tzinfo=timezone.utc)
    assert r.due_at.tzinfo is timezone.utc and r.created_at.tzinfo is timezone.utc


def test_naive_datetimes_are_rejected_before_anything_is_written(tmp_path):
    db = make_db(tmp_path)
    reminders, outbox, processed = ReminderRepo(db), OutboxRepo(db), ProcessedRepo(db)
    naive = NOW.replace(tzinfo=None)
    with pytest.raises(ValueError):
        reminders.add(text="x", due_at=naive, created_by="user", now=NOW)
    with pytest.raises(ValueError):
        reminders.add(text="x", due_at=NOW, created_by="user", now=naive)
    r = reminders.add(text="x", due_at=NOW, created_by="user", now=NOW)
    with pytest.raises(ValueError):
        reminders.due_pending(naive)
    with pytest.raises(ValueError):
        reminders.mark_done(r.id, now=naive)
    with pytest.raises(ValueError):
        outbox.enqueue(channel="desktop", payload={}, now=naive)
    with pytest.raises(ValueError):
        processed.mark_once("telegram", "1", naive)
    with pytest.raises(ValueError):
        outbox.prune_sent(before=naive)
    with pytest.raises(ValueError):
        processed.prune(before=naive)
    assert reminders.get(r.id).status == "pending"
    assert outbox.count_pending() == 0
    assert db.conn.execute("SELECT COUNT(*) FROM processed_messages").fetchone()[0] == 0


def test_due_pending_is_inclusive_and_covers_only_pending_reminders(tmp_path):
    repo = ReminderRepo(make_db(tmp_path))
    early = repo.add(text="early", due_at=NOW - SECOND, created_by="user", now=NOW)
    exact = repo.add(text="exact", due_at=NOW, created_by="user", now=NOW)
    late = repo.add(text="late", due_at=NOW + SECOND, created_by="user", now=NOW)
    notified = repo.add(text="notified", due_at=NOW - SECOND, created_by="user", now=NOW)
    assert repo.mark_notified(notified.id, now=NOW, misfire=True) is True
    assert repo.due_pending(NOW) == [early, exact]
    assert repo.next_due_at() == NOW - SECOND
    for r in (early, exact):
        repo.mark_done(r.id, now=NOW)
    assert repo.next_due_at() == NOW + SECOND == late.due_at
    repo.cancel(late.id, now=NOW)
    assert repo.next_due_at() is None and repo.due_pending(NOW + DAY) == []


def test_mark_notified_records_the_time_and_the_misfire_flag(tmp_path):
    repo = ReminderRepo(make_db(tmp_path))
    on_time = repo.add(text="on time", due_at=NOW, created_by="user", now=NOW)
    late = repo.add(text="late", due_at=NOW, created_by="user", now=NOW)
    later = NOW + timedelta(minutes=5)
    assert repo.mark_notified(on_time.id, now=later, misfire=False) is True
    assert repo.mark_notified(late.id, now=later, misfire=True) is True
    assert (repo.get(on_time.id).status, repo.get(on_time.id).misfire) == ("notified", False)
    assert (repo.get(late.id).status, repo.get(late.id).misfire) == ("notified", True)
    assert repo.get(late.id).notified_at == later
    assert repo.get(late.id).done_at is None and repo.get(late.id).cancelled_at is None
    raw = repo.get(late.id).misfire
    assert isinstance(raw, bool) and isinstance(repo.get(on_time.id).misfire, bool)


def test_list_orders_by_due_time_and_filters_by_status(tmp_path):
    repo = ReminderRepo(make_db(tmp_path))
    second = repo.add(text="second", due_at=NOW + timedelta(minutes=2), created_by="user", now=NOW)
    first = repo.add(text="first", due_at=NOW + timedelta(minutes=1), created_by="user", now=NOW)
    third = repo.add(text="third", due_at=NOW + timedelta(minutes=3), created_by="user", now=NOW)
    repo.cancel(third.id, now=NOW)
    cancelled = repo.get(third.id)
    assert cancelled.status == "cancelled"
    assert repo.list() == [first, second, cancelled]
    assert repo.list(status="pending") == [first, second]
    assert repo.list(status="cancelled") == [cancelled]
    assert repo.list(status="done") == []


@pytest.mark.parametrize("finish", ["mark_done", "cancel"])
@pytest.mark.parametrize("follow_up", ["mark_done", "cancel", "snooze", "mark_notified"])
def test_a_finished_reminder_rejects_every_further_change(tmp_path, finish, follow_up):
    repo = ReminderRepo(make_db(tmp_path))
    r = repo.add(text="x", due_at=NOW, created_by="user", now=NOW)
    at = NOW + timedelta(minutes=1)
    assert getattr(repo, finish)(r.id, now=at) is True
    if follow_up == "snooze":
        assert repo.snooze(r.id, minutes=5, now=at) is False
    elif follow_up == "mark_notified":
        assert repo.mark_notified(r.id, now=at, misfire=False) is False
    else:
        assert getattr(repo, follow_up)(r.id, now=at) is False
    after = repo.get(r.id)
    final = "done" if finish == "mark_done" else "cancelled"
    assert (after.status, after.due_at, after.snooze_count) == (final, NOW, 0)
    assert getattr(after, f"{final}_at") == at
    assert getattr(after, "cancelled_at" if final == "done" else "done_at") is None


def test_snooze_returns_to_pending_and_clears_the_notification_state(tmp_path):
    repo = ReminderRepo(make_db(tmp_path))
    r = repo.add(text="x", due_at=NOW, created_by="user", now=NOW)
    fired = NOW + timedelta(minutes=5)
    assert repo.mark_notified(r.id, now=fired, misfire=True) is True
    assert repo.snooze(r.id, minutes=10, now=fired) is True
    snoozed = repo.get(r.id)
    assert (snoozed.status, snoozed.snooze_count, snoozed.misfire, snoozed.notified_at) == (
        "pending", 1, False, None)
    assert snoozed.due_at == fired + timedelta(minutes=10)
    assert snoozed.done_at is None and snoozed.cancelled_at is None
    assert repo.due_pending(fired + timedelta(minutes=10)) == [snoozed]
    assert repo.next_due_at() == fired + timedelta(minutes=10)
    assert repo.snooze(r.id, minutes=60, now=fired) is True
    assert (repo.get(r.id).snooze_count, repo.get(r.id).due_at) == (2, fired + timedelta(hours=1))


def test_snooze_applies_to_a_reminder_that_has_not_fired_yet(tmp_path):
    repo = ReminderRepo(make_db(tmp_path))
    r = repo.add(text="x", due_at=NOW + timedelta(minutes=1), created_by="user", now=NOW)
    assert repo.snooze(r.id, minutes=10, now=NOW) is True
    after = repo.get(r.id)
    assert (after.status, after.snooze_count, after.due_at) == ("pending", 1, NOW + timedelta(minutes=10))


@pytest.mark.parametrize("minutes", [1, 10080])
def test_snooze_accepts_the_boundary_durations(tmp_path, minutes):
    repo = ReminderRepo(make_db(tmp_path))
    r = repo.add(text="x", due_at=NOW, created_by="user", now=NOW)
    assert repo.snooze(r.id, minutes=minutes, now=NOW) is True
    assert repo.get(r.id).due_at == NOW + timedelta(minutes=minutes)


@pytest.mark.parametrize("minutes", [0, -1, 10081])
def test_snooze_rejects_durations_outside_one_minute_to_one_week(tmp_path, minutes):
    repo = ReminderRepo(make_db(tmp_path))
    r = repo.add(text="x", due_at=NOW, created_by="user", now=NOW)
    with pytest.raises(ValueError):
        repo.snooze(r.id, minutes=minutes, now=NOW)
    assert repo.get(r.id) == r


def test_count_by_status_names_every_status_even_when_empty(tmp_path):
    repo = ReminderRepo(make_db(tmp_path))
    assert repo.count_by_status() == {"pending": 0, "notified": 0, "done": 0, "cancelled": 0}
    a = repo.add(text="a", due_at=NOW, created_by="user", now=NOW)
    b = repo.add(text="b", due_at=NOW, created_by="user", now=NOW)
    repo.mark_notified(a.id, now=NOW, misfire=False)
    repo.cancel(b.id, now=NOW)
    assert repo.count_by_status() == {"pending": 0, "notified": 1, "done": 0, "cancelled": 1}


# --- OutboxRepo ------------------------------------------------------------


def test_enqueue_without_dedup_key_never_collides(tmp_path):
    repo = OutboxRepo(make_db(tmp_path))
    ids = [repo.enqueue(channel="desktop", payload={"n": n}, now=NOW) for n in range(3)]
    assert len(set(ids)) == 3 and all(ids)


def test_duplicate_dedup_key_keeps_the_first_payload(tmp_path):
    repo = OutboxRepo(make_db(tmp_path))
    first = repo.enqueue(channel="telegram", payload={"text": "first"}, dedup_key="config-error:abc", now=NOW)
    assert repo.enqueue(channel="telegram", payload={"text": "second"}, dedup_key="config-error:abc",
                        now=NOW + DAY) is None
    assert repo.get(first).payload == {"text": "first"}
    assert repo.count_pending() == 1
    other = repo.enqueue(channel="desktop", payload={}, dedup_key="config-error:xyz", now=NOW)
    assert other != first


def test_payload_round_trips_and_the_row_starts_pending(tmp_path):
    db = make_db(tmp_path)
    repo = OutboxRepo(db)
    payload = {
        "text": "Привет, мир",
        "chat_id": 5,
        "inline_keyboard": [[{"text": "Готово", "callback_data": "reminder:done:1"}]],
    }
    mid = repo.enqueue(channel="telegram", payload=payload, now=NOW)
    m = repo.get(mid)
    assert isinstance(m, OutboxMessage)
    assert m == OutboxMessage(id=mid, channel="telegram", payload=payload, dedup_key=None, status="pending",
                              attempts=0, next_attempt_at=NOW, last_error=None, created_at=NOW, sent_at=None)
    with pytest.raises(dataclasses.FrozenInstanceError):
        m.status = "sent"
    stored = db.conn.execute("SELECT payload_json FROM outbox").fetchone()[0]
    assert stored == '{"text":"Привет, мир","chat_id":5,"inline_keyboard":[[{"text":"Готово","callback_data":"reminder:done:1"}]]}'
    assert repo.get(999) is None


def test_unserializable_payload_is_rejected_and_leaves_no_row(tmp_path):
    repo = OutboxRepo(make_db(tmp_path))
    with pytest.raises(TypeError):
        repo.enqueue(channel="desktop", payload={"at": NOW}, now=NOW)
    assert repo.count_pending() == 0


def test_only_a_repeated_dedup_key_is_swallowed_other_violations_surface(tmp_path):
    repo = OutboxRepo(make_db(tmp_path))
    with pytest.raises(sqlite3.IntegrityError):
        repo.enqueue(channel=None, payload={}, now=NOW)
    assert repo.count_pending() == 0


def test_due_orders_by_next_attempt_and_honours_the_limit(tmp_path):
    repo = OutboxRepo(make_db(tmp_path))
    a = repo.enqueue(channel="desktop", payload={"n": "a"}, now=NOW + 30 * SECOND)
    b = repo.enqueue(channel="desktop", payload={"n": "b"}, now=NOW + 5 * SECOND)
    c = repo.enqueue(channel="desktop", payload={"n": "c"}, now=NOW + 20 * SECOND)
    repo.mark_dead(c, attempts=1, error="permanent")
    assert repo.due(NOW) == []
    assert [m.id for m in repo.due(NOW + 5 * SECOND)] == [b]
    assert [m.id for m in repo.due(NOW + DAY)] == [b, a]
    assert [m.id for m in repo.due(NOW + DAY, limit=1)] == [b]
    assert repo.next_due_at() == NOW + 5 * SECOND


def test_schedule_retry_keeps_the_message_pending_with_its_bookkeeping(tmp_path):
    repo = OutboxRepo(make_db(tmp_path))
    mid = repo.enqueue(channel="telegram", payload={"text": "x"}, now=NOW)
    retry_at = NOW + 5 * SECOND
    repo.schedule_retry(mid, attempts=1, next_attempt_at=retry_at, error="net")
    m = repo.get(mid)
    assert (m.status, m.attempts, m.next_attempt_at, m.last_error) == ("pending", 1, retry_at, "net")
    assert repo.due(NOW) == [] and [x.id for x in repo.due(retry_at)] == [mid]
    assert (repo.count_pending(), repo.count_dead()) == (1, 0)
    assert repo.next_due_at() == retry_at


def test_mark_sent_records_the_time_and_clears_the_queue(tmp_path):
    repo = OutboxRepo(make_db(tmp_path))
    mid = repo.enqueue(channel="telegram", payload={}, now=NOW)
    repo.schedule_retry(mid, attempts=3, next_attempt_at=NOW, error="net")
    assert repo.mark_sent(mid, now=NOW + SECOND) is None
    m = repo.get(mid)
    assert (m.status, m.sent_at, m.attempts) == ("sent", NOW + SECOND, 3)
    assert (repo.count_pending(), repo.count_dead()) == (0, 0)
    assert repo.due(NOW + DAY) == [] and repo.next_due_at() is None


def test_dead_messages_are_final_and_never_selected_or_pruned_automatically(tmp_path):
    repo = OutboxRepo(make_db(tmp_path))
    mid = repo.enqueue(channel="telegram", payload={}, now=NOW - 400 * DAY)
    repo.mark_dead(mid, attempts=10, error="TelegramBadRequest: chat not found")
    m = repo.get(mid)
    assert (m.status, m.attempts, m.last_error, m.sent_at) == ("dead", 10, "TelegramBadRequest: chat not found", None)
    assert (repo.count_pending(), repo.count_dead()) == (0, 1)
    assert repo.due(NOW + 3650 * DAY) == [] and repo.next_due_at() is None
    assert repo.prune_sent(before=NOW + 3650 * DAY) == 0
    assert repo.get(mid) is not None


def test_prune_sent_removes_only_sent_rows_older_than_the_cutoff(tmp_path):
    repo = OutboxRepo(make_db(tmp_path))
    cutoff = NOW - 7 * DAY
    old = repo.enqueue(channel="desktop", payload={"n": "old"}, now=cutoff - SECOND)
    repo.mark_sent(old, now=cutoff - SECOND)
    exact = repo.enqueue(channel="desktop", payload={"n": "exact"}, now=cutoff)
    repo.mark_sent(exact, now=cutoff)
    fresh = repo.enqueue(channel="desktop", payload={"n": "fresh"}, now=cutoff + SECOND)
    repo.mark_sent(fresh, now=cutoff + SECOND)
    pending = repo.enqueue(channel="desktop", payload={"n": "pending"}, now=cutoff - DAY)
    dead = repo.enqueue(channel="desktop", payload={"n": "dead"}, now=cutoff - DAY)
    repo.mark_dead(dead, attempts=1, error="x")
    assert repo.prune_sent(before=cutoff) == 1
    assert [repo.get(x) is None for x in (old, exact, fresh, pending, dead)] == [True, False, False, False, False]
    assert repo.prune_sent(before=cutoff) == 0


def test_discard_pending_removes_only_what_still_waits_for_that_subject(tmp_path):
    repo = OutboxRepo(make_db(tmp_path))
    keys = ["reminder:12:0:telegram", "reminder:12:1:desktop", "reminder:120:0:telegram", "rule:r1:telegram", None]
    ids = {key: repo.enqueue(channel="telegram", payload={"n": str(key)}, dedup_key=key, now=NOW) for key in keys}
    repo.mark_sent(ids["reminder:12:1:desktop"], now=NOW)
    assert repo.discard_pending("reminder:12") == 1
    assert repo.get(ids["reminder:12:0:telegram"]) is None
    assert [repo.get(ids[key]) is not None for key in keys[1:]] == [True] * 4
    assert repo.discard_pending("reminder:12") == 0


def test_discard_pending_leaves_dead_letters_alone(tmp_path):
    repo = OutboxRepo(make_db(tmp_path))
    dead = repo.enqueue(channel="telegram", payload={}, dedup_key="reminder:3:0:telegram", now=NOW)
    repo.mark_dead(dead, attempts=1, error="x")
    assert repo.discard_pending("reminder:3") == 0 and repo.get(dead).status == "dead"


# --- ProcessedRepo ---------------------------------------------------------


def test_processed_ids_are_scoped_per_channel(tmp_path):
    repo = ProcessedRepo(make_db(tmp_path))
    assert repo.mark_once("telegram", "42", NOW) is True
    assert repo.mark_once("telegram", "42", NOW + SECOND) is False
    assert repo.mark_once("web", "42", NOW) is True
    assert repo.mark_once("telegram", "43", NOW) is True


def test_processed_prune_removes_only_rows_before_the_cutoff(tmp_path):
    repo = ProcessedRepo(make_db(tmp_path))
    before = NOW + 8 * DAY
    repo.mark_once("telegram", "old", NOW)
    repo.mark_once("telegram", "edge", before)
    repo.mark_once("telegram", "new", before + SECOND)
    assert repo.prune(before=before) == 1
    assert repo.mark_once("telegram", "old", NOW) is True      # forgotten, so accepted again
    assert repo.mark_once("telegram", "edge", NOW) is False    # exactly on the cutoff is kept
    assert repo.mark_once("telegram", "new", NOW) is False
    assert repo.prune(before=before) == 1      # "old" came back with its original timestamp
    assert repo.prune(before=before) == 0
