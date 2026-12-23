"""pending_confirmations repo (spec §6.2-6.3, §10.2): conditional transitions and recovery queries."""

from datetime import datetime, timedelta, timezone

import pytest

from assistantd.store.confirmations import (
    APPROVED,
    DENIED,
    EXPIRED,
    PENDING,
    ConfirmationRepo,
)
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations

T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
FUTURE = T0 + timedelta(minutes=10)
PAST = T0 - timedelta(seconds=1)


def built(tmp_path):
    db = Database(tmp_path / "s.db")
    db.open()
    apply_migrations(db.conn)
    return ConfirmationRepo(db), db


def make(repo, *, kind="manual_run", def_id="backup", payload=None, user_id=1, expires_at=FUTURE):
    return repo.create(
        kind=kind, def_type="manual", def_id=def_id,
        payload=payload if payload is not None else {"script": def_id, "args": [], "chat_id": 1},
        channel="telegram", user_id=user_id, created_at=T0, expires_at=expires_at)


def test_create_and_get_roundtrip(tmp_path):
    repo, _ = built(tmp_path)
    cid = make(repo, payload={"script": "backup", "args": ["--fast"], "chat_id": 7})
    row = repo.get(cid)
    assert (row.id, row.kind, row.def_type, row.def_id, row.channel, row.user_id) == (
        cid, "manual_run", "manual", "backup", "telegram", 1)
    assert row.payload == {"script": "backup", "args": ["--fast"], "chat_id": 7}
    assert (row.created_at, row.expires_at, row.status, row.resolved_at) == (T0, FUTURE, PENDING, None)
    assert repo.get(999) is None


def test_claim_approve_wins_once_and_leaves_resolved_at_open(tmp_path):
    repo, _ = built(tmp_path)
    cid = make(repo)
    assert repo.claim(cid, APPROVED, now=T0) is True
    assert repo.claim(cid, APPROVED, now=T0) is False
    assert repo.claim(cid, DENIED, now=T0) is False
    row = repo.get(cid)
    assert (row.status, row.resolved_at) == (APPROVED, None)
    assert repo.finish(cid, now=T0) is True
    assert repo.finish(cid, now=T0) is False
    assert repo.get(cid).resolved_at == T0


def test_claim_deny_sets_resolved_at_and_refuses_overdue(tmp_path):
    repo, _ = built(tmp_path)
    cid = make(repo)
    assert repo.claim(cid, DENIED, now=T0) is True
    row = repo.get(cid)
    assert (row.status, row.resolved_at) == (DENIED, T0)
    assert repo.claim(cid, APPROVED, now=T0) is False

    overdue = make(repo)
    assert repo.claim(overdue, APPROVED, now=FUTURE) is False
    assert repo.get(overdue).status == PENDING
    assert repo.claim(overdue, DENIED, now=FUTURE) is False
    with pytest.raises(ValueError):
        repo.claim(overdue, EXPIRED, now=T0)


def test_mark_expired_only_for_overdue_rows(tmp_path):
    repo, _ = built(tmp_path)
    pending = make(repo)
    assert repo.mark_expired(pending, now=T0) is False          # not overdue yet
    assert repo.mark_expired(pending, now=FUTURE) is True
    row = repo.get(pending)
    assert (row.status, row.resolved_at) == (EXPIRED, FUTURE)
    assert repo.mark_expired(pending, now=FUTURE) is False


def test_reject_approved_and_mark_interrupted_need_an_unfinished_approved_row(tmp_path):
    repo, _ = built(tmp_path)
    pending = make(repo)
    assert repo.reject_approved(pending, now=T0) is False
    assert repo.mark_interrupted(pending, now=T0) is False

    rejected = make(repo)
    repo.claim(rejected, APPROVED, now=T0)
    assert repo.reject_approved(rejected, now=T0) is True
    row = repo.get(rejected)
    assert (row.status, row.resolved_at) == (DENIED, T0)
    assert repo.reject_approved(rejected, now=T0) is False

    interrupted = make(repo)
    repo.claim(interrupted, APPROVED, now=T0)
    assert repo.mark_interrupted(interrupted, now=T0) is True
    row = repo.get(interrupted)
    assert (row.status, row.resolved_at) == (EXPIRED, T0)
    assert repo.mark_interrupted(interrupted, now=T0) is False

    finished = make(repo)
    repo.claim(finished, APPROVED, now=T0)
    repo.finish(finished, now=T0)
    assert repo.reject_approved(finished, now=T0) is False
    assert repo.mark_interrupted(finished, now=T0) is False


def test_overdue_pending_and_unfinished_approved_lists(tmp_path):
    repo, _ = built(tmp_path)
    overdue = make(repo, expires_at=PAST)
    future = make(repo)
    claimed = make(repo)
    repo.claim(claimed, APPROVED, now=T0)
    done = make(repo)
    repo.claim(done, APPROVED, now=T0)
    repo.finish(done, now=T0)
    denied = make(repo)
    repo.claim(denied, DENIED, now=T0)

    assert [row.id for row in repo.overdue_pending(now=T0)] == [overdue]
    assert [row.id for row in repo.unfinished_approved()] == [claimed]
    assert future != overdue and denied


def test_count_pending_for_user_and_prune_resolved(tmp_path):
    repo, _ = built(tmp_path)
    a = make(repo, user_id=1)
    b = make(repo, user_id=1)
    make(repo, user_id=2)
    assert repo.count_pending_for_user(1) == 2
    assert repo.count_pending_for_user(2) == 1
    repo.claim(a, DENIED, now=T0)
    assert repo.count_pending_for_user(1) == 1

    old = T0 + timedelta(days=100)
    c = make(repo)
    repo.claim(c, APPROVED, now=T0)          # approved with NULL resolved_at: never pruned
    d = make(repo)
    repo.claim(d, APPROVED, now=T0)
    repo.finish(d, now=T0)
    # свежие завершённые не трогаются, пока не старше cutoff
    assert repo.prune_resolved(before=T0 - timedelta(days=1)) == 0
    assert repo.get(d) is not None
    assert repo.prune_resolved(before=old) == 2   # a (denied) and d (approved, resolved)
    assert repo.get(b) is not None and repo.get(c) is not None and repo.get(d) is None


def test_manual_queries_ignore_other_confirmation_kinds(tmp_path):
    repo, _ = built(tmp_path)
    make(repo, kind="confirm", def_id="r1", expires_at=PAST)
    rule_approved = make(repo, kind="confirm", def_id="r1", expires_at=FUTURE)
    repo.claim(rule_approved, APPROVED, now=T0)
    manual_pending = make(repo, kind="manual_run", expires_at=PAST)
    manual_approved = make(repo, kind="manual_run")
    repo.claim(manual_approved, APPROVED, now=T0)
    assert [row.id for row in repo.overdue_pending(now=T0)] == [manual_pending]
    assert [row.id for row in repo.unfinished_approved()] == [manual_approved]
    assert repo.count_pending_for_user(1) == 1
