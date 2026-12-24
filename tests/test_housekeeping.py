"""Retention housekeeping (plan Task 13): the plan's test verbatim, then the failure modes of retention."""

from datetime import datetime, timedelta, timezone

import pytest

from assistantd.config.models import RetentionConfig
from assistantd.housekeeping import Housekeeping
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo
from assistantd.store.processed import ProcessedRepo
from assistantd.timeutil import format_utc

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


# --- own tests -------------------------------------------------------------


def built(tmp_path, *, clock=None, **retention):
    db = Database(tmp_path / "s.db")
    db.open()
    apply_migrations(db.conn)
    outbox, processed = OutboxRepo(db), ProcessedRepo(db)
    options = {"now": clock} if clock is not None else {}
    hk = Housekeeping(db=db, outbox=outbox, processed=processed, retention=RetentionConfig(**retention), **options)
    return db, outbox, processed, hk


def count(db, table):
    return db.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def an_event(db, ts):
    db.conn.execute("INSERT INTO events (ts, type, payload_json) VALUES (?, 'x', '{}')", (format_utc(ts),))


def an_audit_row(db, ts):
    db.conn.execute("INSERT INTO audit_log (ts, actor, action, result) VALUES (?, 'system', 'x', 'ok')",
                    (format_utc(ts),))


def a_run(db, run_id, status, finished_at):
    db.conn.execute(
        "INSERT INTO runs (id, def_type, def_id, trigger_type, status, finished_at, created_at) "
        "VALUES (?, 'job', 'j', 'manual', ?, ?, ?)",
        (run_id, status, None if finished_at is None else format_utc(finished_at), format_utc(T0 - timedelta(days=400))))


def a_step(db, run_id, index, finished_at):
    db.conn.execute(
        "INSERT INTO run_steps (run_id, step_index, name, tool, status, finished_at) VALUES (?, ?, 's', 't', 'succeeded', ?)",
        (run_id, index, None if finished_at is None else format_utc(finished_at)))


def test_events_and_audit_are_deleted_past_their_cutoff_only(tmp_path):
    db, outbox, processed, hk = built(tmp_path)                 # defaults: events 30 days, audit 180
    an_event(db, T0 - timedelta(days=31)); an_event(db, T0 - timedelta(days=30)); an_event(db, T0)
    an_audit_row(db, T0 - timedelta(days=181)); an_audit_row(db, T0 - timedelta(days=180)); an_audit_row(db, T0)
    res = hk.run_once(T0)
    assert res["events"] == 1 and res["audit"] == 1
    assert count(db, "events") == 2 and count(db, "audit_log") == 2


def test_finished_runs_and_their_steps_are_deleted_but_unfinished_ones_stay(tmp_path):
    db, outbox, processed, hk = built(tmp_path)                 # runs 90 days
    a_run(db, "old-done", "succeeded", T0 - timedelta(days=91))
    a_step(db, "old-done", 0, T0 - timedelta(days=91)); a_step(db, "old-done", 1, T0 - timedelta(days=91))
    a_run(db, "edge-done", "failed", T0 - timedelta(days=90)); a_step(db, "edge-done", 0, T0 - timedelta(days=90))
    a_run(db, "old-unfinished", "interrupted", None); a_step(db, "old-unfinished", 0, None)
    a_run(db, "fresh-done", "succeeded", T0 - timedelta(days=5)); a_step(db, "fresh-done", 0, T0 - timedelta(days=5))
    res = hk.run_once(T0)
    assert res["runs"] == 1 and res["run_steps"] == 2
    assert [row[0] for row in db.conn.execute("SELECT id FROM runs ORDER BY id")] == [
        "edge-done", "fresh-done", "old-unfinished"]
    assert sorted(row[0] for row in db.conn.execute("SELECT run_id FROM run_steps")) == [
        "edge-done", "fresh-done", "old-unfinished"]


def test_outbox_sent_and_processed_are_pruned_while_dead_and_pending_stay(tmp_path):
    db, outbox, processed, hk = built(tmp_path)                 # outbox sent 7 days, processed 7
    old, edge, fresh = T0 - timedelta(days=8), T0 - timedelta(days=7), T0
    sent_old = outbox.enqueue(channel="desktop", payload={"text": "a"}, now=old)
    outbox.mark_sent(sent_old, now=old)
    sent_edge = outbox.enqueue(channel="desktop", payload={"text": "b"}, now=edge)
    outbox.mark_sent(sent_edge, now=edge)
    sent_new = outbox.enqueue(channel="desktop", payload={"text": "c"}, now=fresh)
    outbox.mark_sent(sent_new, now=fresh)
    dead_old = outbox.enqueue(channel="telegram", payload={"text": "d"}, now=old)
    outbox.mark_dead(dead_old, attempts=10, error="x")
    pending_old = outbox.enqueue(channel="telegram", payload={"text": "e"}, now=old)
    processed.mark_once("telegram", "1", old)
    processed.mark_once("telegram", "2", edge)
    processed.mark_once("telegram", "3", fresh)
    res = hk.run_once(T0)
    assert res["outbox_sent"] == 1 and res["processed_messages"] == 1
    assert outbox.get(sent_old) is None and outbox.get(sent_edge) is not None and outbox.get(sent_new) is not None
    assert outbox.get(dead_old) is not None and outbox.get(pending_old) is not None
    assert count(db, "processed_messages") == 2


def test_the_result_names_exactly_the_six_parts_and_an_empty_run_counts_zeros(tmp_path):
    db, outbox, processed, hk = built(tmp_path)
    res = hk.run_once(T0)
    assert res == {"events": 0, "runs": 0, "run_steps": 0, "audit": 0, "outbox_sent": 0, "processed_messages": 0, "pending_confirmations": 0}
    an_event(db, T0 - timedelta(days=40))
    hk.run_once(T0)
    assert hk.run_once(T0)["events"] == 0                        # the second run finds nothing left


def test_without_a_moment_the_clock_of_the_daemon_decides(tmp_path):
    later = T0 + timedelta(days=365 * 5)                       # far from the real clock: the two are told apart
    db, outbox, processed, hk = built(tmp_path, clock=lambda: later)
    an_event(db, later - timedelta(days=31))                   # old by the daemon clock, in the future by the real one
    assert hk.run_once()["events"] == 1


def test_the_retention_settings_are_honoured(tmp_path):
    db, outbox, processed, hk = built(tmp_path, events_days=1, audit_days=2, runs_days=3, outbox_sent_days=2,
                                      processed_messages_days=1)
    an_event(db, T0 - timedelta(hours=25)); an_event(db, T0 - timedelta(hours=23))
    an_audit_row(db, T0 - timedelta(days=3)); an_audit_row(db, T0 - timedelta(days=1))
    a_run(db, "three-days", "succeeded", T0 - timedelta(days=4))
    a_run(db, "two-days", "succeeded", T0 - timedelta(days=2))
    sent_old = outbox.enqueue(channel="desktop", payload={"text": "a"}, now=T0 - timedelta(days=3))
    outbox.mark_sent(sent_old, now=T0 - timedelta(days=3))
    sent_kept = outbox.enqueue(channel="desktop", payload={"text": "b"}, now=T0 - timedelta(days=1))
    outbox.mark_sent(sent_kept, now=T0 - timedelta(days=1))
    processed.mark_once("telegram", "1", T0 - timedelta(days=2))
    res = hk.run_once(T0)
    assert res == {"events": 1, "runs": 1, "run_steps": 0, "audit": 1, "outbox_sent": 1, "processed_messages": 1, "pending_confirmations": 0}
    assert outbox.get(sent_kept) is not None                         # 1 day old: outbox sent keeps 2 days


def test_a_failure_in_the_middle_leaves_everything_as_it_was(tmp_path):
    db, outbox, processed, hk = built(tmp_path)
    an_event(db, T0 - timedelta(days=40))

    class Broken:
        def prune_sent(self, *, before):
            raise RuntimeError("disk full")

    broken = Housekeeping(db=db, outbox=Broken(), processed=processed, retention=RetentionConfig())
    with pytest.raises(RuntimeError):
        broken.run_once(T0)
    assert count(db, "events") == 1


def test_a_naive_moment_is_refused_and_nothing_is_deleted(tmp_path):
    db, outbox, processed, hk = built(tmp_path)
    an_event(db, T0 - timedelta(days=40))
    with pytest.raises(ValueError):
        hk.run_once(datetime(2026, 12, 19, 9, 0))
    assert count(db, "events") == 1


def test_resolved_confirmations_are_pruned_by_runs_days_while_pending_and_unfinished_stay(tmp_path):
    from assistantd.store.confirmations import ConfirmationRepo
    db, outbox, processed, hk = built(tmp_path, events_days=1, audit_days=2, runs_days=3, outbox_sent_days=2,
                                      processed_messages_days=1)
    repo = ConfirmationRepo(db)
    now = T0

    def row(kind, expires, created):
        return repo.create(kind=kind, def_type="manual", def_id="backup",
                           payload={"script": "backup", "args": [], "chat_id": 1}, channel="telegram",
                           user_id=1, created_at=created, expires_at=expires)

    old_resolved = row("manual_run", now + timedelta(minutes=10), T0 - timedelta(days=10))
    repo.claim(old_resolved, "denied", now=T0 - timedelta(days=10))
    old_approved = row("manual_run", now + timedelta(minutes=10), T0 - timedelta(days=10))
    repo.claim(old_approved, "approved", now=T0 - timedelta(days=10))
    repo.finish(old_approved, now=T0 - timedelta(days=10))
    old_unfinished = row("manual_run", now + timedelta(minutes=10), T0 - timedelta(days=10))
    repo.claim(old_unfinished, "approved", now=T0 - timedelta(days=10))
    old_pending = row("manual_run", now - timedelta(seconds=1), T0 - timedelta(days=10))
    recent_resolved = row("manual_run", now + timedelta(minutes=10), T0 - timedelta(hours=1))
    repo.claim(recent_resolved, "denied", now=T0 - timedelta(hours=1))

    res = hk.run_once(T0)
    assert res["pending_confirmations"] == 2            # old denied + old finished approved
    left = db.conn.execute("SELECT id FROM pending_confirmations ORDER BY id").fetchall()
    assert [r[0] for r in left] == [old_unfinished, old_pending, recent_resolved]
