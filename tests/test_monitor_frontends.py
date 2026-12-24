"""Monitor frontends: RPC methods, the CLI `monitors` command and Telegram `/monitors`."""

import json
from datetime import datetime, timezone

from assistantd.api import Api
from assistantd.audit import AuditLogger
from assistantd.channels.telegram_commands import (
    NO_MONITORS,
    USAGE,
    ParsedCommand,
    TelegramCommandHandler,
    parse_command,
)
from assistantd.cli import main
from assistantd.config.loader import ConfigLoader
from assistantd.reminders import ReminderService
from assistantd.rpc import RpcDispatcher
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo
from assistantd.store.processed import ProcessedRepo
from assistantd.store.reminders import ReminderRepo

T0 = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


class FakeMonitors:
    def __init__(self, views):
        self.items = list(views)
        self.asked = []

    def views(self):
        return list(self.items)

    def get_view(self, monitor_id):
        self.asked.append(monitor_id)
        for item in self.items:
            if item["id"] == monitor_id:
                return item
        return None


def build_api(tmp_path, monitors=None):
    clock = Clock()
    db = Database(tmp_path / "s.db")
    db.open()
    apply_migrations(db.conn)
    loader = ConfigLoader(tmp_path, clock=clock)
    loader.load_initial()
    outbox = OutboxRepo(db)
    repo = ReminderRepo(db)
    audit = AuditLogger(db, now_fn=clock)
    reminders = ReminderService(
        db=db, repo=repo, outbox=outbox, desktop_enabled=lambda: True,
        telegram_enabled=lambda: True, now=clock, audit=audit)
    api = Api(version="0.1.0", started_at=T0, loader=loader, db=db, reminders=reminders, outbox=outbox,
              audit=audit, monitors=monitors, now=clock)
    dispatcher = RpcDispatcher()
    api.register(dispatcher)
    return dispatcher


async def call(dispatcher, method, params=None, id=1):
    raw = json.dumps({"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}})
    return json.loads(await dispatcher.handle_line(raw))


# --- RPC -------------------------------------------------------------------


async def test_monitors_methods_without_service_and_parameter_checks(tmp_path):
    d = build_api(tmp_path)
    assert (await call(d, "monitors.list"))["result"] == []
    assert (await call(d, "monitors.get", {"id": "disk-root"}))["error"] == {
        "code": -32001, "message": "monitor disk-root does not exist"}
    assert (await call(d, "monitors.list", {"verbose": True}))["error"]["code"] == -32602
    assert (await call(d, "monitors.get", {}))["error"]["code"] == -32602
    assert (await call(d, "monitors.get", {"id": ""}))["error"]["code"] == -32602
    assert (await call(d, "monitors.get", {"id": 5}))["error"]["code"] == -32602
    assert (await call(d, "monitors.get", {"id": "x", "extra": 1}))["error"]["code"] == -32602


async def test_monitors_methods_delegate_to_the_service(tmp_path):
    items = [
        {"id": "disk-root", "type": "disk_usage", "status": "warn", "value": 90.5},
        {"id": "web", "type": "http_check", "status": "ok", "value": True},
    ]
    fake = FakeMonitors(items)
    d = build_api(tmp_path, monitors=fake)
    assert (await call(d, "monitors.list"))["result"] == items
    assert (await call(d, "monitors.get", {"id": "web"}))["result"] == items[1]
    assert (await call(d, "monitors.get", {"id": "missing"}))["error"]["code"] == -32001
    assert fake.asked == ["web", "missing"]
    assert (await call(d, "system.status"))["result"]["counts"]["active_alerts"] == 0


# --- CLI -------------------------------------------------------------------


class ScriptedClient:
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def call(self, method, params=None, **kwargs):
        self.calls.append((method, params))
        answer = self.answers[method]
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_cli_monitors_prints_states_and_empty(capsys):
    client = ScriptedClient({"monitors.list": [
        {"id": "disk-root", "status": "warn", "value": 90.5, "last_error": None},
        {"id": "web", "status": "crit", "value": False, "last_error": "Timeout"},
        {"id": "quiet", "status": "unknown", "value": None, "last_error": None},
    ]})
    assert main(["monitors"], client_factory=lambda: client) == 0
    assert client.calls == [("monitors.list", None)]
    assert capsys.readouterr().out.splitlines() == [
        "disk-root [warn] value=90.5",
        "web [crit] value=False error=Timeout",
        "quiet [unknown]",
    ]

    empty = ScriptedClient({"monitors.list": []})
    assert main(["monitors"], client_factory=lambda: empty) == 0
    assert capsys.readouterr().out == "no monitors\n"


def test_cli_monitors_error_maps_to_exit_code(capsys):
    from assistantd.cli import RpcCallError
    client = ScriptedClient({"monitors.list": RpcCallError(-32000, "busy")})
    assert main(["monitors"], client_factory=lambda: client) == 1
    assert "busy" in capsys.readouterr().err


# --- Telegram --------------------------------------------------------------


def test_parse_monitors_command():
    assert parse_command("/monitors") == ParsedCommand("monitors")
    assert parse_command("/MONITORS@some_bot") == ParsedCommand("monitors")
    assert parse_command("/monitors extra").kind == "unknown"
    assert "/monitors" in USAGE


def telegram_handler(tmp_path, **options):
    db = Database(tmp_path / "tg.db")
    db.open()
    apply_migrations(db.conn)
    repo, outbox = ReminderRepo(db), OutboxRepo(db)
    svc = ReminderService(db=db, repo=repo, outbox=outbox, desktop_enabled=lambda: True,
                          telegram_enabled=lambda: True, now=lambda: T0)
    handler = TelegramCommandHandler(
        db=db, reminders=svc, outbox=outbox, processed=ProcessedRepo(db), allowed_user_ids={1},
        status_provider=lambda: "STATUS", now=lambda: T0, **options)
    return handler, outbox


def last_reply(outbox):
    return outbox.due(T0)[-1].payload["text"]


async def test_telegram_monitors_lists_states(tmp_path):
    monitors = [
        {"id": "disk-root", "status": "warn", "value": 90.5},
        {"id": "web", "status": "unknown", "value": None, "last_error": "Error: line1\nline2"},
        {"id": "svc", "status": "ok", "value": True},
    ]
    handler, outbox = telegram_handler(tmp_path, monitors_provider=lambda: monitors)
    assert await handler.handle_update(
        update_id=1, user_id=1, chat_id=1, chat_type="private", text="/monitors") is True
    assert last_reply(outbox) == (
        "disk-root: warn (90.5)\nweb: unknown — Error: line1 line2\nsvc: ok (True)")
    assert outbox.due(T0)[-1].payload["chat_id"] == 1


async def test_telegram_monitors_empty_and_truncated(tmp_path):
    handler, outbox = telegram_handler(tmp_path)
    assert await handler.handle_update(
        update_id=1, user_id=1, chat_id=1, chat_type="private", text="/monitors") is True
    assert last_reply(outbox) == NO_MONITORS

    many = [{"id": f"m-{index:02d}", "status": "ok", "value": None} for index in range(32)]
    handler2, outbox2 = telegram_handler(tmp_path / "many", monitors_provider=lambda: many)
    assert await handler2.handle_update(
        update_id=2, user_id=1, chat_id=1, chat_type="private", text="/monitors") is True
    lines = last_reply(outbox2).splitlines()
    assert len(lines) == 31 and lines[0] == "m-00: ok" and lines[-1] == "… и ещё 2"
