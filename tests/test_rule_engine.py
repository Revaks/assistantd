"""Rule engine (spec §8.1, §8.3): matching, limits, dedup, breaker, modes, confirmations and audit."""

import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from assistantd.audit import AuditLogger
from assistantd.bus import Event
from assistantd.config.loader import ConfigLoader
from assistantd.rules.engine import RULE_CONFIRM_KIND, RuleEngine, _rule_fingerprint
from assistantd.store.confirmations import APPROVED, DENIED, EXPIRED, PENDING, ConfirmationRepo
from assistantd.store.db import Database
from assistantd.store.definitions import DISABLED_MANUALLY, DefinitionStateRepo
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo
from assistantd.store.runs import RunRepo
from assistantd.timeutil import format_utc, parse_utc

T0 = datetime(2026, 12, 25, 9, 0, 0, tzinfo=timezone.utc)
EVENT = {
    "monitor_id": "disk-root", "previous_state": "ok", "state": "crit", "value": 96.0,
    "summary": "disk full", "details": {"path": "/"}, "ts": format_utc(T0),
}
POLICY = """scripts:
  cleanup:
    path: scripts/cleanup.sh
    timeout: 30s
systemctl:
  - {unit: nginx.service, actions: [restart], scope: system, sudo: true}
"""


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


def build(tmp_path, rules_yaml, *, policy_yaml=POLICY, desktop=True, telegram=True, clock=None):
    config_dir = tmp_path / "cfg"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "scripts").mkdir(exist_ok=True)
    script = config_dir / "scripts" / "cleanup.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    os.chmod(script, 0o755)
    (config_dir / "policy.yaml").write_text(policy_yaml)
    (config_dir / "rules.yaml").write_text(rules_yaml)
    loader = ConfigLoader(config_dir)
    snapshot = loader.load_initial()
    db = Database(tmp_path / "state.db")
    db.open()
    apply_migrations(db.conn)
    clock = clock if clock is not None else Clock()
    outbox = OutboxRepo(db)
    audit = AuditLogger(db, now_fn=clock)
    confirmations = ConfirmationRepo(db)
    runs = RunRepo(db)
    definitions = DefinitionStateRepo(db)
    flags = {"desktop": desktop, "telegram": telegram}
    wakes = {"outbox": 0, "run": 0}

    def on_outbox():
        wakes["outbox"] += 1

    def on_run():
        wakes["run"] += 1

    engine = RuleEngine(
        db=db, snapshot=snapshot, outbox=outbox, audit=audit, confirmations=confirmations, runs=runs,
        definitions=definitions, desktop_enabled=lambda: flags["desktop"],
        telegram_enabled=lambda: flags["telegram"], on_outbox=on_outbox, on_run=on_run, now=clock)
    return SimpleNamespace(
        config_dir=config_dir, loader=loader, snapshot=snapshot, db=db, clock=clock, outbox=outbox,
        audit=audit, confirmations=confirmations, runs=runs, definitions=definitions, engine=engine,
        flags=flags, wakes=wakes)


def event(event_id=1, payload=None, ts=T0):
    data = dict(EVENT)
    if payload:
        data.update(payload)
    return Event(id=event_id, type="monitor.state_changed", ts=ts, payload=data)


def msgs(s):
    rows = s.db.conn.execute("SELECT channel, payload_json, dedup_key FROM outbox ORDER BY id").fetchall()
    return [(row["channel"], json.loads(row["payload_json"]), row["dedup_key"]) for row in rows]


def actions(s):
    return [(row["action"], row["actor"], row["actor_id"], row["target"], row["result"], row["detail"],
             row["run_id"])
            for row in s.db.conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()]


AUTO = """rules:
  - id: disk-cleanup
    when:
      event: monitor.state_changed
      match: {monitor_id: disk-root, state: crit}
    steps:
      - name: notify-start
        tool: notify
        args: {text: "Диск {event.value}% — {definition.id} ({definition.type})"}
"""


def test_matching_auto_rule_creates_one_queued_run_and_dedups(tmp_path):
    rules = """rules:
  - id: disabled-rule
    enabled: false
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps: [{tool: notify, args: {text: "no"}}]
  - id: other-monitor
    when: {event: monitor.state_changed, match: {monitor_id: memory}}
    steps: [{tool: notify, args: {text: "no"}}]
  - id: disk-cleanup
    when: {event: monitor.state_changed, match: {monitor_id: disk-root, state: crit}}
    steps:
      - name: notify-start
        tool: notify
        args: {text: "Диск {event.value}% — {definition.id} ({definition.type})"}
"""
    s = build(tmp_path, rules)
    s.engine.handle_event(event(7))
    runs = s.runs.list()
    assert len(runs) == 1
    run = runs[0]
    assert (run.def_type, run.def_id, run.trigger_type, run.trigger_event_id, run.status) == (
        "rule", "disk-cleanup", "event", 7, "queued")
    assert run.dedup_key == "rule:disk-cleanup:7"
    assert run.params == {"event": EVENT, "rule_hash": _rule_fingerprint(s.snapshot.rules[2])}
    assert run.started_at is None
    assert s.wakes["run"] == 1
    assert actions(s) == [
        ("rule.queued", "rule", "disk-cleanup", "disk-cleanup", "ok", f"run {run.id}", run.id)]
    s.engine.handle_event(event(7))                       # the same event again
    assert len(s.runs.list()) == 1 and s.wakes["run"] == 1
    assert actions(s)[-1] == (
        "rule.dedup_skipped", "rule", "disk-cleanup", "disk-cleanup", "dedup_skipped", "event 7 already handled", None)
    s.engine.handle_event(event(8))                       # a new event, but the rule is still active
    assert len(s.runs.list()) == 1
    assert actions(s)[-1][0] == "rule.already_running"
    assert actions(s)[-1][4] == "already_running"


def test_rules_are_checked_in_config_order_and_nonmatching_skipped(tmp_path):
    rules = """rules:
  - id: first
    when: {event: monitor.state_changed, match: {state: crit}}
    steps: [{tool: notify, args: {text: "1"}}]
  - id: second
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps: [{tool: notify, args: {text: "2"}}]
"""
    s = build(tmp_path, rules)
    s.engine.handle_event(event(1))
    assert [run.def_id for run in reversed(s.runs.list())] == ["first", "second"]
    assert [row[3] for row in actions(s)] == ["first", "second"]
    s.engine.handle_event(Event(id=2, type="other.event", ts=T0, payload=EVENT))
    s.engine.handle_event(event(3, {"state": "warn", "monitor_id": "memory"}))
    assert len(s.runs.list()) == 2


def test_breaker_open_skips_with_audit_until_enabled(tmp_path):
    s = build(tmp_path, AUTO)
    with s.db.transaction():
        s.definitions.disable("rule", "disk-cleanup")
    s.engine.handle_event(event(1))
    assert s.runs.list() == []
    assert actions(s) == [
        ("rule.breaker_open", "rule", "disk-cleanup", "disk-cleanup", "breaker_open", DISABLED_MANUALLY, None)]
    assert s.engine.enable_rule("disk-cleanup", actor="user", actor_id="42") is True
    assert s.definitions.get("rule", "disk-cleanup").disabled is False
    assert actions(s)[-1][:5] == ("rule.enable", "user", "42", "disk-cleanup", "ok")
    s.engine.handle_event(event(1))
    assert len(s.runs.list()) == 1
    assert s.engine.enable_rule("missing") is False
    assert s.engine.disable_rule("missing") is False


def test_rate_limit_counts_only_started_runs_and_notifies_once_per_window(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    limits: {max_runs: 2, per: 1h}
    steps: [{tool: notify, args: {text: x}}]
"""
    s = build(tmp_path, yaml)
    with s.db.transaction():
        for minutes in (1, 2):
            run_id = s.runs.create(def_type="rule", def_id="disk-cleanup", trigger_type="event",
                                   created_at=T0, status="succeeded",
                                   started_at=T0 + timedelta(minutes=minutes))
            assert run_id
        # unstarted, dry_run and cancelled runs do not count toward the limit
        s.runs.create(def_type="rule", def_id="disk-cleanup", trigger_type="event", created_at=T0,
                      status="queued")
        s.runs.create(def_type="rule", def_id="disk-cleanup", trigger_type="event", created_at=T0,
                      status="dry_run", started_at=T0 + timedelta(minutes=3))
        s.runs.create(def_type="rule", def_id="disk-cleanup", trigger_type="event", created_at=T0,
                      status="cancelled", started_at=T0 + timedelta(minutes=4))
    s.clock.now = T0 + timedelta(minutes=10)
    s.engine.handle_event(event(10))
    assert len([run for run in s.runs.list() if run.trigger_type == "event" and run.status == "queued"]) == 1
    assert s.runs.find_by_dedup_key("rule:disk-cleanup:10") is None
    assert actions(s) == [(
        "rule.rate_limited", "rule", "disk-cleanup", "disk-cleanup", "rate_limited",
        "2/2 за 3600s", None)]
    sent = msgs(s)
    assert [item[0] for item in sent] == ["desktop", "telegram"]
    assert sent[0][1]["severity"] == "warning"
    assert "disk-cleanup" in sent[0][1]["text"] and "2 за 3600s" in sent[0][1]["text"]
    assert sent[0][2] == f"rule-rate:disk-cleanup:{int(T0.timestamp())}:desktop"
    assert sent[1][2] == f"rule-rate:disk-cleanup:{int(T0.timestamp())}:telegram"
    assert s.wakes["outbox"] == 1

    s.clock.now = T0 + timedelta(minutes=20)
    s.engine.handle_event(event(11))                      # another refusal in the same window
    assert len(s.runs.list()) == 5
    assert s.runs.find_by_dedup_key("rule:disk-cleanup:11") is None
    assert len(msgs(s)) == 2                               # no second notification
    assert [row[0] for row in actions(s)] == ["rule.rate_limited", "rule.rate_limited"]
    assert s.wakes["outbox"] == 1


def test_rate_limit_without_channels_still_audits(tmp_path):
    s = build(tmp_path, """rules:
  - id: disk-cleanup
    limits: {max_runs: 1, per: 1h}
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps: [{tool: notify, args: {text: x}}]
""", desktop=False, telegram=False)
    with s.db.transaction():
        s.runs.create(def_type="rule", def_id="disk-cleanup", trigger_type="event", created_at=T0,
                      status="succeeded", started_at=T0)
    s.engine.handle_event(event(1))
    assert actions(s)[0][0] == "rule.rate_limited"
    assert msgs(s) == [] and s.wakes["outbox"] == 0


def test_dry_run_mode_and_global_dry_run_create_dry_steps_without_actions(tmp_path):
    yaml = """rules:
  - id: disk-cleanup
    mode: dry_run
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps:
      - name: notify-start
        tool: notify
        args: {text: "Диск {event.value}%"}
      - name: cleanup
        tool: run_script
        args: {name: cleanup, args: ["{event.value}"]}
      - name: restart
        tool: systemctl
        args: {unit: nginx.service, action: restart}
      - name: notify-done
        tool: notify
        args: {text: "код {steps.cleanup.exit_code}"}
"""
    s = build(tmp_path, yaml)
    s.engine.handle_event(event(5))
    run = s.runs.list()[0]
    assert run.status == "dry_run" and run.started_at is None and run.finished_at is not None
    assert run.dedup_key == "rule:disk-cleanup:5" and run.params == {"event": EVENT}
    steps = s.runs.steps(run.id)
    assert [step.status for step in steps] == ["dry_run"] * 4
    assert [step.name for step in steps] == ["notify-start", "cleanup", "restart", "notify-done"]
    assert steps[0].args == {"text": "Диск 96.0%", "severity": "info", "channels": None}
    assert steps[1].args == {"name": "cleanup", "args": ["96.0"], "timeout": None}
    assert steps[2].args == {"unit": "nginx.service", "action": "restart", "scope": "system"}
    assert steps[3].args["text"] == "код None"
    assert msgs(s) == [] and s.wakes["run"] == 0 and s.wakes["outbox"] == 0
    assert actions(s)[0][:5] == ("rule.dry_run", "rule", "disk-cleanup", "disk-cleanup", "dry_run")
    assert actions(s)[0][6] == run.id

    # global dry_run turns an auto rule into observation too
    yaml2 = """rules:
  - id: auto-rule
    mode: auto
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps: [{tool: notify, args: {text: hi}}]
"""
    s2 = build(tmp_path / "b", yaml2, policy_yaml=POLICY + "defaults:\n  dry_run: true\n")
    s2.engine.handle_event(event(1))
    assert s2.runs.list()[0].status == "dry_run"
    assert msgs(s2) == [] and s2.wakes["run"] == 0


def test_confirm_mode_request_and_approve_creates_run_once(tmp_path):
    yaml = AUTO.replace("    when:", "    mode: confirm\n    when:")
    s = build(tmp_path, yaml)
    s.engine.handle_event(event(3))
    assert s.runs.list() == []
    pending = s.db.conn.execute("SELECT * FROM pending_confirmations").fetchall()
    assert len(pending) == 1
    row = s.confirmations.get(pending[0]["id"])
    assert (row.kind, row.def_type, row.def_id, row.channel, row.status) == (
        RULE_CONFIRM_KIND, "rule", "disk-cleanup", "telegram", PENDING)
    assert row.expires_at == T0 + timedelta(minutes=10)
    assert row.payload == {"rule_id": "disk-cleanup", "event_id": 3, "event": EVENT,
                           "dedup_key": "rule:disk-cleanup:3",
                           "rule_hash": _rule_fingerprint(s.snapshot.rules[0])}
    sent = msgs(s)
    assert len(sent) == 1 and sent[0][0] == "telegram"
    message = sent[0][1]
    assert "disk-cleanup" in message["text"] and "disk full" in message["text"]
    assert message["text"].count("notify-start") == 1
    buttons = [button for row in message["inline_keyboard"] for button in row]
    assert [button["callback_data"] for button in buttons] == [
        f"confirm:{row.id}:approve", f"confirm:{row.id}:deny"]
    assert actions(s)[0][:5] == (
        "rule.confirm_requested", "rule", "disk-cleanup", "disk-cleanup", "requested")
    assert s.wakes["outbox"] == 1 and s.wakes["run"] == 0

    reply, wake = s.engine.confirm_decision(row.id, "approve", user_id=7, now=T0 + timedelta(minutes=1))
    assert "disk-cleanup" in reply and wake is True
    decided = s.confirmations.get(row.id)
    assert decided.status == APPROVED and decided.resolved_at is None
    runs = s.runs.list()
    assert len(runs) == 1 and runs[0].status == "queued" and runs[0].dedup_key == "rule:disk-cleanup:3"
    assert runs[0].trigger_event_id == 3
    assert runs[0].params == {
        "event": EVENT, "confirmation_id": row.id,
        "rule_hash": _rule_fingerprint(s.snapshot.rules[0])}
    assert actions(s)[-1][:5] == ("rule.confirm_approved", "user", "7", "disk-cleanup", "ok")
    # repeated clicks never create a second run
    reply2, wake2 = s.engine.confirm_decision(row.id, "approve", user_id=7, now=T0 + timedelta(minutes=2))
    assert "обработано" in reply2 and wake2 is False
    reply3, wake3 = s.engine.confirm_decision(row.id, "deny", user_id=7, now=T0 + timedelta(minutes=2))
    assert wake3 is False and len(s.runs.list()) == 1


def test_confirm_deny_expire_and_overdue_press_make_cancelled_runs(tmp_path):
    yaml = AUTO.replace("    when:", "    mode: confirm\n    when:")
    s = build(tmp_path, yaml)
    s.engine.handle_event(event(1))
    first = s.confirmations.overdue_pending(now=T0, kinds=(RULE_CONFIRM_KIND,))
    assert first == []
    row = s.confirmations.get(1)
    reply, wake = s.engine.confirm_decision(1, "deny", user_id=7, now=T0 + timedelta(seconds=1))
    assert reply == "❌ Отменено." and wake is False
    assert s.confirmations.get(1).status == DENIED
    cancelled = s.runs.get(s.runs.find_by_dedup_key("rule:disk-cleanup:1").id)
    assert cancelled.status == "cancelled" and cancelled.error == "denied"
    assert cancelled.created_at == T0 + timedelta(seconds=1) and cancelled.finished_at == cancelled.created_at
    assert actions(s)[-1][:5] == ("rule.confirm_denied", "user", "7", "disk-cleanup", "denied")

    s.engine.handle_event(event(2))
    assert s.engine.expire_confirmations(T0 + timedelta(minutes=5)) == 0
    assert s.confirmations.get(2).status == PENDING
    assert s.engine.expire_confirmations(T0 + timedelta(minutes=10)) == 1
    assert s.confirmations.get(2).status == EXPIRED
    expired_run = s.runs.find_by_dedup_key("rule:disk-cleanup:2")
    assert expired_run.status == "cancelled" and expired_run.error == "expired"
    assert actions(s)[-1][:5] == ("rule.confirm_expired", "system", None, "disk-cleanup", "expired")
    assert s.engine.expire_confirmations(T0 + timedelta(minutes=20)) == 0     # not twice
    assert len([run for run in s.runs.list() if run.dedup_key == "rule:disk-cleanup:2"]) == 1

    s.engine.handle_event(event(3))
    reply, wake = s.engine.confirm_decision(3, "approve", user_id=7, now=T0 + timedelta(minutes=10))
    assert "истекло" in reply and wake is False
    assert s.confirmations.get(3).status == EXPIRED
    assert s.runs.find_by_dedup_key("rule:disk-cleanup:3").status == "cancelled"
    assert s.runs.find_by_dedup_key("rule:disk-cleanup:3").error == "expired"


def test_unfinished_approved_rule_confirmation_is_recovered_as_interrupted(tmp_path):
    yaml = AUTO.replace("    when:", "    mode: confirm\n    when:")
    s = build(tmp_path, yaml)
    s.engine.handle_event(event(1))
    reply, wake = s.engine.confirm_decision(1, "approve", user_id=7, now=T0 + timedelta(seconds=1))
    assert wake is True
    run = s.runs.find_by_dedup_key("rule:disk-cleanup:1")
    assert run.status == "queued"
    row = s.confirmations.get(1)
    assert row.status == APPROVED and row.resolved_at is None
    # an in-flight approved confirmation is never expired by watchdog/update expiry or startup recovery
    assert s.engine.expire_confirmations(T0 + timedelta(minutes=30)) == 0
    assert s.engine.interrupt_confirmations(T0 + timedelta(minutes=30)) == 0
    assert s.confirmations.get(1).status == APPROVED and s.confirmations.get(1).resolved_at is None
    with s.db.transaction():
        assert s.runs.claim_next(T0 + timedelta(seconds=2)) is not None
        s.db.conn.execute(
            "UPDATE runs SET status = 'interrupted', error = 'interrupted', finished_at = ? WHERE id = ?",
            (format_utc(T0 + timedelta(seconds=5)), run.id))
    assert s.engine.interrupt_confirmations(T0 + timedelta(seconds=5)) == 1
    row = s.confirmations.get(1)
    assert row.status == EXPIRED and row.resolved_at == T0 + timedelta(seconds=5)
    assert actions(s)[-1][:6] == (
        "rule.confirm_expired", "system", None, "disk-cleanup", "expired", "interrupted")
    assert actions(s)[-1][6] == run.id
    assert any(item[0] == "telegram" and "исполнение прервано рестартом" in item[1]["text"]
               for item in msgs(s))

    # a crash after claim but before the run row was created still leaves a visible cancelled run
    s2 = build(tmp_path / "no-run", yaml)
    s2.engine.handle_event(event(1))
    with s2.db.transaction():
        assert s2.confirmations.claim(1, APPROVED, now=T0) is True
    assert s2.engine.interrupt_confirmations(T0 + timedelta(seconds=5)) == 1
    cancelled = s2.runs.find_by_dedup_key("rule:disk-cleanup:1")
    assert cancelled.status == "cancelled" and cancelled.error == "interrupted"
    assert actions(s2)[-1][:6] == (
        "rule.confirm_expired", "system", None, "disk-cleanup", "expired", "interrupted")


def test_confirm_approval_rejects_changed_rule_definition(tmp_path):
    yaml = AUTO.replace("    when:", "    mode: confirm\n    when:")
    s = build(tmp_path / "changed", yaml)
    s.engine.handle_event(event(1))
    (s.config_dir / "rules.yaml").write_text(yaml.replace("Диск {event.value}%", "Диск {event.value} %"))
    s.engine.reload(s.loader.reload())
    reply, wake = s.engine.confirm_decision(1, "approve", user_id=7, now=T0 + timedelta(seconds=1))
    assert "изменилось" in reply and wake is False
    assert s.confirmations.get(1).status == DENIED
    run = s.runs.find_by_dedup_key("rule:disk-cleanup:1")
    assert run.status == "cancelled" and run.error == "rule changed"
    assert actions(s)[-1][:5] == ("rule.confirm_denied", "user", "7", "disk-cleanup", "denied")
    assert actions(s)[-1][5] == "rule_changed"

    # switching confirm -> dry_run while the request is pending invalidates the old button
    s2 = build(tmp_path / "mode", yaml)
    s2.engine.handle_event(event(1))
    (s2.config_dir / "rules.yaml").write_text(yaml.replace("mode: confirm", "mode: dry_run"))
    s2.engine.reload(s2.loader.reload())
    reply, wake = s2.engine.confirm_decision(1, "approve", user_id=7, now=T0 + timedelta(seconds=1))
    assert wake is False and "изменилось" in reply
    run = s2.runs.find_by_dedup_key("rule:disk-cleanup:1")
    assert run.status == "cancelled" and run.error == "rule changed"
    assert s2.engine.rule_view("disk-cleanup")["mode"] == "dry_run"


def test_confirm_approval_rechecks_active_run_and_rate_limit(tmp_path):
    active_yaml = """rules:
  - id: guarded
    mode: confirm
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps: [{name: notify, tool: notify, args: {text: hi}}]
"""
    s = build(tmp_path / "active", active_yaml)
    s.engine.handle_event(event(1))
    s.engine.handle_event(event(2))
    assert [s.confirmations.get(1).status, s.confirmations.get(2).status] == [PENDING, PENDING]
    reply1, wake1 = s.engine.confirm_decision(1, "approve", user_id=7, now=T0 + timedelta(seconds=1))
    assert wake1 is True and s.runs.find_by_dedup_key("rule:guarded:1").status == "queued"
    reply2, wake2 = s.engine.confirm_decision(2, "approve", user_id=7, now=T0 + timedelta(seconds=2))
    assert "уже выполняется" in reply2 and wake2 is False
    assert s.confirmations.get(2).status == DENIED
    second = s.runs.find_by_dedup_key("rule:guarded:2")
    assert second.status == "cancelled" and second.error == "already_running"
    denied = [row for row in actions(s) if row[0] == "rule.confirm_denied"][-1]
    assert denied[:5] == ("rule.confirm_denied", "user", "7", "guarded", "denied")
    assert denied[5] == "already_running" and denied[6] == second.id
    assert any(row[0] == "rule.already_running" and row[4] == "already_running"
               for row in actions(s))
    assert len([run for run in s.runs.list() if run.status == "queued"]) == 1

    rate_yaml = """rules:
  - id: limited
    mode: confirm
    limits: {max_runs: 1, per: 1h}
    when: {event: monitor.state_changed, match: {monitor_id: disk-root}}
    steps: [{name: notify, tool: notify, args: {text: hi}}]
"""
    s2 = build(tmp_path / "rate", rate_yaml)
    s2.engine.handle_event(event(1))
    with s2.db.transaction():
        s2.runs.create(def_type="rule", def_id="limited", trigger_type="event", created_at=T0,
                       status="succeeded", started_at=T0 + timedelta(minutes=1))
    reply, wake = s2.engine.confirm_decision(1, "approve", user_id=7, now=T0 + timedelta(minutes=2))
    assert "лимит" in reply and wake is False
    assert s2.confirmations.get(1).status == DENIED
    run = s2.runs.find_by_dedup_key("rule:limited:1")
    assert run.status == "cancelled" and run.error == "rate_limited"
    assert any(row[0] == "rule.confirm_denied" and row[5] == "rate_limited" for row in actions(s2))
    assert any(row[0] == "rule.rate_limited" and row[4] == "rate_limited" for row in actions(s2))
    assert any(item[0] == "desktop" and "превышен лимит" in item[1]["text"] for item in msgs(s2))


def test_enable_rejects_rule_disabled_in_configuration(tmp_path):
    yaml = AUTO + """  - id: quiet
    enabled: false
    when: {event: monitor.state_changed}
    steps: [{tool: notify, args: {text: quiet}}]
"""
    s = build(tmp_path, yaml)
    with s.db.transaction():
        s.definitions.disable("rule", "quiet")
    assert s.engine.enable_rule("quiet", actor="user", actor_id="42") is False
    assert s.definitions.get("rule", "quiet").disabled is True
    assert not any(row[0] == "rule.enable" for row in actions(s))


def test_confirm_without_telegram_fails_closed_with_cancelled_run(tmp_path):
    yaml = AUTO.replace("    when:", "    mode: confirm\n    when:")
    s = build(tmp_path, yaml, telegram=False)
    s.engine.handle_event(event(4))
    assert s.confirmations.get(1) is None
    assert msgs(s) == [] and s.wakes["outbox"] == 0
    run = s.runs.find_by_dedup_key("rule:disk-cleanup:4")
    assert run.status == "cancelled" and run.error == "telegram unavailable"
    assert actions(s) == [(
        "rule.confirm_unavailable", "rule", "disk-cleanup", "disk-cleanup", "denied",
        "telegram unavailable", run.id)]


def test_approve_revalidates_rule_disabled_and_dry_run(tmp_path):
    yaml = AUTO.replace("    when:", "    mode: confirm\n    when:")
    # rule removed by reload before approval
    s = build(tmp_path / "gone", yaml)
    s.engine.handle_event(event(1))
    (s.config_dir / "rules.yaml").write_text("rules: []\n")
    snapshot = s.loader.reload()
    s.engine.reload(snapshot)
    reply, wake = s.engine.confirm_decision(1, "approve", user_id=7, now=T0 + timedelta(seconds=1))
    assert "недоступно" in reply and wake is False
    assert s.confirmations.get(1).status == DENIED
    run = s.runs.find_by_dedup_key("rule:disk-cleanup:1")
    assert run.status == "cancelled" and run.error == "rule unavailable"
    assert actions(s)[-1][:5] == ("rule.confirm_denied", "user", "7", "disk-cleanup", "denied")
    assert actions(s)[-1][5] == "rule_unavailable"

    # rule disabled by the breaker before the click
    s2 = build(tmp_path / "disabled", yaml)
    s2.engine.handle_event(event(1))
    with s2.db.transaction():
        s2.definitions.disable("rule", "disk-cleanup")
    reply, wake = s2.engine.confirm_decision(1, "approve", user_id=7, now=T0 + timedelta(seconds=1))
    assert "отключено" in reply and wake is False
    assert s2.runs.find_by_dedup_key("rule:disk-cleanup:1").error.startswith("disabled")
    assert actions(s2)[-1][5] == "rule_disabled"

    # global dry_run enabled before the click makes a dry_run run instead of executing
    s3 = build(tmp_path / "dry", yaml)
    s3.engine.handle_event(event(1))
    (s3.config_dir / "policy.yaml").write_text(POLICY + "defaults:\n  dry_run: true\n")
    s3.engine.reload(s3.loader.reload())
    reply, wake = s3.engine.confirm_decision(1, "approve", user_id=7, now=T0 + timedelta(seconds=1))
    assert "dry_run" in reply and wake is False
    run = s3.runs.find_by_dedup_key("rule:disk-cleanup:1")
    assert run.status == "dry_run" and s3.runs.steps(run.id)[0].status == "dry_run"
    decided_dry = s3.confirmations.get(1)
    assert decided_dry.status == APPROVED and decided_dry.resolved_at == T0 + timedelta(seconds=1)
    assert actions(s3)[-1][:6] == (
        "rule.confirm_approved", "user", "7", "disk-cleanup", "ok", "dry_run")

    # duplicate run for the same event blocks approval
    s4 = build(tmp_path / "dupe", yaml)
    s4.engine.handle_event(event(1))
    with s4.db.transaction():
        s4.runs.create(def_type="rule", def_id="disk-cleanup", trigger_type="event", created_at=T0,
                       dedup_key="rule:disk-cleanup:1", status="cancelled", finished_at=T0)
    reply, wake = s4.engine.confirm_decision(1, "approve", user_id=7, now=T0 + timedelta(seconds=1))
    assert "уже был" in reply and wake is False
    assert actions(s4)[-1][5] == "duplicate"


def test_rules_views_disable_and_reload_keeps_breaker_state(tmp_path):
    s = build(tmp_path, AUTO + """  - id: second
    when: {event: monitor.state_changed}
    steps: [{tool: notify, args: {text: "2"}}]
""")
    views = s.engine.list_rules()
    assert [item["id"] for item in views] == ["disk-cleanup", "second"]
    first = views[0]
    assert first["enabled"] is True and first["mode"] == "auto" and first["disabled"] is False
    assert first["limits"] == {"max_runs": 5, "per": "1h", "max_consecutive_failures": 3}
    assert first["timeout"] == "10m" and first["consecutive_failures"] == 0
    assert first["steps"][0]["name"] == "notify-start" and first["steps"][0]["tool"] == "notify"
    assert first["when"] == {"event": "monitor.state_changed",
                            "match": {"monitor_id": "disk-root", "state": "crit"}}
    assert s.engine.rule_view("missing") is None

    assert s.engine.disable_rule("disk-cleanup", actor="user", actor_id="user") is True
    view = s.engine.rule_view("disk-cleanup")
    assert view["disabled"] is True and view["disabled_reason"] == DISABLED_MANUALLY
    assert actions(s)[-1][:5] == ("rule.disable", "user", "user", "disk-cleanup", "ok")
    with s.db.transaction():
        s.definitions.record_failure("rule", "second", now=T0, max_failures=3)
        s.definitions.record_failure("rule", "second", now=T0, max_failures=3)
        s.definitions.record_failure("rule", "second", now=T0, max_failures=3)
    details = s.engine.rule_view("second")
    assert details["disabled"] is True and details["disabled_reason"] == "consecutive_failures"
    assert details["consecutive_failures"] == 3
    (s.config_dir / "rules.yaml").write_text(
        AUTO + """  - id: second
    when: {event: monitor.state_changed}
    steps: [{tool: notify, args: {text: "changed"}}]
""")
    snapshot = s.loader.reload()
    s.engine.reload(snapshot)
    assert s.engine.rule_view("second")["disabled"] is True       # reload does not re-enable
    assert s.engine.enable_rule("second") is True
    assert s.engine.rule_view("second")["disabled"] is False
    assert s.engine.rule_view("second")["consecutive_failures"] == 0


def test_runs_list_get_and_audit_tail(tmp_path):
    s = build(tmp_path, AUTO)
    s.engine.handle_event(event(1))
    run = s.runs.list()[0]
    with s.db.transaction():
        s.runs.claim_next(T0)
        s.runs.insert_step(run_id=run.id, step_index=0, name="notify-start", tool="notify",
                           args={"text": "hi"}, status="dry_run", now=T0)
    listed = s.engine.list_runs()
    assert len(listed) == 1 and listed[0]["id"] == run.id and "steps" not in listed[0]
    assert listed[0]["def_type"] == "rule" and listed[0]["created_at"] == format_utc(T0)
    assert s.engine.get_run("missing") is None
    detailed = s.engine.get_run(run.id)
    assert detailed["steps"][0]["name"] == "notify-start" and detailed["steps"][0]["status"] == "dry_run"
    assert s.engine.list_runs(def_type="job") == []
    assert s.audit.tail(5)[0]["action"] == "rule.queued"


async def test_stage6_alert_storm_is_bounded_and_replayed_confirm_is_deduplicated(tmp_path):
    from assistantd.executor.service import RunExecutor

    yaml = AUTO.replace("    when:", "    limits: {max_runs: 2, per: 1h}\n    when:")
    s = build(tmp_path / "auto", yaml)
    executor = RunExecutor(db=s.db, snapshot_provider=lambda: s.snapshot,
                           outbox=s.outbox, audit=s.audit, config_dir=s.config_dir,
                           now=s.clock, desktop_enabled=lambda: True, telegram_enabled=lambda: True)
    for i in range(1, 501):
        s.engine.handle_event(event(i))
    assert len(s.runs.list()) == 1
    assert await executor.run_next()
    for i in range(501, 1001):
        s.engine.handle_event(event(i))
    assert await executor.run_next()
    for i in range(1001, 1501):
        s.engine.handle_event(event(i))
    assert not await executor.run_next()
    assert len(s.runs.list()) == 2
    assert all(r.status == "succeeded" for r in s.runs.list())
    assert len([item for item in msgs(s) if (item[2] or "").startswith("rule-rate:")]) == 2

    c = build(tmp_path / "confirm", AUTO.replace("    when:", "    mode: confirm\n    when:"))
    for _ in range(500):
        c.engine.handle_event(event(1))
    assert c.db.conn.execute("SELECT COUNT(*) FROM pending_confirmations").fetchone()[0] == 1
    assert len(msgs(c)) == 1
    assert c.engine.confirm_decision(1, "approve", user_id=7, now=T0)[1]
    assert not c.engine.confirm_decision(1, "approve", user_id=7, now=T0)[1]
    assert len(c.runs.list()) == 1

    # Distinct events can request confirmation, but cannot flood the user.
    bounded = build(tmp_path / "bounded", yaml.replace("    when:", "    mode: confirm\n    when:"))
    for i in range(500):
        bounded.engine.handle_event(event(i + 1))
    assert bounded.confirmations.count_live_rule_requests("disk-cleanup", T0) == 2
    assert len(msgs(bounded)) == 2
    assert bounded.engine.expire_confirmations(T0 + timedelta(minutes=10)) == 2
    assert msgs(bounded) == []  # obsolete approval buttons never sent after recovery
