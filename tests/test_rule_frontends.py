"""Rules/runs/audit API, CLI and Telegram frontends (spec §10.1, §10.2, §12.3)."""

import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from assistantd.api import Api
from assistantd.audit import AuditLogger
from assistantd.bus import Event
from assistantd.channels.telegram_commands import (
    NO_RULES,
    NO_RUNS,
    UNKNOWN_BUTTON,
    USAGE,
    ParsedCommand,
    TelegramCommandHandler,
    parse_command,
)
from assistantd.cli import main
from assistantd.config.loader import ConfigLoader
from assistantd.reminders import ReminderService
from assistantd.rpc import RpcDispatcher
from assistantd.rules.engine import RuleEngine
from assistantd.store.confirmations import APPROVED, DENIED, EXPIRED, ConfirmationRepo
from assistantd.store.db import Database
from assistantd.store.definitions import DefinitionStateRepo
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo
from assistantd.store.processed import ProcessedRepo
from assistantd.store.reminders import ReminderRepo
from assistantd.store.runs import RunRepo
from assistantd.timeutil import format_utc

T0 = datetime(2026, 12, 25, 9, 0, 0, tzinfo=timezone.utc)
EVENT = {
    "monitor_id": "disk-root", "previous_state": "ok", "state": "crit", "value": 96.0,
    "summary": "disk full", "details": {"path": "/"}, "ts": format_utc(T0),
}
POLICY = """desktop:
  enabled: false
scripts:
  cleanup:
    path: scripts/cleanup.sh
    timeout: 30s
"""
RULES = """rules:
  - id: disk-cleanup
    mode: confirm
    when:
      event: monitor.state_changed
      match: {monitor_id: disk-root, state: crit}
    steps:
      - name: notify-start
        tool: notify
        args: {text: "Диск {event.value}%"}
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
"""
AUTO_RULES = """rules:
  - id: disk-cleanup
    when:
      event: monitor.state_changed
      match: {monitor_id: disk-root}
    steps:
      - name: notify-start
        tool: notify
        args: {text: hi}
  - id: quiet-rule
    enabled: false
    when: {event: monitor.state_changed}
    steps: [{tool: notify, args: {text: "no"}}]
"""


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


def build(tmp_path, rules_yaml=RULES, *, with_rules=True):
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
    reminders = ReminderService(
        db=db, repo=ReminderRepo(db), outbox=outbox, desktop_enabled=lambda: False,
        telegram_enabled=lambda: True, now=clock, audit=audit)
    confirmations = ConfirmationRepo(db)
    runs = RunRepo(db)
    definitions = DefinitionStateRepo(db)
    wakes = {"outbox": 0, "run": 0}

    def on_outbox():
        wakes["outbox"] += 1

    def on_run():
        wakes["run"] += 1

    engine = RuleEngine(
        db=db, snapshot=snapshot, outbox=outbox, audit=audit, confirmations=confirmations, runs=runs,
        definitions=definitions, desktop_enabled=lambda: False, telegram_enabled=lambda: True,
        on_outbox=on_outbox, on_run=on_run, now=clock)
    api = Api(
        version="0.1.0", started_at=T0, loader=loader, db=db, reminders=reminders, outbox=outbox,
        audit=audit, rules=engine if with_rules else None, now=clock)
    dispatcher = RpcDispatcher()
    api.register(dispatcher)
    processed = ProcessedRepo(db)
    handler = TelegramCommandHandler(
        db=db, reminders=reminders, outbox=outbox, processed=processed, allowed_user_ids={1},
        status_provider=lambda: "STATUS", now=clock, on_change=on_run, confirmations=confirmations,
        audit=audit, rules=engine)
    return SimpleNamespace(
        config_dir=config_dir, loader=loader, snapshot=snapshot, db=db, clock=clock, outbox=outbox,
        audit=audit, reminders=reminders, confirmations=confirmations, runs=runs, definitions=definitions,
        wakes=wakes, engine=engine, api=api, dispatcher=dispatcher, handler=handler, processed=processed)


async def call(d, method, params=None, id=1):
    raw = json.dumps({"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}})
    return json.loads(await d.handle_line(raw))


def event(event_id=1, payload=None):
    data = dict(EVENT)
    if payload:
        data.update(payload)
    return Event(id=event_id, type="monitor.state_changed", ts=T0, payload=data)


# --- RPC -------------------------------------------------------------------


async def test_rules_api_list_enable_disable_and_errors(tmp_path):
    s = build(tmp_path, AUTO_RULES)
    listed = (await call(s.dispatcher, "rules.list"))["result"]
    assert [item["id"] for item in listed] == ["disk-cleanup", "quiet-rule"]
    assert listed[0]["mode"] == "auto" and listed[0]["disabled"] is False
    assert listed[1]["enabled"] is False
    assert (await call(s.dispatcher, "rules.disable", {"id": "disk-cleanup"}))["result"] == {"ok": True}
    assert s.definitions.get("rule", "disk-cleanup").disabled is True
    assert (await call(s.dispatcher, "rules.list"))["result"][0]["disabled"] is True
    assert (await call(s.dispatcher, "rules.enable", {"id": "disk-cleanup"}))["result"] == {"ok": True}
    assert s.definitions.get("rule", "disk-cleanup").disabled is False
    assert (await call(s.dispatcher, "rules.enable", {"id": "missing"}))["error"]["code"] == -32001
    assert (await call(s.dispatcher, "rules.disable", {"id": "missing"}))["error"]["message"] == (
        "rule missing does not exist")
    config_disabled = await call(s.dispatcher, "rules.enable", {"id": "quiet-rule"})
    assert config_disabled["error"]["code"] == -32002
    assert "disabled in configuration" in config_disabled["error"]["message"]
    assert s.definitions.get("rule", "quiet-rule") is None
    for params in ({"bogus": 1}, {"id": 5}, {"id": ""}):
        assert (await call(s.dispatcher, "rules.enable", params))["error"]["code"] == -32602
    assert (await call(s.dispatcher, "rules.list", {"x": 1}))["error"]["code"] == -32602
    rows = s.audit.tail(10)
    assert [row["action"] for row in rows[:2]] == ["rule.enable", "rule.disable"]
    assert rows[0]["actor"] == "user" and rows[0]["actor_id"] == "user"


async def test_rules_api_without_engine(tmp_path):
    s = build(tmp_path, AUTO_RULES, with_rules=False)
    assert (await call(s.dispatcher, "rules.list"))["result"] == []
    assert (await call(s.dispatcher, "rules.enable", {"id": "disk-cleanup"}))["error"]["code"] == -32001
    assert (await call(s.dispatcher, "runs.list"))["result"] == []
    assert (await call(s.dispatcher, "runs.get", {"id": "x"}))["error"]["code"] == -32001


async def test_runs_api_lists_filters_and_gets_steps(tmp_path):
    s = build(tmp_path, AUTO_RULES)
    s.engine.handle_event(event(1))
    run = s.runs.list()[0]
    with s.db.transaction():
        s.runs.claim_next(T0)
        s.runs.insert_step(run_id=run.id, step_index=0, name="notify-start", tool="notify",
                           args={"text": "hi"}, status="dry_run", now=T0)
    listed = (await call(s.dispatcher, "runs.list"))["result"]
    assert len(listed) == 1 and listed[0]["id"] == run.id and "steps" not in listed[0]
    assert listed[0]["def_type"] == "rule" and listed[0]["def_id"] == "disk-cleanup"
    assert listed[0]["created_at"] == format_utc(T0)
    assert (await call(s.dispatcher, "runs.list", {"def_type": "rule", "def_id": "disk-cleanup"}))["result"] == listed
    assert (await call(s.dispatcher, "runs.list", {"def_type": "job"}))["result"] == []
    assert (await call(s.dispatcher, "runs.list", {"limit": 1}))["result"] == listed
    got = (await call(s.dispatcher, "runs.get", {"id": run.id}))["result"]
    assert got["steps"][0]["name"] == "notify-start" and got["steps"][0]["status"] == "dry_run"
    assert (await call(s.dispatcher, "runs.get", {"id": "missing"}))["error"]["code"] == -32001
    for params in ({"limit": 0}, {"limit": 501}, {"limit": "5"}, {"limit": True}, {"def_type": "nope"}, {}):
        assert (await call(s.dispatcher, "runs.get", params))["error"]["code"] == -32602
    for params in ({"limit": 0}, {"limit": 501}, {"limit": "5"}, {"def_type": "nope"}, {"extra": 1}):
        assert (await call(s.dispatcher, "runs.list", params))["error"]["code"] == -32602


async def test_audit_tail_api(tmp_path):
    s = build(tmp_path, AUTO_RULES)
    s.engine.handle_event(event(1))
    rows = (await call(s.dispatcher, "audit.tail", {"limit": 1}))["result"]
    assert len(rows) == 1 and rows[0]["action"] == "rule.queued"
    assert rows[0]["actor"] == "rule" and rows[0]["actor_id"] == "disk-cleanup"
    assert rows[0]["args"] == {} and rows[0]["run_id"] == s.runs.list()[0].id
    assert len((await call(s.dispatcher, "audit.tail"))["result"]) == 1
    for params in ({"limit": 0}, {"limit": 501}, {"limit": "5"}, {"x": 1}):
        assert (await call(s.dispatcher, "audit.tail", params))["error"]["code"] == -32602


# --- CLI -------------------------------------------------------------------


class ScriptedClient:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def call(self, method, params=None, **kwargs):
        self.calls.append((method, params))
        answer = self.answers[method]
        if isinstance(answer, Exception):
            raise answer
        return answer


RULES_VIEW = [
    {"id": "disk-cleanup", "enabled": True, "disabled": False, "disabled_reason": None, "mode": "auto",
     "consecutive_failures": 0},
    {"id": "broken", "enabled": True, "disabled": True, "disabled_reason": "consecutive_failures",
     "mode": "confirm", "consecutive_failures": 3},
    {"id": "off", "enabled": False, "disabled": False, "disabled_reason": None, "mode": "dry_run",
     "consecutive_failures": 0},
]


def test_cli_rules_list_and_toggle(capsys):
    client = ScriptedClient({"rules.list": RULES_VIEW, "rules.enable": {"ok": True},
                             "rules.disable": {"ok": True}})
    assert main(["rules"], client_factory=lambda: client) == 0
    assert client.calls == [("rules.list", None)]
    assert capsys.readouterr().out.splitlines() == [
        "disk-cleanup [enabled] mode=auto failures=0",
        "broken [disabled(consecutive_failures)] mode=confirm failures=3",
        "off [disabled(config)] mode=dry_run failures=0",
    ]
    assert main(["rules", "list"], client_factory=lambda: client) == 0
    capsys.readouterr()
    assert main(["rules", "enable", "disk-cleanup"], client_factory=lambda: client) == 0
    assert client.calls[-1] == ("rules.enable", {"id": "disk-cleanup"})
    assert capsys.readouterr().out == "ok\n"
    assert main(["rules", "disable", "disk-cleanup"], client_factory=lambda: client) == 0
    assert client.calls[-1] == ("rules.disable", {"id": "disk-cleanup"})
    capsys.readouterr()
    empty = ScriptedClient({"rules.list": []})
    assert main(["rules"], client_factory=lambda: empty) == 0
    assert capsys.readouterr().out == "no rules\n"


def test_cli_runs_list_and_show(capsys):
    run = {"id": "run-1", "status": "failed", "def_type": "rule", "def_id": "disk-cleanup", "error": "exit 2",
           "steps": [
               {"step_index": 0, "name": "cleanup", "tool": "run_script", "status": "failed",
                "exit_code": 2, "error": "exit 2"},
               {"step_index": 1, "name": "after", "tool": "notify", "status": "skipped", "error": None}]}
    client = ScriptedClient({"runs.list": [run], "runs.get": run})
    assert main(["runs", "--limit", "5"], client_factory=lambda: client) == 0
    assert client.calls[-1] == ("runs.list", {"limit": 5})
    assert capsys.readouterr().out == "run-1 [failed] rule:disk-cleanup error=exit 2\n"
    assert main(["runs", "run-1"], client_factory=lambda: client) == 0
    assert client.calls[-1] == ("runs.get", {"id": "run-1"})
    assert capsys.readouterr().out.splitlines() == [
        "run-1 [failed] rule:disk-cleanup error=exit 2",
        "  #0 cleanup run_script [failed] exit=2 error=exit 2",
        "  #1 after notify [skipped]",
    ]
    empty = ScriptedClient({"runs.list": []})
    assert main(["runs"], client_factory=lambda: empty) == 0
    assert capsys.readouterr().out == "no runs\n"


def test_cli_audit_tail(capsys):
    rows = [
        {"ts": "2026-12-25T09:00:00.000Z", "actor": "rule", "actor_id": "disk-cleanup",
         "action": "rule.queued", "target": "disk-cleanup", "result": "ok", "detail": "run 1"},
        {"ts": "2026-12-25T09:00:01.000Z", "actor": "user", "actor_id": None,
         "action": "rule.enable", "target": "disk-cleanup", "result": "ok", "detail": None},
    ]
    client = ScriptedClient({"audit.tail": rows})
    assert main(["audit", "--limit", "10"], client_factory=lambda: client) == 0
    assert client.calls == [("audit.tail", {"limit": 10})]
    assert capsys.readouterr().out.splitlines() == [
        "2026-12-25T09:00:00.000Z rule disk-cleanup rule.queued disk-cleanup [ok] run 1",
        "2026-12-25T09:00:01.000Z user - rule.enable disk-cleanup [ok]",
    ]
    empty = ScriptedClient({"audit.tail": []})
    assert main(["audit"], client_factory=lambda: empty) == 0
    assert capsys.readouterr().out == "no audit rows\n"


# --- Telegram --------------------------------------------------------------


def test_parse_rules_and_runs_commands():
    assert parse_command("/rules") == ParsedCommand("rules")
    assert parse_command("/rules@bot enable disk-cleanup") == ParsedCommand("rules", text="enable disk-cleanup")
    assert parse_command("/runs") == ParsedCommand("runs")
    assert parse_command("/runs 5") == ParsedCommand("runs", text="5")
    assert parse_command("/rulesx") == ParsedCommand("unknown")
    assert "/rules" in USAGE and "/runs" in USAGE


async def send(s, update_id, text=None, callback_data=None, user_id=1, chat_id=1, chat_type="private"):
    return await s.handler.handle_update(update_id=update_id, user_id=user_id, chat_id=chat_id,
                                         chat_type=chat_type, text=text, callback_data=callback_data)


def replies(s):
    return [message.payload["text"] for message in s.outbox.due(s.clock.now + timedelta(seconds=1))]


async def test_telegram_rules_list_enable_disable_and_runs(tmp_path):
    s = build(tmp_path, AUTO_RULES)
    assert await send(s, 1, "/rules") is True
    assert replies(s)[-1] == (
        "disk-cleanup: enabled, mode=auto, failures=0\nquiet-rule: disabled(config), mode=auto, failures=0")
    assert await send(s, 2, "/rules disable disk-cleanup") is True
    assert "отключено" in replies(s)[-1]
    assert s.definitions.get("rule", "disk-cleanup").disabled is True
    assert await send(s, 3, "/rules enable disk-cleanup") is True
    assert "включено" in replies(s)[-1]
    assert s.definitions.get("rule", "disk-cleanup").disabled is False
    assert await send(s, 4, "/rules enable missing") is True
    assert "не найдено" in replies(s)[-1]
    assert await send(s, 11, "/rules enable quiet-rule") is True
    assert "отключено в конфигурации" in replies(s)[-1]
    assert s.definitions.get("rule", "quiet-rule") is None
    assert await send(s, 5, "/rules bogus") is True
    assert "Ошибка" in replies(s)[-1]

    assert await send(s, 6, "/runs") is True
    assert replies(s)[-1] == NO_RUNS
    s.engine.handle_event(event(1))
    run = s.runs.list()[0]
    assert await send(s, 7, "/runs 1") is True
    assert replies(s)[-1] == f"{run.id[:8]} [queued] rule:disk-cleanup"
    for update_id, arg in ((8, "0"), (9, "31"), (10, "x")):
        assert await send(s, update_id, f"/runs {arg}") is True
        assert "Ошибка" in replies(s)[-1]


async def test_telegram_without_rules_service(tmp_path):
    s = build(tmp_path, AUTO_RULES)
    s.handler._rules = None
    assert s.handler._rules_listing() == NO_RULES
    assert await send(s, 1, "/rules") is True
    assert replies(s)[-1] == NO_RULES
    assert await send(s, 2, "/runs") is True
    assert replies(s)[-1] == NO_RUNS
    assert await send(s, 3, callback_data="confirm:1:approve") is True
    assert replies(s)[-1] == UNKNOWN_BUTTON


async def test_telegram_confirm_buttons_approve_deny_and_expire(tmp_path):
    s = build(tmp_path, RULES)
    s.engine.handle_event(event(1))
    confirmation = s.confirmations.get(1)
    message = s.outbox.due(T0)[-1].payload
    assert message["inline_keyboard"][0][0]["callback_data"] == "confirm:1:approve"
    assert await send(s, 2, callback_data="confirm:1:approve") is True
    assert "Запускаю" in replies(s)[-1]
    assert s.confirmations.get(1).status == APPROVED
    assert s.runs.find_by_dedup_key("rule:disk-cleanup:1").status == "queued"
    assert s.wakes["run"] == 1
    # another click does not create a second run or wake the executor again
    assert await send(s, 3, callback_data="confirm:1:approve") is True
    assert "обработано" in replies(s)[-1]
    assert s.wakes["run"] == 1
    with s.db.transaction():
        assert s.runs.claim_next(T0) is not None
        s.runs.finish(s.runs.find_by_dedup_key("rule:disk-cleanup:1").id, "succeeded", now=T0)

    s.engine.handle_event(event(2))
    assert await send(s, 4, callback_data="confirm:2:deny") is True
    assert replies(s)[-1] == "❌ Отменено."
    assert s.confirmations.get(2).status == DENIED
    assert s.runs.find_by_dedup_key("rule:disk-cleanup:2").status == "cancelled"
    assert s.wakes["run"] == 1

    s.engine.handle_event(event(3))
    s.clock.now = T0 + timedelta(minutes=11)
    assert await send(s, 5, "/status") is True       # any incoming update expires overdue confirmations
    assert s.confirmations.get(3).status == EXPIRED
    assert s.runs.find_by_dedup_key("rule:disk-cleanup:3").status == "cancelled"
    assert s.runs.find_by_dedup_key("rule:disk-cleanup:3").error == "expired"
    assert await send(s, 6, callback_data="confirm:3:approve") is True
    assert "истекло" in replies(s)[-1]

    assert await send(s, 7, callback_data="confirm:999:approve") is True
    assert "не найдено" in replies(s)[-1]
    assert await send(s, 8, callback_data="confirm:x:approve") is True
    assert replies(s)[-1] == UNKNOWN_BUTTON
    # foreign users and group chats are ignored for rule buttons too
    assert await send(s, 9, callback_data="confirm:1:approve", user_id=2) is False
    assert await send(s, 10, callback_data="confirm:1:approve", chat_id=-5, chat_type="group") is False
    assert confirmation.id == 1
