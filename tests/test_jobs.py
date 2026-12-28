"""Jobs (spec §5.5, stage 4): schedules, misfire policies, executor runs, manual starts."""

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import TZPATH

import pytest

from assistantd.audit import AuditLogger
from assistantd.channels.telegram_commands import TelegramCommandHandler
from assistantd.cli import main as cli_main
from assistantd.config.jobs import JobConfig
from assistantd.config.loader import ConfigError, ConfigLoader
from assistantd.executor.service import RunExecutor
from assistantd.jobs import schedule as job_schedule
from assistantd.jobs.schedule import job_timezone, next_after, prev_at_or_before
from assistantd.jobs.service import JobDisabledError, JobOverlapError, JobService
from assistantd.manual_run import ManualOutcome, ManualRunner
from assistantd.reminders import ReminderService
from assistantd.rpc import RpcDispatcher
from assistantd.api import Api
from assistantd.store.confirmations import ConfirmationRepo
from assistantd.store.db import Database
from assistantd.store.definitions import DefinitionStateRepo
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo
from assistantd.store.processed import ProcessedRepo
from assistantd.store.reminders import ReminderRepo
from assistantd.store.runs import RunRepo
from assistantd.timeutil import format_utc

T0 = datetime(2026, 12, 19, 9, 0, 0, tzinfo=timezone.utc)

POLICY = """scripts:
  backup:
    path: scripts/backup.sh
    timeout: 30s
telegram:
  allowed_user_ids: [1]
  manual:
    confirm: true
defaults:
  step_max_output_bytes: 65536
  job_misfire_grace: 2m
  job_max_catch_up: 10
"""

JOBS = """jobs:
  - id: hourly
    schedule: {every: 1h}
    misfire: run_once
    steps:
      - tool: notify
        args: {text: "hourly {event.job_id} {event.trigger}"}
  - id: nightly
    schedule: "0 3 * * *"
    timezone: Europe/Moscow
    timeout: 5s
    steps:
      - name: backup
        tool: run_script
        args: {name: backup}
      - name: done
        tool: notify
        args: {text: "код {steps.backup.exit_code}"}
  - id: offjob
    enabled: false
    schedule: {every: 1h}
    steps:
      - tool: notify
        args: {text: "off"}
"""


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, delta):
        self.now += delta


class FakeExecute:
    def __init__(self, outcome=None):
        self.calls = []
        self.outcome = outcome or ManualOutcome(exit_code=0, stdout="ok", stderr="")

    async def __call__(self, argv, *, timeout_seconds, max_output, grace_seconds, unit=None):
        self.calls.append(list(argv))
        return self.outcome


def build(tmp_path, *, policy=POLICY, jobs=JOBS, execute=None):
    config_dir = tmp_path / "cfg"
    (config_dir / "scripts").mkdir(parents=True, exist_ok=True)
    script = config_dir / "scripts" / "backup.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    os.chmod(script, 0o755)
    (config_dir / "policy.yaml").write_text(policy)
    (config_dir / "jobs.yaml").write_text(jobs)
    loader = ConfigLoader(config_dir)
    snapshot = loader.load_initial()
    db = Database(tmp_path / "state.db")
    db.open()
    apply_migrations(db.conn)
    clock = Clock()
    outbox = OutboxRepo(db)
    audit = AuditLogger(db, now_fn=clock)
    runs = RunRepo(db)
    definitions = DefinitionStateRepo(db)
    holder = {"snapshot": snapshot}
    executor = RunExecutor(
        db=db, snapshot_provider=lambda: holder["snapshot"], outbox=outbox, audit=audit,
        config_dir=config_dir, runs=runs, definitions=definitions,
        desktop_enabled=lambda: True, telegram_enabled=lambda: True,
        execute=execute or FakeExecute(), now=clock)
    jobs_svc = JobService(db=db, snapshot=snapshot, audit=audit, runs=runs, definitions=definitions,
                          on_run=executor.wake, now=clock)
    reminders = ReminderService(db=db, repo=ReminderRepo(db), outbox=outbox,
                                desktop_enabled=lambda: True, telegram_enabled=lambda: True, now=clock, audit=audit)
    return SimpleNamespace(config_dir=config_dir, loader=loader, snapshot=snapshot, holder=holder, db=db,
                           clock=clock, outbox=outbox, audit=audit, runs=runs, definitions=definitions,
                           executor=executor, jobs=jobs_svc, reminders=reminders)


def audits(s, action_like):
    return s.db.conn.execute(
        "SELECT action, result, detail FROM audit_log WHERE action LIKE ? ORDER BY id",
        (action_like,)).fetchall()


# --- configuration ------------------------------------------------------------


def test_jobs_yaml_loads_and_missing_file_is_empty(tmp_path):
    s = build(tmp_path)
    assert [job.id for job in s.snapshot.jobs] == ["hourly", "nightly", "offjob"]
    (s.config_dir / "jobs.yaml").unlink()
    snap = s.loader.reload()
    assert snap.jobs == ()


@pytest.mark.parametrize("jobs_yaml", [
    # six-field cron is not the five-field dialect of §5.5
    'jobs:\n  - id: aa\n    schedule: "0 0 3 * * *"\n    steps: [{tool: notify, args: {text: x}}]\n',
    # bogus cron field
    'jobs:\n  - id: aa\n    schedule: "99 3 * * *"\n    steps: [{tool: notify, args: {text: x}}]\n',
    # unknown timezone
    'jobs:\n  - id: aa\n    schedule: "0 3 * * *"\n    timezone: Mars/Olympus\n    steps: [{tool: notify, args: {text: x}}]\n',
    # duplicate step names would make {steps.*} ambiguous
    'jobs:\n  - id: aa\n    schedule: {every: 1h}\n    steps:\n      - {name: a, tool: notify, args: {text: x}}\n      - {name: a, tool: notify, args: {text: y}}\n',
    # unknown field is refused (extra=forbid)
    'jobs:\n  - id: aa\n    schedule: {every: 1h}\n    retries: 3\n    steps: [{tool: notify, args: {text: x}}]\n',
    # steps are required and bounded
    'jobs:\n  - id: aa\n    schedule: {every: 1h}\n    steps: []\n',
])
def test_invalid_jobs_yaml_is_refused(tmp_path, jobs_yaml):
    config_dir = tmp_path / "cfg"
    config_dir.mkdir(parents=True)
    (config_dir / "policy.yaml").write_text(POLICY)
    (config_dir / "jobs.yaml").write_text(jobs_yaml)
    with pytest.raises(ConfigError):
        ConfigLoader(config_dir).load_initial()


# --- schedule math --------------------------------------------------------------


def test_cron_uses_the_job_timezone():
    job = JobConfig.model_validate({
        "id": "nightly", "schedule": "0 3 * * *", "timezone": "Europe/Moscow",
        "steps": [{"tool": "notify", "args": {"text": "x"}}]})
    after = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
    assert next_after(job, after) == datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)
    assert prev_at_or_before(job, after) == datetime(2026, 12, 19, 0, 0, tzinfo=timezone.utc)
    # inclusive: the moment itself counts as "at or before"
    moment = datetime(2026, 12, 19, 0, 0, tzinfo=timezone.utc)
    assert prev_at_or_before(job, moment) == moment


def test_system_timezone_keeps_winter_and_summer_offsets(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Prague")
    job = JobConfig.model_validate({
        "id": "nightly", "schedule": "0 3 * * *", "timezone": "system",
        "steps": [{"tool": "notify", "args": {"text": "x"}}]})
    for month, hour in ((1, 2), (7, 1)):
        start = datetime(2026, month, 1, 0, tzinfo=timezone.utc)
        expected = start.replace(hour=hour)
        assert next_after(job, start) == expected
        assert prev_at_or_before(job, expected) == expected
        at = job.model_copy(update={"schedule": job_schedule.AtSchedule(at=f"2026-{month:02d}-01T03:00:00")})
        assert next_after(at, start) == expected


def test_system_timezone_reads_localtime_when_tz_is_unset(tmp_path, monkeypatch):
    monkeypatch.delenv("TZ", raising=False)
    source = next((Path(p) / "Europe/Prague" for p in TZPATH if (Path(p) / "Europe/Prague").is_file()), None)
    if source is None:
        pytest.skip("system IANA tzdata file not installed")
    localtime = tmp_path / "localtime"
    localtime.write_bytes(source.read_bytes())
    monkeypatch.setattr(job_schedule, "SYSTEM_ZONE_FILE", localtime)
    zone = job_timezone("system")
    assert datetime(2026, 1, 1, tzinfo=zone).utcoffset() == timedelta(hours=1)
    assert datetime(2026, 7, 1, tzinfo=zone).utcoffset() == timedelta(hours=2)


@pytest.mark.parametrize(("start", "expected"), [
    (datetime(2026, 3, 28, 8, tzinfo=timezone.utc), datetime(2026, 3, 29, 7, tzinfo=timezone.utc)),
    (datetime(2026, 10, 24, 7, tzinfo=timezone.utc), datetime(2026, 10, 25, 8, tzinfo=timezone.utc)),
])
def test_daily_cron_preserves_wall_clock_across_dst_transition(monkeypatch, start, expected):
    monkeypatch.setenv("TZ", "Europe/Prague")
    job = JobConfig.model_validate({
        "id": "morning", "schedule": "0 9 * * *",
        "steps": [{"tool": "notify", "args": {"text": "x"}}]})
    assert next_after(job, start) == expected
    assert prev_at_or_before(job, expected) == expected
    assert prev_at_or_before(job, expected - timedelta(microseconds=1)) == start


def test_cron_skips_nonexistent_minute_and_fires_repeated_minute_once(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Prague")
    job = JobConfig.model_validate({
        "id": "nightly", "schedule": "30 2 * * *",
        "steps": [{"tool": "notify", "args": {"text": "x"}}]})
    spring_start = datetime(2026, 3, 28, 1, 30, tzinfo=timezone.utc)
    assert next_after(job, spring_start) == datetime(2026, 3, 30, 0, 30, tzinfo=timezone.utc)
    autumn_start = datetime(2026, 10, 24, 0, 30, tzinfo=timezone.utc)
    first = datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc)
    assert next_after(job, autumn_start) == first
    assert next_after(job, first) == datetime(2026, 10, 26, 1, 30, tzinfo=timezone.utc)
    assert prev_at_or_before(job, datetime(2026, 10, 25, 1, 15, tzinfo=timezone.utc)) == first


def test_interval_and_at_schedules():
    every = JobConfig.model_validate({
        "id": "aa", "schedule": {"every": "24h"},
        "steps": [{"tool": "notify", "args": {"text": "x"}}]})
    assert next_after(every, T0, anchor_at=T0) == T0 + timedelta(hours=24)
    assert next_after(every, T0 + timedelta(hours=25), anchor_at=T0) == T0 + timedelta(hours=48)
    assert prev_at_or_before(every, T0 + timedelta(hours=25), anchor_at=T0) == T0 + timedelta(hours=24)

    at = JobConfig.model_validate({
        "id": "bb", "schedule": {"at": "2026-12-20T03:00:00"}, "timezone": "Europe/Moscow",
        "steps": [{"tool": "notify", "args": {"text": "x"}}]})
    moment = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)   # naive = job timezone
    assert next_after(at, T0) == moment
    assert next_after(at, moment) is None                        # spent: strictly-after semantics
    assert prev_at_or_before(at, moment) == moment


# --- firing and misfire policies --------------------------------------------------


async def test_interval_anchor_survives_reprepare(tmp_path):
    s = build(tmp_path)
    s.jobs.prepare(T0)
    view = s.jobs.get_view("hourly")
    assert view["anchor_at"] == format_utc(T0)
    assert view["next_scheduled_at"] == format_utc(T0 + timedelta(hours=1))
    # a restart keeps anchor and next moment, so missed firings are seen as missed
    s.jobs.prepare(T0 + timedelta(minutes=30))
    assert s.jobs.get_view("hourly")["anchor_at"] == format_utc(T0)
    assert s.jobs.get_view("hourly")["next_scheduled_at"] == format_utc(T0 + timedelta(hours=1))


async def test_scheduled_fire_queues_a_run(tmp_path):
    s = build(tmp_path)
    s.jobs.prepare(T0)
    s.clock.advance(timedelta(hours=1))
    await s.jobs.fire_due(s.clock.now)
    runs = s.runs.list(def_type="job", def_id="hourly")
    assert len(runs) == 1
    assert runs[0].trigger_type == "schedule"
    assert runs[0].params["event"]["scheduled_for"] == format_utc(T0 + timedelta(hours=1))
    assert runs[0].params["misfire"] is False
    assert s.jobs.get_view("hourly")["next_scheduled_at"] == format_utc(T0 + timedelta(hours=2))


async def test_misfire_run_once_after_downtime(tmp_path):
    s = build(tmp_path)
    s.jobs.prepare(T0)
    s.clock.advance(timedelta(hours=5, minutes=30))     # daemon was off for 5.5 h
    await s.jobs.fire_due(s.clock.now)
    runs = s.runs.list(def_type="job", def_id="hourly")
    assert len(runs) == 1                               # run_once: one catch-up at the last missed moment
    assert runs[0].params["event"]["scheduled_for"] == format_utc(T0 + timedelta(hours=5))
    assert runs[0].params["misfire"] is True
    assert [tuple(r) for r in audits(s, "job.misfire_run_once")]


@pytest.mark.parametrize("policy_name, expected", [("skip", 0), ("catch_up_all", 5), ("run_once", 1)])
async def test_misfire_policies(tmp_path, policy_name, expected):
    jobs_yaml = JOBS.replace("misfire: run_once", f"misfire: {policy_name}", 1)
    s = build(tmp_path, jobs=jobs_yaml)
    s.jobs.prepare(T0)
    s.clock.advance(timedelta(hours=5, minutes=30))
    await s.jobs.fire_due(s.clock.now)
    runs = s.runs.list(def_type="job", def_id="hourly")
    assert len(runs) == expected
    if policy_name == "catch_up_all":
        moments = sorted(r.params["event"]["scheduled_for"] for r in runs)
        assert moments == [format_utc(T0 + timedelta(hours=h)) for h in range(1, 6)]


async def test_lateness_inside_grace_is_not_a_misfire(tmp_path):
    s = build(tmp_path)
    s.jobs.prepare(T0)
    s.clock.advance(timedelta(hours=1, minutes=1))      # 60 s late < grace 2m
    await s.jobs.fire_due(s.clock.now)
    runs = s.runs.list(def_type="job", def_id="hourly")
    assert len(runs) == 1 and runs[0].params["misfire"] is False


async def test_overlap_is_skipped_with_audit(tmp_path):
    s = build(tmp_path)
    s.jobs.prepare(T0)
    active = s.runs.create(def_type="job", def_id="hourly", trigger_type="manual", created_at=T0)
    s.clock.advance(timedelta(hours=1))
    await s.jobs.fire_due(s.clock.now)
    assert [r.id for r in s.runs.list(def_type="job")] == [active]
    rows = audits(s, "job.overlap_skipped")
    assert len(rows) == 1 and "hourly" in rows[0][2] or "run" in rows[0][2]
    with pytest.raises(JobOverlapError):
        s.jobs.run_manually("hourly", actor="user", actor_id="user")


async def test_disabled_job_never_fires_and_refuses_manual_run(tmp_path):
    s = build(tmp_path)
    s.jobs.prepare(T0)
    s.clock.advance(timedelta(days=2))
    await s.jobs.fire_due(s.clock.now)
    assert s.runs.list(def_type="job", def_id="offjob") == []
    with pytest.raises(JobDisabledError):
        s.jobs.run_manually("offjob", actor="user", actor_id="user")


# --- executor -----------------------------------------------------------------------


async def test_executor_runs_a_job_chain_and_notifies(tmp_path):
    s = build(tmp_path)
    s.jobs.prepare(T0)
    run_id = s.jobs.run_manually("nightly", actor="user", actor_id="user")
    assert await s.executor.run_next() is True
    run = s.runs.get(run_id)
    assert run.status == "succeeded"
    steps = s.runs.steps(run_id)
    assert [step.status for step in steps] == ["succeeded", "succeeded"]
    # {steps.backup.exit_code} rendered from the previous step context
    messages = [m.payload["text"] for m in s.outbox.list()]
    assert "код 0" in messages
    state = s.definitions.get("job", "nightly")
    assert state.last_run_at == T0 and state.consecutive_failures == 0


async def test_failed_job_run_notifies_with_run_id_and_error(tmp_path):
    s = build(tmp_path, execute=FakeExecute(ManualOutcome(exit_code=3, stdout="", stderr="boom")))
    s.jobs.prepare(T0)
    run_id = s.jobs.run_manually("nightly", actor="user", actor_id="user")
    assert await s.executor.run_next() is True
    run = s.runs.get(run_id)
    assert run.status == "failed" and "exit" in (run.error or "")
    warnings = [m.payload["text"] for m in s.outbox.list()
                if m.channel == "telegram" and "завершился с ошибкой" in m.payload.get("text", "")]
    assert len(warnings) == 1 and run_id in warnings[0]
    assert s.definitions.get("job", "nightly").consecutive_failures == 1


async def test_job_has_no_breaker(tmp_path):
    s = build(tmp_path, execute=FakeExecute(ManualOutcome(exit_code=1)))
    s.jobs.prepare(T0)
    for _ in range(4):                                   # rule breaker would trip at 3 by default
        run_id = s.jobs.run_manually("nightly", actor="user", actor_id="user")
        assert await s.executor.run_next() is True
        assert s.runs.get(run_id).status == "failed"
    state = s.definitions.get("job", "nightly")
    assert state.consecutive_failures == 4 and state.disabled is False


async def test_dry_run_job_only_renders_steps(tmp_path):
    s = build(tmp_path, policy=POLICY.replace("job_max_catch_up: 10", "job_max_catch_up: 10\n  dry_run: true"))
    s.jobs.prepare(T0)
    run_id = s.jobs.run_manually("nightly", actor="user", actor_id="user")
    assert await s.executor.run_next() is True
    assert s.runs.get(run_id).status == "dry_run"
    assert s.executor._execute.calls == []


# --- Telegram manual run --------------------------------------------------------------


def telegram_build(tmp_path, *, confirm=True):
    s = build(tmp_path)
    runner = ManualRunner(config_dir=s.config_dir, policy_provider=lambda: s.snapshot.policy)
    handler = TelegramCommandHandler(
        db=s.db, reminders=s.reminders, outbox=s.outbox, processed=ProcessedRepo(s.db),
        allowed_user_ids={1}, status_provider=lambda: "STATUS", now=s.clock,
        confirmations=ConfirmationRepo(s.db),
        manual=runner, audit=s.audit, jobs=s.jobs)
    return s, handler


async def test_telegram_run_job_with_confirmation(tmp_path):
    s, handler = telegram_build(tmp_path, confirm=True)
    await handler.handle_update(update_id=1, user_id=1, chat_id=1, chat_type="private", text="/run nightly")
    assert s.runs.list(def_type="job") == []                       # nothing runs before the button
    messages = [m.payload for m in s.outbox.list() if m.channel == "telegram"]
    assert messages and "manual:approve:1" in messages[0]["inline_keyboard"][0][0]["callback_data"]
    ok = await handler.handle_update(update_id=2, user_id=1, chat_id=1, chat_type="private",
                                     callback_data="manual:approve:1")
    assert ok is True
    runs = s.runs.list(def_type="job", def_id="nightly")
    assert len(runs) == 1 and runs[0].trigger_type == "manual"
    actions = [r[0] for r in audits(s, "manual.run_job")]
    assert actions == ["manual.run_job", "manual.run_job"]         # requested (confirmation) + requested (run)
    assert await s.executor.run_next() is True                     # let the summary post finish quickly
    await handler.wait_background()
    texts = [m.payload["text"] for m in s.outbox.list()]
    assert any("Job «nightly» выполнен" in t for t in texts)


async def test_telegram_run_job_rejects_arguments(tmp_path):
    s, handler = telegram_build(tmp_path)
    await handler.handle_update(update_id=1, user_id=1, chat_id=1, chat_type="private",
                                text="/run nightly --fast")
    texts = [m.payload["text"] for m in s.outbox.list()]
    assert any("не принимает аргументы" in t for t in texts)
    assert s.runs.list(def_type="job") == []
    rows = audits(s, "manual.run_job")
    assert rows and rows[0][1] == "error"


async def test_telegram_script_has_priority_over_same_named_job(tmp_path):
    jobs_yaml = JOBS + """  - id: backup
    schedule: {every: 1h}
    steps:
      - tool: notify
        args: {text: "job backup"}
"""
    s = build(tmp_path, jobs=jobs_yaml)
    runner = ManualRunner(config_dir=s.config_dir, policy_provider=lambda: s.snapshot.policy)
    handler = TelegramCommandHandler(
        db=s.db, reminders=s.reminders, outbox=s.outbox, processed=ProcessedRepo(s.db),
        allowed_user_ids={1}, status_provider=lambda: "STATUS", now=s.clock,
        confirmations=ConfirmationRepo(s.db), manual=runner, audit=s.audit, jobs=s.jobs)
    await handler.handle_update(update_id=1, user_id=1, chat_id=1, chat_type="private", text="/run backup")
    conf = s.db.conn.execute("SELECT kind, def_id FROM pending_confirmations").fetchall()
    assert [(r[0], r[1]) for r in conf] == [("manual_run", "backup")]   # script wins over the job
    assert s.runs.list(def_type="job") == []


# --- API + CLI ---------------------------------------------------------------------


def api_build(tmp_path):
    s = build(tmp_path)
    s.jobs.prepare(T0)
    api = Api(version="0.1.0", started_at=T0, loader=s.loader, db=s.db, reminders=s.reminders,
              outbox=s.outbox, audit=s.audit, jobs=s.jobs, now=s.clock)
    dispatcher = RpcDispatcher()
    api.register(dispatcher)
    return s, dispatcher


async def call(dispatcher, method, params=None):
    import json as _json
    raw = _json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    return _json.loads(await dispatcher.handle_line(raw))


async def test_jobs_api_list_run_and_errors(tmp_path):
    s, d = api_build(tmp_path)
    listed = await call(d, "jobs.list")
    ids = [job["id"] for job in listed["result"]]
    assert ids == ["hourly", "nightly", "offjob"]
    hourly = next(job for job in listed["result"] if job["id"] == "hourly")
    assert hourly["next_scheduled_at"] == format_utc(T0 + timedelta(hours=1))

    started = await call(d, "jobs.run", {"id": "nightly"})
    assert started["result"]["ok"] is True and started["result"]["run_id"]
    run = s.runs.get(started["result"]["run_id"])
    assert run.trigger_type == "manual" and run.params["event"]["trigger"] == "manual"

    overlap = await call(d, "jobs.run", {"id": "nightly"})
    assert overlap["error"]["code"] == -32002
    missing = await call(d, "jobs.run", {"id": "nosuchjob"})
    assert missing["error"]["code"] == -32001
    disabled = await call(d, "jobs.run", {"id": "offjob"})
    assert disabled["error"]["code"] == -32002


async def test_outbox_and_audit_api(tmp_path):
    s, d = api_build(tmp_path)
    s.db.conn.execute(
        "INSERT INTO outbox (channel, payload_json, status, attempts, next_attempt_at, created_at) "
        "VALUES ('telegram', '{\"text\": \"hi\"}', 'dead', 10, ?, ?)", (format_utc(T0), format_utc(T0)))
    listed = await call(d, "outbox.list", {"status": "dead"})
    assert listed["result"][0]["status"] == "dead" and listed["result"][0]["attempts"] == 10
    retried = await call(d, "outbox.retry", {"id": listed["result"][0]["id"]})
    assert retried["result"]["status"] == "pending" and retried["result"]["attempts"] == 0

    s.audit.write(actor="job", actor_id="nightly", action="job.queued", target="nightly", result="ok")
    rows = (await call(d, "audit.list", {"action": "job.queued"}))["result"]
    assert len(rows) == 1 and rows[0]["actor"] == "job"
    searched = (await call(d, "audit.list", {"search": "nightly"}))["result"]
    assert searched and all("nightly" in str(r.values()) for r in searched)


async def test_config_get_apply_api(tmp_path):
    s, d = api_build(tmp_path)
    got = await call(d, "config.get")
    assert got["result"]["policy"]["scripts"]["backup"]["path"] == "scripts/backup.sh"
    assert got["result"]["hash"] == s.loader.snapshot.config_hash
    assert got["result"]["defaults"]["defaults"]["llm_confirm_mutating"] is True

    doc = s.loader.snapshot.policy.model_dump(mode="json")
    doc["defaults"]["job_max_catch_up"] = 3
    applied = await call(d, "config.apply", {"policy": doc})
    assert applied["result"]["ok"] is True and applied["result"]["hash"] != got["result"]["hash"]
    assert s.loader.snapshot.policy.defaults.job_max_catch_up == 3
    assert (s.config_dir / "policy.yaml").stat().st_mode & 0o777 == 0o600

    bad = await call(d, "config.apply", {"policy": {"defaults": {"job_max_catch_up": 0}}})
    assert bad["error"]["code"] == -32003
    assert s.loader.snapshot.policy.defaults.job_max_catch_up == 3     # last-known-good kept


async def test_system_methods_lists_new_methods(tmp_path):
    s, d = api_build(tmp_path)
    methods = (await call(d, "system.methods"))["result"]
    for expected in ("jobs.list", "jobs.run", "outbox.list", "outbox.retry", "audit.list",
                     "config.get", "config.apply", "llm.status", "llm.ask"):
        assert expected in methods


def test_cli_jobs_and_ask(capsys):
    calls = []

    class FakeClient:
        def call(self, method, params=None, **kw):
            calls.append((method, params or {}))
            if method == "jobs.list":
                return [{"id": "nightly", "enabled": True, "schedule": "0 3 * * *",
                         "next_scheduled_at": "2026-12-20T00:00:00.000Z", "running": False}]
            if method == "jobs.run":
                return {"ok": True, "job_id": params["id"], "run_id": "run-1"}
            if method == "llm.ask":
                return {"ok": True, "answer": "Напоминание создано", "pending_confirmation_id": None}
            raise AssertionError(method)

    assert cli_main(["jobs", "list"], client_factory=FakeClient) == 0
    assert "nightly" in capsys.readouterr().out
    assert cli_main(["jobs", "run", "nightly"], client_factory=FakeClient) == 0
    assert cli_main(["ask", "напомни", "через", "10", "минут", "чай"], client_factory=FakeClient) == 0
    assert ("jobs.run", {"id": "nightly"}) in calls
    ask_call = next(params for method, params in calls if method == "llm.ask")
    assert ask_call["text"] == "напомни через 10 минут чай"
