"""Run executor (spec §8.2, §8.3): chain execution, tools, timeouts, pool, breaker and audit."""

import asyncio
import dataclasses
import json
import os
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from assistantd.audit import AuditLogger
from assistantd.bus import Event
from assistantd.config.loader import ConfigLoader
from assistantd.executor import service as executor_service
from assistantd.executor.service import RunExecutor
from assistantd.manual_run import ManualOutcome
from assistantd.rules.engine import RuleEngine
from assistantd.store.confirmations import ConfirmationRepo
from assistantd.store.db import Database
from assistantd.store.definitions import DefinitionStateRepo
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo
from assistantd.store.runs import RunRepo
from assistantd.timeutil import format_utc

T0 = datetime(2026, 12, 25, 9, 0, 0, tzinfo=timezone.utc)
EVENT = {
    "monitor_id": "disk-root", "previous_state": "ok", "state": "crit", "value": 96.0,
    "summary": "disk full", "details": {"path": "/"}, "ts": format_utc(T0),
}
POLICY = """scripts:
  cleanup:
    path: scripts/cleanup.sh
    timeout: 30s
    sandbox:
      read_write_paths: ["/tmp"]
      memory_max: 256M
      cpu_quota: "50%"
systemctl:
  - {unit: nginx.service, actions: [restart], scope: system, sudo: true}
  - {unit: backup.service, actions: [restart], scope: user, sudo: false}
defaults:
  systemctl_timeout: 10s
  step_max_output_bytes: 65536
"""


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


class FakeExecute:
    def __init__(self):
        self.calls = []
        self.handler = None
        self.cancelled = False

    async def __call__(self, argv, *, timeout_seconds, max_output, grace_seconds, unit=None):
        self.calls.append({"argv": list(argv), "timeout_seconds": timeout_seconds,
                           "max_output": max_output, "grace_seconds": grace_seconds, "unit": unit})
        if self.handler is not None:
            return await self.handler(argv, timeout_seconds=timeout_seconds, max_output=max_output,
                                      grace_seconds=grace_seconds, unit=unit)
        return ManualOutcome(exit_code=0, stdout="out", stderr="err")


def build(tmp_path, rules_yaml, *, desktop=True, telegram=True, executor_execute=None):
    config_dir = tmp_path / "cfg"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "scripts").mkdir(exist_ok=True)
    script = config_dir / "scripts" / "cleanup.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    os.chmod(script, 0o755)
    (config_dir / "policy.yaml").write_text(POLICY)
    (config_dir / "rules.yaml").write_text(rules_yaml)
    loader = ConfigLoader(config_dir)
    snapshot = loader.load_initial()
    db = Database(tmp_path / "state.db")
    db.open()
    apply_migrations(db.conn)
    clock = Clock()
    outbox = OutboxRepo(db)
    audit = AuditLogger(db, now_fn=clock)
    confirmations = ConfirmationRepo(db)
    runs = RunRepo(db)
    definitions = DefinitionStateRepo(db)
    flags = {"desktop": desktop, "telegram": telegram}
    holder = {"snapshot": snapshot}
    wakes = {"outbox": 0, "run": 0}
    execute = executor_execute if executor_execute is not None else FakeExecute()

    def on_outbox():
        wakes["outbox"] += 1

    def on_run():
        wakes["run"] += 1
        executor.wake()

    executor = RunExecutor(
        db=db, snapshot_provider=lambda: holder["snapshot"], outbox=outbox, audit=audit,
        config_dir=config_dir, runs=runs, definitions=definitions,
        desktop_enabled=lambda: flags["desktop"], telegram_enabled=lambda: flags["telegram"],
        on_outbox=on_outbox, execute=execute, now=clock)
    engine = RuleEngine(
        db=db, snapshot=snapshot, outbox=outbox, audit=audit, confirmations=confirmations, runs=runs,
        definitions=definitions, desktop_enabled=lambda: flags["desktop"],
        telegram_enabled=lambda: flags["telegram"], on_outbox=on_outbox, on_run=on_run, now=clock)
    return SimpleNamespace(
        config_dir=config_dir, loader=loader, holder=holder, db=db, clock=clock, outbox=outbox,
        audit=audit, confirmations=confirmations, runs=runs, definitions=definitions, flags=flags,
        wakes=wakes, execute=execute, executor=executor, engine=engine)


def event(event_id=1, payload=None):
    data = dict(EVENT)
    if payload:
        data.update(payload)
    return Event(id=event_id, type="monitor.state_changed", ts=T0, payload=data)


def audit_rows(s):
    return [(row["action"], row["actor"], row["actor_id"], row["target"], row["result"], row["detail"],
             row["run_id"])
            for row in s.db.conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()]


def outbox_rows(s):
    rows = s.db.conn.execute("SELECT channel, payload_json, status FROM outbox ORDER BY id").fetchall()
    return [(row["channel"], json.loads(row["payload_json"]), row["status"]) for row in rows]


THREE_TOOLS = """rules:
  - id: disk-cleanup
    when:
      event: monitor.state_changed
      match: {monitor_id: disk-root, state: crit}
    steps:
      - name: notify-start
        tool: notify
        args:
          severity: warning
          channels: [telegram, desktop]
          text: "Диск {event.value}% — {definition.id}"
      - name: cleanup
        tool: run_script
        args: {name: cleanup, args: ["{event.value}"], timeout: 20s}
      - name: restart
        tool: systemctl
        args: {unit: nginx.service, action: restart}
      - name: notify-done
        tool: notify
        args: {text: "код {steps.cleanup.exit_code}, {steps.restart.status}"}
"""


async def test_run_executes_all_tools_and_records_steps_audit_and_outbox(tmp_path):
    s = build(tmp_path, THREE_TOOLS)
    outcomes = [
        ManualOutcome(exit_code=0, stdout="cleaned\n", stderr=""),
        ManualOutcome(exit_code=0, stdout="restarted\n", stderr=""),
    ]

    async def handler(argv, **kwargs):
        return outcomes.pop(0)

    s.execute.handler = handler
    s.engine.handle_event(event(1))
    assert s.wakes["run"] == 1
    assert await s.executor.run_next() is True

    run = s.runs.list()[0]
    assert run.status == "succeeded" and run.error is None
    assert run.started_at is not None and run.finished_at is not None
    steps = s.runs.steps(run.id)
    assert [step.name for step in steps] == ["notify-start", "cleanup", "restart", "notify-done"]
    assert [step.status for step in steps] == ["succeeded"] * 4
    assert [step.tool for step in steps] == ["notify", "run_script", "systemctl", "notify"]
    assert steps[0].args == {"text": "Диск 96.0% — disk-cleanup", "severity": "warning",
                             "channels": ["telegram", "desktop"]}
    assert steps[0].exit_code is None
    assert steps[1].args == {"name": "cleanup", "args": ["96.0"], "timeout": "20s"}
    assert steps[1].exit_code == 0 and steps[1].stdout_tail == "cleaned\n"
    assert steps[2].args == {"unit": "nginx.service", "action": "restart", "scope": "system"}
    assert steps[2].stdout_tail == "restarted\n"
    assert steps[3].args["text"] == "код 0, succeeded"
    assert all(step.duration_ms is not None for step in steps)

    assert len(s.execute.calls) == 2
    script_call, systemctl_call = s.execute.calls
    argv = script_call["argv"]
    assert argv[0] == "systemd-run" and argv[1:6] == ["--user", "--quiet", "--pipe", "--wait", "--collect"]
    assert argv[6].startswith("--unit=assistantd-rule-")
    assert script_call["unit"] == argv[6].split("=", 1)[1]
    props = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-p"]
    assert props == ["NoNewPrivileges=yes", "PrivateTmp=yes", "RuntimeMaxSec=20s", "ProtectSystem=strict",
                     "ReadWritePaths=/tmp", "MemoryMax=256M", "CPUQuota=50%"]
    assert f"--working-directory={s.config_dir / 'scripts'}" in argv
    assert argv[-3:] == ["--", str((s.config_dir / "scripts" / "cleanup.sh").resolve()), "96.0"]
    assert script_call["timeout_seconds"] == 20
    assert script_call["max_output"] == 65536 and script_call["grace_seconds"] == 0.0
    assert systemctl_call["argv"] == ["sudo", "-n", "/usr/bin/systemctl", "restart", "nginx.service"]
    assert systemctl_call["timeout_seconds"] == 10 and systemctl_call["unit"] is None

    sent = outbox_rows(s)
    assert [item[0] for item in sent] == ["desktop", "telegram", "desktop", "telegram"]
    assert sent[0][1] == {"text": "Диск 96.0% — disk-cleanup", "severity": "warning"}
    assert sent[2][1] == {"text": "код 0, succeeded", "severity": "info"}
    assert s.wakes["outbox"] == 2

    rows = audit_rows(s)
    assert [(row[0], row[4], row[3]) for row in rows] == [
        ("rule.queued", "ok", "disk-cleanup"),
        ("rule.notify", "ok", "notify-start"),
        ("rule.run_script", "ok", "cleanup"),
        ("rule.systemctl", "ok", "nginx.service"),
        ("rule.notify", "ok", "notify-done"),
    ]
    assert all(row[1] == "rule" and row[2] == "disk-cleanup" and row[6] == run.id for row in rows)
    state = s.definitions.get("rule", "disk-cleanup")
    assert state.consecutive_failures == 0 and state.last_run_at == run.finished_at


async def test_failed_step_stops_and_skips_the_rest(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
      - name: notify-after
        tool: notify
        args: {text: should-not-run}
"""
    s = build(tmp_path, yaml)
    s.execute.handler = lambda argv, **kw: asyncio.sleep(0, result=ManualOutcome(
        exit_code=2, stdout="partial", stderr="boom"))
    s.engine.handle_event(event(1))
    await s.executor.run_next()
    run = s.runs.list()[0]
    assert run.status == "failed" and run.error == "exit 2"
    steps = s.runs.steps(run.id)
    assert [(step.name, step.status, step.exit_code, step.error) for step in steps] == [
        ("cleanup", "failed", 2, "exit 2"),
        ("notify-after", "skipped", None, None),
    ]
    assert steps[0].stdout_tail == "partial" and steps[0].stderr_tail == "boom"
    assert steps[1].args is None
    assert outbox_rows(s) == []
    rows = audit_rows(s)
    assert [(row[0], row[4], row[5]) for row in rows] == [
        ("rule.queued", "ok", f"run {run.id}"),
        ("rule.run_script", "error", "exit 2"),
        ("rule.notify", "skipped", "previous step failed"),
    ]
    state = s.definitions.get("rule", "disk-cleanup")
    assert state.consecutive_failures == 1 and state.disabled is False


async def test_on_error_continue_runs_remaining_and_still_fails_run(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: before
        tool: notify
        args: {text: before}
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
        on_error: continue
      - name: after
        tool: notify
        args: {text: "after {steps.cleanup.exit_code} {steps.cleanup.error}"}
"""
    s = build(tmp_path, yaml)
    s.execute.handler = lambda argv, **kw: asyncio.sleep(0, result=ManualOutcome(exit_code=3))
    s.engine.handle_event(event(1))
    await s.executor.run_next()
    run = s.runs.list()[0]
    assert run.status == "failed" and run.error == "exit 3"
    steps = s.runs.steps(run.id)
    assert [step.status for step in steps] == ["succeeded", "failed", "succeeded"]
    assert steps[2].args["text"] == "after 3 exit 3"
    texts = [item[1]["text"] for item in outbox_rows(s) if item[0] == "telegram"]
    assert texts == ["before", "after 3 exit 3"]


async def test_template_error_is_a_step_failure(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: notify-start
        tool: notify
        args: {text: "value={event.value}"}
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
"""
    s = build(tmp_path, yaml)
    run_id = s.runs.create(def_type="rule", def_id="disk-cleanup", trigger_type="event",
                           created_at=T0, status="running", started_at=T0,
                           params={"event": {"monitor_id": "disk-root"}})
    await s.executor._execute_run(s.runs.get(run_id))
    run = s.runs.get(run_id)
    assert run.status == "failed" and "template" in run.error
    steps = s.runs.steps(run_id)
    assert steps[0].status == "failed" and "missing template value" in steps[0].error
    assert steps[0].duration_ms == 0 and steps[0].args["text"] == "value={event.value}"
    assert steps[1].status == "skipped"
    assert s.execute.calls == []


async def test_tool_timeout_with_continue_and_chain_timeout_aborts(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
        on_error: continue
      - name: after
        tool: notify
        args: {text: after}
"""
    s = build(tmp_path, yaml)
    s.execute.handler = lambda argv, **kw: asyncio.sleep(0, result=ManualOutcome(
        exit_code=None, timed_out=True, stdout="slow"))
    s.engine.handle_event(event(1))
    await s.executor.run_next()
    run = s.runs.list()[0]
    assert run.status == "failed" and run.error == "timeout"
    steps = s.runs.steps(run.id)
    assert [(step.name, step.status, step.error) for step in steps] == [
        ("cleanup", "failed", "timeout"), ("after", "succeeded", None)]
    assert steps[0].stdout_tail == "slow"

    # an executor-reported timeout that happens inside the chain deadline also aborts the chain
    short = """rules:
  - id: short-chain
    timeout: 5s
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
        on_error: continue
      - name: after
        tool: notify
        args: {text: after}
"""
    s3 = build(tmp_path / "short", short)
    s3.execute.handler = lambda argv, **kw: asyncio.sleep(0, result=ManualOutcome(
        exit_code=None, timed_out=True))
    s3.engine.handle_event(event(1))
    await s3.executor.run_next()
    run3 = s3.runs.list()[0]
    assert run3.status == "failed" and run3.error == "timeout"
    assert [(step.name, step.status) for step in s3.runs.steps(run3.id)] == [
        ("cleanup", "failed"), ("after", "skipped")]
    assert outbox_rows(s3) == []

    chain = """rules:
  - id: slow-chain
    timeout: 1s
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
        on_error: continue
      - name: after
        tool: notify
        args: {text: "no"}
"""
    s2 = build(tmp_path / "chain", chain)
    started = asyncio.Event()

    async def hang(argv, **kw):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            s2.execute.cancelled = True
            raise
        return ManualOutcome(exit_code=0)

    s2.execute.handler = hang
    s2.engine.handle_event(event(1))
    began = time.monotonic()
    await asyncio.wait_for(s2.executor.run_next(), 5.0)
    assert time.monotonic() - began < 3.0
    run2 = s2.runs.list()[0]
    assert run2.status == "failed" and run2.error == "timeout"
    steps2 = s2.runs.steps(run2.id)
    assert [(step.name, step.status, step.error) for step in steps2] == [
        ("cleanup", "failed", "timeout"), ("after", "skipped", None)]
    assert s2.execute.cancelled is True
    assert outbox_rows(s2) == []


async def test_notify_channels_severity_and_truncation(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: long
        tool: notify
        args:
          severity: critical
          channels: [desktop]
          text: "x"
      - name: empty
        tool: notify
        args: {channels: [telegram], text: hi}
"""
    # make the notify text longer than 4096 characters
    yaml = yaml.replace('text: "x"', 'text: "' + "x" * 5000 + '"')
    s = build(tmp_path, yaml, desktop=True, telegram=False)
    s.engine.handle_event(event(1))
    await s.executor.run_next()
    sent = outbox_rows(s)
    assert len(sent) == 1 and sent[0][0] == "desktop"
    assert sent[0][1]["severity"] == "critical" and len(sent[0][1]["text"]) == 4096
    steps = s.runs.steps(s.runs.list()[0].id)
    assert [step.status for step in steps] == ["succeeded", "succeeded"]
    assert steps[1].args["text"] == "hi"
    assert s.wakes["outbox"] == 1
    assert audit_rows(s)[-1][:5] == ("rule.notify", "rule", "disk-cleanup", "empty", "ok")


async def test_runtime_policy_missing_script_or_systemctl_fails_step(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
      - name: restart
        tool: systemctl
        args: {unit: nginx.service, action: restart}
"""
    s = build(tmp_path, yaml)
    snapshot = s.holder["snapshot"]
    s.holder["snapshot"] = dataclasses.replace(
        snapshot, policy=snapshot.policy.model_copy(update={"scripts": {}, "systemctl": []}))
    s.engine.handle_event(event(1))
    await s.executor.run_next()
    run = s.runs.list()[0]
    assert run.status == "failed"
    steps = s.runs.steps(run.id)
    assert "cleanup" in steps[0].error and "не найден" in steps[0].error
    assert steps[1].status == "skipped"
    assert s.execute.calls == []

    other = """rules:
  - id: restart-nginx
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: restart
        tool: systemctl
        args: {unit: nginx.service, action: restart}
"""
    s2 = build(tmp_path / "policy", other)
    snapshot2 = s2.holder["snapshot"]
    s2.holder["snapshot"] = dataclasses.replace(
        snapshot2, policy=snapshot2.policy.model_copy(update={"systemctl": []}))
    s2.engine.handle_event(event(1))
    await s2.executor.run_next()
    run2 = s2.runs.list()[0]
    assert run2.status == "failed"
    steps2 = s2.runs.steps(run2.id)
    assert steps2[0].status == "failed" and "not allowed" in steps2[0].error
    assert s2.execute.calls == []


async def test_run_script_audit_target_is_the_script_name(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: clean-step
        tool: run_script
        args: {name: cleanup}
"""
    s = build(tmp_path, yaml)
    s.engine.handle_event(event(1))
    await s.executor.run_next()
    run = s.runs.list()[0]
    assert run.status == "succeeded"
    assert audit_rows(s)[-1][:4] == ("rule.run_script", "rule", "disk-cleanup", "cleanup")


async def test_systemctl_user_scope_without_sudo(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: backup
        tool: systemctl
        args: {unit: backup.service, action: restart, scope: user}
"""
    s = build(tmp_path, yaml)
    s.engine.handle_event(event(1))
    await s.executor.run_next()
    assert s.execute.calls[0]["argv"] == ["systemctl", "--user", "restart", "backup.service"]
    assert s.runs.list()[0].status == "succeeded"


async def test_breaker_opens_after_failures_notifies_and_enable_allows_again(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    limits: {max_consecutive_failures: 2}
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
"""
    s = build(tmp_path, yaml)
    s.execute.handler = lambda argv, **kw: asyncio.sleep(0, result=ManualOutcome(exit_code=1))
    s.engine.handle_event(event(1))
    await s.executor.run_next()
    state = s.definitions.get("rule", "disk-cleanup")
    assert state.consecutive_failures == 1 and state.disabled is False
    assert outbox_rows(s) == []
    s.engine.handle_event(event(2))
    await s.executor.run_next()
    state = s.definitions.get("rule", "disk-cleanup")
    assert state.consecutive_failures == 2 and state.disabled is True
    assert state.disabled_reason == "consecutive_failures"
    sent = outbox_rows(s)
    assert [item[0] for item in sent] == ["desktop", "telegram"]
    assert sent[0][1]["severity"] == "critical" and "disk-cleanup" in sent[0][1]["text"]
    assert audit_rows(s)[-1][:5] == (
        "rule.breaker_opened", "system", None, "disk-cleanup", "disabled")
    assert audit_rows(s)[-1][5] == "consecutive_failures=2"

    s.engine.handle_event(event(3))
    assert len(s.runs.list()) == 2
    assert audit_rows(s)[-1][0] == "rule.breaker_open"
    assert s.engine.enable_rule("disk-cleanup") is True
    s.execute.handler = lambda argv, **kw: asyncio.sleep(0, result=ManualOutcome(exit_code=0))
    s.engine.handle_event(event(4))
    await s.executor.run_next()
    run = s.runs.find_by_dedup_key("rule:disk-cleanup:4")
    assert run.status == "succeeded"
    state = s.definitions.get("rule", "disk-cleanup")
    assert state.consecutive_failures == 0 and state.disabled is False


async def test_success_resets_failure_streak(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    limits: {max_consecutive_failures: 2}
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
"""
    s = build(tmp_path, yaml)
    s.execute.handler = lambda argv, **kw: asyncio.sleep(0, result=ManualOutcome(exit_code=1))
    s.engine.handle_event(event(1))
    await s.executor.run_next()
    assert s.definitions.get("rule", "disk-cleanup").consecutive_failures == 1
    s.execute.handler = lambda argv, **kw: asyncio.sleep(0, result=ManualOutcome(exit_code=0))
    s.engine.handle_event(event(2))
    await s.executor.run_next()
    assert s.definitions.get("rule", "disk-cleanup").consecutive_failures == 0
    s.execute.handler = lambda argv, **kw: asyncio.sleep(0, result=ManualOutcome(exit_code=1))
    s.engine.handle_event(event(3))
    await s.executor.run_next()
    state = s.definitions.get("rule", "disk-cleanup")
    assert state.consecutive_failures == 1 and state.disabled is False


async def test_pool_runs_four_at_once_fifo(tmp_path):
    yaml = """rules:
  - id: batch
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: cleanup
        tool: run_script
        args: {name: cleanup, args: ["{event.value}"]}
"""
    s = build(tmp_path, yaml)
    started_values = []
    release = asyncio.Event()

    async def gated(argv, **kw):
        started_values.append(argv[-1])
        await release.wait()
        return ManualOutcome(exit_code=0)

    s.execute.handler = gated
    with s.db.transaction():
        for event_id in range(1, 7):
            s.runs.create(def_type="rule", def_id="batch", trigger_type="event",
                          created_at=T0 + timedelta(milliseconds=event_id),
                          params={"event": dict(EVENT, value=float(event_id))})
    s.executor.start()
    try:
        for _ in range(200):
            if len(started_values) >= 4:
                break
            await asyncio.sleep(0.01)
        assert len(started_values) == 4
        assert set(started_values[:4]) == {"1.0", "2.0", "3.0", "4.0"}
        release.set()
        await s.executor.wait_idle(timeout=5.0)
        assert sorted(started_values) == ["1.0", "2.0", "3.0", "4.0", "5.0", "6.0"]
        assert all(run.status == "succeeded" for run in s.runs.list())
    finally:
        release.set()
        await s.executor.stop()


async def test_missing_rule_and_launch_error_and_shutdown_cancellation(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
"""
    s = build(tmp_path, yaml)
    missing = s.runs.create(def_type="rule", def_id="absent", trigger_type="event", created_at=T0)
    with s.db.transaction():
        assert s.runs.claim_next(T0).id == missing
    await s.executor._execute_run(s.runs.get(missing))
    run = s.runs.get(missing)
    assert run.status == "failed" and run.error == "rule not found"
    assert s.runs.steps(missing) == []

    s.execute.handler = lambda argv, **kw: asyncio.sleep(0, result=ManualOutcome(
        exit_code=None, error="не удалось запустить systemd-run: ENOENT"))
    s.engine.handle_event(event(1))
    await s.executor.run_next()
    run2 = s.runs.find_by_dedup_key("rule:disk-cleanup:1")
    assert run2.status == "failed" and "ENOENT" in run2.error
    assert s.runs.steps(run2.id)[0].error.startswith("не удалось запустить")

    # a worker cancelled while a step is running leaves the run for startup recovery
    s2 = build(tmp_path / "cancel", yaml)
    s2.execute.handler = lambda argv, **kw: (_ for _ in ()).throw(AssertionError("gate"))
    started = asyncio.Event()
    gate = asyncio.Event()

    async def waiting(argv, **kw):
        started.set()
        try:
            await gate.wait()
        except asyncio.CancelledError:
            s2.execute.cancelled = True
            raise
        return ManualOutcome(exit_code=0)

    s2.execute.handler = waiting
    s2.executor.start()
    try:
        s2.engine.handle_event(event(1))
        await asyncio.wait_for(started.wait(), 2.0)
        await s2.executor.stop(timeout=0.05)
    finally:
        gate.set()
    run3 = s2.runs.find_by_dedup_key("rule:disk-cleanup:1")
    assert run3.status == "running" and run3.finished_at is None
    step = s2.runs.steps(run3.id)[0]
    assert step.finished_at is None and step.status == "failed"
    assert s2.execute.cancelled is True


async def test_chain_deadline_at_step_boundary_fails_and_trips_breaker(tmp_path, monkeypatch):
    yaml = """rules:
  - id: boundary
    timeout: 1s
    limits: {max_consecutive_failures: 1}
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: first
        tool: notify
        args: {text: first}
      - name: second
        tool: notify
        args: {text: second}
"""
    # after the first step succeeded, the chain deadline is already gone before the second starts
    s = build(tmp_path / "after", yaml)
    ticks = iter([100.0, 100.0, 100.0, 100.0, 102.0])
    with monkeypatch.context() as patch:
        patch.setattr(executor_service, "time", SimpleNamespace(monotonic=lambda: next(ticks, 102.0)))
        s.engine.handle_event(event(1))
        await s.executor.run_next()
    run = s.runs.list()[0]
    assert run.status == "failed" and run.error == "timeout"
    steps = s.runs.steps(run.id)
    assert [(step.name, step.status) for step in steps] == [("first", "succeeded"), ("second", "skipped")]
    texts = [item[1]["text"] for item in outbox_rows(s) if item[0] == "desktop"]
    assert texts[0] == "first" and any("отключено" in text for text in texts)
    state = s.definitions.get("rule", "boundary")
    assert state.consecutive_failures == 1 and state.disabled is True
    assert any(row[0] == "rule.breaker_opened" and row[4] == "disabled" for row in audit_rows(s))

    # the deadline is already gone before the very first step starts
    s2 = build(tmp_path / "before", yaml)
    ticks2 = iter([100.0, 102.0])
    with monkeypatch.context() as patch:
        patch.setattr(executor_service, "time", SimpleNamespace(monotonic=lambda: next(ticks2, 102.0)))
        s2.engine.handle_event(event(1))
        await s2.executor.run_next()
    run2 = s2.runs.list()[0]
    assert run2.status == "failed" and run2.error == "timeout"
    steps2 = s2.runs.steps(run2.id)
    assert [(step.name, step.status, step.error) for step in steps2] == [
        ("first", "skipped", None), ("second", "skipped", None)]
    assert not any(item[1].get("text") in ("first", "second") for item in outbox_rows(s2))
    state2 = s2.definitions.get("rule", "boundary")
    assert state2.consecutive_failures == 1 and state2.disabled is True


async def test_queued_run_revalidates_current_policy_and_rule_before_execution(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: notify-start
        tool: notify
        args: {text: "v={event.value}"}
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
"""
    s = build(tmp_path / "dry", yaml)
    s.engine.handle_event(event(1))
    snapshot = s.holder["snapshot"]
    dry_policy = snapshot.policy.model_copy(update={
        "defaults": snapshot.policy.defaults.model_copy(update={"dry_run": True})})
    s.holder["snapshot"] = dataclasses.replace(snapshot, policy=dry_policy)
    await s.executor.run_next()
    run = s.runs.list()[0]
    assert run.status == "dry_run" and run.error is None and run.started_at is None
    steps = s.runs.steps(run.id)
    assert [step.status for step in steps] == ["dry_run", "dry_run"]
    assert steps[0].args["text"] == "v=96.0" and steps[1].args["name"] == "cleanup"
    assert s.execute.calls == [] and outbox_rows(s) == []
    assert audit_rows(s)[-1][:5] == ("rule.dry_run", "rule", "disk-cleanup", "disk-cleanup", "dry_run")
    assert s.definitions.get("rule", "disk-cleanup") is None

    # a queued run whose pinned rule is in mode: dry_run is converted without side effects
    from assistantd.config.rules import rule_fingerprint
    s_mode = build(tmp_path / "mode", yaml.replace("    when:", "    mode: dry_run\n    when:"))
    mode_snapshot = s_mode.holder["snapshot"]
    dry_rule = mode_snapshot.rules[0]
    with s_mode.db.transaction():
        mode_run_id = s_mode.runs.create(
            def_type="rule", def_id="disk-cleanup", trigger_type="event", created_at=T0,
            status="queued", params={"event": EVENT, "rule_hash": rule_fingerprint(dry_rule)})
    await s_mode.executor.run_next()
    run_mode = s_mode.runs.get(mode_run_id)
    assert run_mode.status == "dry_run" and run_mode.started_at is None
    assert s_mode.execute.calls == [] and outbox_rows(s_mode) == []

    # a rule disabled in configuration while queued is not executed
    s_off = build(tmp_path / "off", yaml)
    s_off.engine.handle_event(event(1))
    off_snapshot = s_off.holder["snapshot"]
    off_rule = off_snapshot.rules[0].model_copy(update={"enabled": False})
    s_off.holder["snapshot"] = dataclasses.replace(off_snapshot, rules=(off_rule,))
    await s_off.executor.run_next()
    run_off = s_off.runs.list()[0]
    assert run_off.status == "cancelled" and run_off.error == "rule disabled"
    assert s_off.runs.steps(run_off.id) == [] and s_off.execute.calls == [] and outbox_rows(s_off) == []
    assert audit_rows(s_off)[-1][:5] == (
        "rule.disabled_skip", "rule", "disk-cleanup", "disk-cleanup", "disabled")

    # a breaker opened while the run is queued skips execution with an audit row
    s_breaker = build(tmp_path / "breaker", yaml)
    s_breaker.engine.handle_event(event(1))
    with s_breaker.db.transaction():
        s_breaker.definitions.disable("rule", "disk-cleanup")
    await s_breaker.executor.run_next()
    run_breaker = s_breaker.runs.list()[0]
    assert run_breaker.status == "cancelled" and run_breaker.error == "breaker_open"
    assert s_breaker.runs.steps(run_breaker.id) == []
    assert s_breaker.execute.calls == [] and outbox_rows(s_breaker) == []
    assert audit_rows(s_breaker)[-1][:5] == (
        "rule.breaker_open", "rule", "disk-cleanup", "disk-cleanup", "breaker_open")


async def test_confirmed_run_finishes_confirmation_only_when_execution_completes(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    mode: confirm
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: notify-start
        tool: notify
        args: {text: "v={event.value}"}
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
"""
    s = build(tmp_path, yaml)
    s.engine.handle_event(event(1))
    reply, wake = s.engine.confirm_decision(
        1, "approve", user_id=7, now=T0 + timedelta(seconds=1))
    assert wake is True and s.confirmations.get(1).resolved_at is None
    await s.executor.run_next()
    row = s.confirmations.get(1)
    run = s.runs.find_by_dedup_key("rule:disk-cleanup:1")
    assert run.status == "succeeded"
    assert row.status == "approved" and row.resolved_at == T0
    assert row.resolved_at == run.finished_at

    # an approved run converted to dry_run at execution time finishes its confirmation too
    s2 = build(tmp_path / "dry", yaml)
    s2.engine.handle_event(event(1))
    assert s2.engine.confirm_decision(1, "approve", user_id=7, now=T0 + timedelta(seconds=1))[1] is True
    snapshot = s2.holder["snapshot"]
    dry_policy = snapshot.policy.model_copy(update={
        "defaults": snapshot.policy.defaults.model_copy(update={"dry_run": True})})
    s2.holder["snapshot"] = dataclasses.replace(snapshot, policy=dry_policy)
    await s2.executor.run_next()
    run2 = s2.runs.find_by_dedup_key("rule:disk-cleanup:1")
    assert run2.status == "dry_run" and run2.started_at is None and s2.execute.calls == []
    assert not any("v=96.0" in item[1].get("text", "") for item in outbox_rows(s2))
    row2 = s2.confirmations.get(1)
    assert row2.status == "approved" and row2.resolved_at == T0


async def test_worker_crash_fails_run_and_keeps_worker_alive(tmp_path):
    yaml = """rules:
  - id: worker-rule
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
"""
    s = build(tmp_path, yaml)
    original_finish_step = s.runs.finish_step
    fail = {"armed": True}

    def crash(*args, **kwargs):
        if fail["armed"]:
            raise RuntimeError("boom")
        return original_finish_step(*args, **kwargs)

    s.runs.finish_step = crash
    s.engine.handle_event(event(1))
    s.executor.start()
    try:
        for _ in range(200):
            rows = s.runs.list()
            if rows and rows[0].status == "failed":
                break
            await asyncio.sleep(0.01)
        run = s.runs.list()[0]
        assert run.status == "failed" and run.error == "internal error: RuntimeError"
        steps = s.runs.steps(run.id)
        assert steps[0].status == "failed" and steps[0].error == "internal error: RuntimeError"
        assert steps[0].finished_at is not None
        assert any(row[0] == "rule.executor_error" and row[5] == "RuntimeError" for row in audit_rows(s))
        state = s.definitions.get("rule", "worker-rule")
        assert state.consecutive_failures == 1 and state.disabled is False
        assert all(not task.done() for task in s.executor.running_tasks()) and len(s.executor.running_tasks()) == 4

        fail["armed"] = False
        s.engine.handle_event(event(2))
        for _ in range(200):
            second = s.runs.find_by_dedup_key("rule:worker-rule:2")
            if second is not None and second.status == "succeeded":
                break
            await asyncio.sleep(0.01)
        assert s.runs.find_by_dedup_key("rule:worker-rule:2").status == "succeeded"
        assert s.definitions.get("rule", "worker-rule").consecutive_failures == 0
    finally:
        s.runs.finish_step = original_finish_step
        await s.executor.stop()


async def test_crash_recording_failure_still_fails_run(tmp_path):
    yaml = """rules:
  - id: worker-rule
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
"""
    s = build(tmp_path, yaml)
    original_finish_step = s.runs.finish_step
    fail = {"armed": True}

    def crash(*args, **kwargs):
        if fail["armed"]:
            raise RuntimeError("boom")
        return original_finish_step(*args, **kwargs)

    def broken_handler(run, exc):
        raise RuntimeError("cannot record")

    s.runs.finish_step = crash
    s.executor._handle_crashed_run = broken_handler
    s.engine.handle_event(event(1))
    s.executor.start()
    try:
        for _ in range(200):
            rows = s.runs.list()
            if rows and rows[0].status == "failed":
                break
            await asyncio.sleep(0.01)
        run = s.runs.list()[0]
        assert run.status == "failed" and run.error == "internal error: RuntimeError"
        steps = s.runs.steps(run.id)
        assert steps[0].status == "failed" and steps[0].finished_at is not None
        assert any(row[0] == "rule.executor_error" and row[5] == "RuntimeError" for row in audit_rows(s))
        assert all(not task.done() for task in s.executor.running_tasks())
    finally:
        s.runs.finish_step = original_finish_step
        await s.executor.stop()


async def test_queued_runs_cancel_when_rule_definition_changed_before_execution(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: notify-start
        tool: notify
        args: {text: old}
"""
    s = build(tmp_path / "auto", yaml)
    s.engine.handle_event(event(1))
    queued = s.runs.list()[0]
    assert queued.status == "queued" and isinstance(queued.params.get("rule_hash"), str)
    (s.config_dir / "rules.yaml").write_text(yaml.replace("text: old", "text: new-after-reload"))
    s.holder["snapshot"] = s.loader.reload()
    await s.executor.run_next()
    run = s.runs.get(queued.id)
    assert run.status == "cancelled" and run.error == "rule changed"
    assert s.runs.steps(run.id) == [] and s.execute.calls == [] and outbox_rows(s) == []
    assert audit_rows(s)[-1][:6] == (
        "rule.rule_changed", "rule", "disk-cleanup", "disk-cleanup", "cancelled", "rule_changed")
    assert s.definitions.get("rule", "disk-cleanup") is None

    confirm_yaml = yaml.replace("    when:", "    mode: confirm\n    when:")
    s2 = build(tmp_path / "confirm", confirm_yaml)
    s2.engine.handle_event(event(1))
    assert s2.engine.confirm_decision(1, "approve", user_id=7, now=T0 + timedelta(seconds=1))[1] is True
    queued2 = s2.runs.find_by_dedup_key("rule:disk-cleanup:1")
    assert queued2.params["confirmation_id"] == 1 and queued2.params["rule_hash"]
    (s2.config_dir / "rules.yaml").write_text(confirm_yaml.replace("text: old", "text: new-after-approval"))
    s2.holder["snapshot"] = s2.loader.reload()
    await s2.executor.run_next()
    final = s2.runs.find_by_dedup_key("rule:disk-cleanup:1")
    assert final.status == "cancelled" and final.error == "rule changed"
    assert s2.runs.steps(final.id) == [] and s2.execute.calls == []
    confirmation = s2.confirmations.get(1)
    assert confirmation.status == "approved" and confirmation.resolved_at == T0
    assert not any("new-after-approval" in item[1].get("text", "") for item in outbox_rows(s2))
    assert audit_rows(s2)[-1][:6] == (
        "rule.rule_changed", "rule", "disk-cleanup", "disk-cleanup", "cancelled", "rule_changed")
