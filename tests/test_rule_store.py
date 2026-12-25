"""runs/run_steps/definition_state repositories and audit tail (spec §6.2, §8)."""

from datetime import datetime, timedelta, timezone

from assistantd.audit import AuditLogger
from assistantd.store.db import Database
from assistantd.store.definitions import (
    DISABLED_BY_FAILURES,
    DISABLED_MANUALLY,
    DefinitionStateRepo,
)
from assistantd.store.migrations import apply_migrations
from assistantd.store.runs import RunRepo
from assistantd.timeutil import format_utc

T0 = datetime(2026, 12, 25, 9, 0, 0, tzinfo=timezone.utc)


def opened(tmp_path):
    db = Database(tmp_path / "s.db")
    db.open()
    apply_migrations(db.conn)
    return db


def test_run_create_get_list_and_dedup(tmp_path):
    db = opened(tmp_path)
    runs = RunRepo(db)
    with db.transaction():
        first = runs.create(def_type="rule", def_id="disk", trigger_type="event", trigger_event_id=1,
                            dedup_key="rule:disk:1", status="queued", params={"event": {"value": 5}},
                            created_at=T0)
        second = runs.create(def_type="rule", def_id="other", trigger_type="event", trigger_event_id=2,
                             created_at=T0 + timedelta(seconds=1))
    assert first is not None and second is not None and first != second
    assert runs.find_by_dedup_key("rule:disk:1").id == first
    with db.transaction():
        duplicate = runs.create(def_type="rule", def_id="disk", trigger_type="event", trigger_event_id=1,
                                dedup_key="rule:disk:1", created_at=T0)
    assert duplicate is None
    no_key = runs.create(def_type="rule", def_id="disk", trigger_type="event", created_at=T0 + timedelta(seconds=2))
    assert no_key is not None
    run = runs.get(first)
    assert run.params == {"event": {"value": 5}} and run.status == "queued"
    assert run.created_at == T0 and run.started_at is None and run.finished_at is None
    assert run.to_dict()["created_at"] == format_utc(T0)
    assert [item.id for item in runs.list()] == [no_key, second, first]
    assert [item.id for item in runs.list(def_type="rule", def_id="disk")] == [no_key, first]
    assert [item.id for item in runs.list(limit=1)] == [no_key]
    assert runs.list(def_type="job") == []


def test_claim_next_is_fifo_and_finish_is_conditional(tmp_path):
    db = opened(tmp_path)
    runs = RunRepo(db)
    with db.transaction():
        first = runs.create(def_type="rule", def_id="a", trigger_type="event", created_at=T0)
        second = runs.create(def_type="rule", def_id="b", trigger_type="event", created_at=T0)
    with db.transaction():
        claimed = runs.claim_next(T0 + timedelta(seconds=1))
    assert claimed.id == first and claimed.status == "running"
    assert claimed.started_at == T0 + timedelta(seconds=1)
    assert runs.active_for("rule", "a").id == first
    assert runs.active_for("rule", "b").id == second
    with db.transaction():
        claimed2 = runs.claim_next(T0 + timedelta(seconds=2))
        assert claimed2.id == second
        assert runs.claim_next(T0 + timedelta(seconds=3)) is None
    with db.transaction():
        assert runs.finish(first, "succeeded", now=T0 + timedelta(seconds=4)) is True
    assert runs.finish(first, "failed", now=T0 + timedelta(seconds=5)) is False
    done = runs.get(first)
    assert done.status == "succeeded" and done.finished_at == T0 + timedelta(seconds=4)
    assert runs.active_for("rule", "a") is None
    assert runs.active_for("rule", "b").id == second


def test_finish_can_clear_started_at_for_dry_run_conversion(tmp_path):
    db = opened(tmp_path)
    runs = RunRepo(db)
    with db.transaction():
        regular = runs.create(def_type="rule", def_id="a", trigger_type="event", created_at=T0)
        converted = runs.create(def_type="rule", def_id="b", trigger_type="event", created_at=T0)
        runs.claim_next(T0 + timedelta(seconds=1))
        runs.claim_next(T0 + timedelta(seconds=1))
    with db.transaction():
        assert runs.finish(regular, "succeeded", now=T0 + timedelta(seconds=2)) is True
        assert runs.finish(converted, "dry_run", now=T0 + timedelta(seconds=2), clear_started=True) is True
    kept = runs.get(regular)
    cleared = runs.get(converted)
    assert kept.started_at == T0 + timedelta(seconds=1)
    assert cleared.status == "dry_run" and cleared.started_at is None
    assert cleared.finished_at == T0 + timedelta(seconds=2)


def test_count_started_since_ignores_unstarted_dry_and_cancelled(tmp_path):
    db = opened(tmp_path)
    runs = RunRepo(db)
    with db.transaction():
        runs.create(def_type="rule", def_id="a", trigger_type="event", created_at=T0,
                    status="succeeded", started_at=T0 + timedelta(minutes=1))
        runs.create(def_type="rule", def_id="a", trigger_type="event", created_at=T0,
                    status="failed", started_at=T0 + timedelta(minutes=2))
        runs.create(def_type="rule", def_id="a", trigger_type="event", created_at=T0,
                    status="queued")                                    # never started
        runs.create(def_type="rule", def_id="a", trigger_type="event", created_at=T0,
                    status="dry_run", started_at=T0 + timedelta(minutes=3))
        runs.create(def_type="rule", def_id="a", trigger_type="event", created_at=T0,
                    status="cancelled", started_at=T0 + timedelta(minutes=4))
        runs.create(def_type="rule", def_id="b", trigger_type="event", created_at=T0,
                    status="succeeded", started_at=T0 + timedelta(minutes=5))
    assert runs.count_started_since("rule", "a", T0) == 2
    assert runs.count_started_since("rule", "a", T0 + timedelta(minutes=2)) == 1
    assert runs.count_started_since("rule", "a", T0 + timedelta(minutes=10)) == 0
    assert runs.count_started_since("rule", "b", T0) == 1


def test_steps_start_finish_insert_and_order(tmp_path):
    db = opened(tmp_path)
    runs = RunRepo(db)
    run_id = runs.create(def_type="rule", def_id="a", trigger_type="event", created_at=T0)
    with db.transaction():
        runs.claim_next(T0)
        first = runs.start_step(run_id=run_id, step_index=0, name="one", tool="notify",
                                args={"text": "hi"}, now=T0 + timedelta(seconds=1))
        second = runs.start_step(run_id=run_id, step_index=1, name="two", tool="run_script",
                                 args={"name": "x"}, now=T0 + timedelta(seconds=2))
    running_steps = runs.steps(run_id)
    assert [step.id for step in running_steps] == [first, second]
    assert running_steps[0].status == "failed" and running_steps[0].finished_at is None
    assert running_steps[0].args == {"text": "hi"}
    with db.transaction():
        runs.finish_step(first, status="succeeded", now=T0 + timedelta(seconds=2), duration_ms=12)
        runs.finish_step(second, status="failed", now=T0 + timedelta(seconds=3), exit_code=2,
                         stdout_tail="out", stderr_tail="err", error="exit 2", duration_ms=50)
        runs.insert_step(run_id=run_id, step_index=2, name="three", tool="notify", args=None,
                         status="skipped", now=T0 + timedelta(seconds=3))
    steps = runs.steps(run_id)
    assert [step.status for step in steps] == ["succeeded", "failed", "skipped"]
    assert steps[0].exit_code is None and steps[0].duration_ms == 12
    assert steps[1].exit_code == 2 and steps[1].stdout_tail == "out" and steps[1].stderr_tail == "err"
    assert steps[1].error == "exit 2" and steps[1].finished_at == T0 + timedelta(seconds=3)
    assert steps[2].args is None and steps[2].started_at is None and steps[2].finished_at is not None
    data = steps[1].to_dict()
    assert data["id"] == second and data["args"] == {"name": "x"} and data["status"] == "failed"
    assert data["stdout_tail"] == "out" and data["duration_ms"] == 50


def test_claiming_does_not_touch_a_run_already_running(tmp_path):
    db = opened(tmp_path)
    runs = RunRepo(db)
    run_id = runs.create(def_type="rule", def_id="a", trigger_type="event", created_at=T0)
    with db.transaction():
        assert runs.claim_next(T0).id == run_id
    with db.transaction():
        assert runs.claim_next(T0) is None
    assert runs.get(run_id).status == "running"


def test_definition_breaker_counters_and_reset(tmp_path):
    db = opened(tmp_path)
    defs = DefinitionStateRepo(db)
    assert defs.get("rule", "a") is None
    with db.transaction():
        defs.record_success("rule", "a", now=T0)
    state = defs.get("rule", "a")
    assert state.disabled is False and state.consecutive_failures == 0 and state.last_run_at == T0
    with db.transaction():
        assert defs.record_failure("rule", "a", now=T0 + timedelta(seconds=1), max_failures=3) is False
        assert defs.record_failure("rule", "a", now=T0 + timedelta(seconds=2), max_failures=3) is False
    state = defs.get("rule", "a")
    assert state.consecutive_failures == 2 and state.disabled is False
    with db.transaction():
        assert defs.record_failure("rule", "a", now=T0 + timedelta(seconds=3), max_failures=3) is True
        assert defs.record_failure("rule", "a", now=T0 + timedelta(seconds=4), max_failures=3) is False
    state = defs.get("rule", "a")
    assert state.disabled is True and state.disabled_reason == DISABLED_BY_FAILURES
    assert state.consecutive_failures == 4 and state.last_run_at == T0 + timedelta(seconds=4)
    with db.transaction():
        defs.record_success("rule", "a", now=T0 + timedelta(seconds=5))
    state = defs.get("rule", "a")
    assert state.consecutive_failures == 0 and state.disabled is True     # success does not re-enable
    with db.transaction():
        defs.reset("rule", "a")
    state = defs.get("rule", "a")
    assert state.disabled is False and state.disabled_reason is None and state.consecutive_failures == 0
    with db.transaction():
        defs.record_failure("rule", "b", now=T0, max_failures=1)
    assert defs.get("rule", "b").consecutive_failures == 1
    with db.transaction():
        defs.reset("rule", "b")
    state = defs.get("rule", "b")
    assert state.disabled is False and state.consecutive_failures == 0
    with db.transaction():
        defs.disable("rule", "a")
    state = defs.get("rule", "a")
    assert state.disabled is True and state.disabled_reason == DISABLED_MANUALLY


def test_audit_tail_returns_newest_rows_with_parsed_redacted_args(tmp_path):
    db = opened(tmp_path)
    audit = AuditLogger(db, now_fn=lambda: T0)
    audit.write(actor="rule", actor_id="r1", action="rule.notify", target="notify-start",
                args={"text": "x", "token": "secret"}, result="ok", detail="queued", run_id="run-1")
    audit.write(actor="user", actor_id="user", action="rule.enable", target="r1", result="ok")
    rows = audit.tail(10)
    assert [row["action"] for row in rows] == ["rule.enable", "rule.notify"]
    assert rows[0]["args"] == {} and rows[0]["actor_id"] == "user"
    assert rows[1]["ts"] == format_utc(T0) and rows[1]["run_id"] == "run-1"
    assert rows[1]["args"] == {"text": "x", "token": "***"}
    assert rows[1]["detail"] == "queued" and rows[1]["result"] == "ok"
    assert len(audit.tail(1)) == 1
