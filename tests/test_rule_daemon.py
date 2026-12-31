"""Stage 3 acceptance through the real daemon: event -> rule -> chain, reload, dry-run, confirm, restart."""

import asyncio
import json
import os
import sqlite3
import time
from datetime import timedelta

from assistantd import daemon as daemon_module
from assistantd.channels.telegram_commands import TelegramCommandHandler
from assistantd.cli import ControlClient, main
from assistantd.daemon import Daemon
from assistantd.manual_run import ManualOutcome
from assistantd.paths import default_paths
from assistantd.store.confirmations import APPROVED, ConfirmationRepo
from assistantd.store.db import Database
from assistantd.store.runs import RunRepo
from assistantd.timeutil import format_utc, utc_now


class FakeTransport:
    def __init__(self):
        self.sent = []

    async def send(self, payload):
        self.sent.append(payload)


class FakeTelegram:
    made = []

    def __init__(self, *, token, allowed_user_ids, handler, meta, **options):
        self.token = token
        self.allowed_user_ids = set(allowed_user_ids)
        self.handler = handler
        self.meta = meta
        self.sent = []
        self.started = self.stopped = 0
        FakeTelegram.made.append(self)

    async def start(self):
        self.started += 1

    async def stop(self):
        self.stopped += 1

    async def check(self):
        return "assistant_bot"

    async def send(self, payload):
        self.sent.append(payload)


class FakeExecute:
    def __init__(self):
        self.calls = []
        self.outcome = ManualOutcome(exit_code=0, stdout="cleaned\n")
        self.handler = None
        self.cancelled = False
        self.started = asyncio.Event()

    async def __call__(self, argv, *, timeout_seconds, max_output, grace_seconds, unit=None):
        self.calls.append({"argv": list(argv), "timeout_seconds": timeout_seconds,
                           "max_output": max_output, "grace_seconds": grace_seconds, "unit": unit})
        self.started.set()
        if self.handler is not None:
            return await self.handler(argv, timeout_seconds=timeout_seconds, max_output=max_output)
        return self.outcome


def paths(tmp_path):
    return default_paths(env={"XDG_CONFIG_HOME": str(tmp_path / "c"),
                              "XDG_DATA_HOME": str(tmp_path / "d"),
                              "XDG_RUNTIME_DIR": str(tmp_path / "r")},
                         home=tmp_path, uid=os.getuid())


def write_config(p, *, policy_yaml="desktop:\n  enabled: true\n", monitors_yaml="", rules_yaml=""):
    p.config_dir.mkdir(parents=True, exist_ok=True)
    (p.config_dir / "policy.yaml").write_text(policy_yaml)
    if monitors_yaml:
        (p.config_dir / "monitors.yaml").write_text(monitors_yaml)
    if rules_yaml:
        (p.config_dir / "rules.yaml").write_text(rules_yaml)


def write_script(p, name="cleanup.sh"):
    target = p.config_dir / "scripts" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("#!/bin/sh\nexit 0\n")
    os.chmod(target, 0o755)
    return target


def write_secret(p, name, text):
    folder = p.config_dir / "secrets"
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    target = folder / name
    target.write_text(text)
    os.chmod(target, 0o600)
    return target


def age_file(path, seconds_ago):
    path.write_text("data")
    stamp = time.time() - seconds_ago
    os.utime(path, (stamp, stamp))
    return path


def db_rows(p, sql, params=()):
    con = sqlite3.connect(p.db_path)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


async def rpc(sock, method, params=None, id=1):
    reader, writer = await asyncio.open_unix_connection(str(sock))
    writer.write((json.dumps({"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}) + "\n").encode())
    await writer.drain()
    response = json.loads(await reader.readline())
    writer.close()
    await writer.wait_closed()
    return response


async def until(condition, seconds=5.0, what="the condition"):
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while True:
        result = condition()
        if result:
            return
        if loop.time() > end:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.01)


async def stopped(d):
    try:
        await asyncio.wait_for(d.stop(), 3.0)
    except TimeoutError:
        task = d._stop_task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        raise


CRIT_FILE = "/tmp/rule-daemon-backup.tar"
RULES = """rules:
  - id: disk-cleanup
    when:
      event: monitor.state_changed
      match: {monitor_id: backup, state: crit}
    steps:
      - name: notify-start
        tool: notify
        args: {text: "disk {event.value} — cleanup"}
      - name: cleanup
        tool: run_script
        args: {name: cleanup}
      - name: notify-done
        tool: notify
        args: {text: "done {steps.cleanup.exit_code}"}
"""
POLICY = """desktop:
  enabled: true
scripts:
  cleanup:
    path: scripts/cleanup.sh
    timeout: 30s
    sandbox:
      read_write_paths: ["/tmp"]
      memory_max: 256M
      cpu_quota: "50%"
"""


def crit_monitor(path):
    return f"""monitors:
  - id: backup
    type: file_age
    params: {{path: {json.dumps(str(path))}}}
    thresholds: {{warn: 1h, crit: 1h}}
    interval: 1h
    repeat_every: 0s
"""


async def test_disk_event_runs_cleanup_rule_once_with_script_and_notifications(tmp_path):
    p = paths(tmp_path)
    backup = age_file(tmp_path / "backup.tar", 7200)
    write_config(p, policy_yaml=POLICY, monitors_yaml=crit_monitor(backup), rules_yaml=RULES)
    write_script(p)
    fake = FakeExecute()
    tr = FakeTransport()
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None, rule_execute=fake)
    await d.start()
    try:
        def done():
            rows = db_rows(p, "SELECT status FROM runs WHERE def_id = 'disk-cleanup'")
            return rows and rows[0]["status"] == "succeeded"

        await until(done, what="the cleanup rule to succeed")
        # A monitor alert can contain "disk" before either rule notification
        # has been delivered. Wait for the two messages we actually assert.
        await until(lambda: any("cleanup" in item.get("text", "") and "disk " in item.get("text", "")
                                for item in tr.sent)
                    and any("done 0" in item.get("text", "") for item in tr.sent),
                    what="both rule notifications")
        runs = db_rows(p, "SELECT * FROM runs ORDER BY rowid")
        assert len(runs) == 1
        run = runs[0]
        assert (run["def_type"], run["def_id"], run["trigger_type"], run["status"]) == (
            "rule", "disk-cleanup", "event", "succeeded")
        assert run["dedup_key"] == f"rule:disk-cleanup:{run['trigger_event_id']}"
        assert run["trigger_event_id"] == db_rows(p, "SELECT id FROM events ORDER BY id LIMIT 1")[0][0]
        steps = db_rows(p, "SELECT * FROM run_steps WHERE run_id = ? ORDER BY step_index", (run["id"],))
        assert [(step["name"], step["status"], step["exit_code"]) for step in steps] == [
            ("notify-start", "succeeded", None),
            ("cleanup", "succeeded", 0),
            ("notify-done", "succeeded", None),
        ]
        assert json.loads(steps[2]["args_json"])["text"] == "done 0"
        assert len(fake.calls) == 1
        argv = fake.calls[0]["argv"]
        assert argv[:6] == ["systemd-run", "--user", "--quiet", "--pipe", "--wait", "--collect"]
        assert fake.calls[0]["unit"].startswith("assistantd-rule-")
        assert "ProtectSystem=strict" in argv and "MemoryMax=256M" in argv
        texts = [item.get("text", "") for item in tr.sent]
        assert any("cleanup" in text and "disk " in text for text in texts)
        assert any("done 0" in text for text in texts)
        assert len(db_rows(p, "SELECT id FROM runs WHERE def_id = 'disk-cleanup'")) == 1
        audit = [(row["action"], row["result"]) for row in db_rows(p, "SELECT * FROM audit_log ORDER BY id")]
        assert ("rule.queued", "ok") in audit and ("rule.run_script", "ok") in audit
        assert ("rule.notify", "ok") in audit
        states = db_rows(p, "SELECT disabled, consecutive_failures FROM definition_state "
                            "WHERE def_type = 'rule' AND def_id = 'disk-cleanup'")
        assert states and states[0]["disabled"] == 0 and states[0]["consecutive_failures"] == 0

        listed = (await rpc(p.socket_path, "rules.list"))["result"]
        assert listed[0]["id"] == "disk-cleanup" and listed[0]["disabled"] is False
        runs_rpc = (await rpc(p.socket_path, "runs.list"))["result"]
        assert runs_rpc[0]["id"] == run["id"] and runs_rpc[0]["status"] == "succeeded"
        got = (await rpc(p.socket_path, "runs.get", {"id": run["id"]}))["result"]
        assert len(got["steps"]) == 3

        assert await asyncio.to_thread(
            main, ["rules"], client_factory=lambda: ControlClient(p.socket_path)) == 0
        assert await asyncio.to_thread(
            main, ["runs"], client_factory=lambda: ControlClient(p.socket_path)) == 0
        assert await asyncio.to_thread(
            main, ["runs", run["id"]], client_factory=lambda: ControlClient(p.socket_path)) == 0
        assert await asyncio.to_thread(
            main, ["audit", "--limit", "5"], client_factory=lambda: ControlClient(p.socket_path)) == 0
    finally:
        await stopped(d)


async def test_global_dry_run_creates_dry_run_and_no_actions(tmp_path):
    p = paths(tmp_path)
    backup = age_file(tmp_path / "backup.tar", 7200)
    policy = POLICY + "defaults:\n  dry_run: true\n"
    write_config(p, policy_yaml=policy, monitors_yaml=crit_monitor(backup), rules_yaml=RULES)
    write_script(p)
    fake = FakeExecute()
    tr = FakeTransport()
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None, rule_execute=fake)
    await d.start()
    try:
        def dry():
            rows = db_rows(p, "SELECT status FROM runs WHERE def_id = 'disk-cleanup'")
            return rows and rows[0]["status"] == "dry_run"

        await until(dry, what="the dry-run record")
        run = db_rows(p, "SELECT * FROM runs WHERE def_id = 'disk-cleanup'")[0]
        steps = db_rows(p, "SELECT status FROM run_steps WHERE run_id = ?", (run["id"],))
        assert [step["status"] for step in steps] == ["dry_run", "dry_run", "dry_run"]
        assert fake.calls == []
        assert not any("done 0" in item.get("text", "") for item in tr.sent)
        assert not any("disk " in item.get("text", "") and "cleanup" in item.get("text", "")
                       for item in tr.sent)
        assert db_rows(p, "SELECT action FROM audit_log WHERE action = 'rule.dry_run'")
        assert db_rows(p, "SELECT id FROM runs WHERE def_id = 'disk-cleanup'")
    finally:
        await stopped(d)


async def test_reload_updates_rules_and_api_cli_still_work(tmp_path, capsys):
    p = paths(tmp_path)
    write_config(p, rules_yaml=AUTO)
    write_script(p)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        listed = (await rpc(p.socket_path, "rules.list"))["result"]
        assert [item["id"] for item in listed] == ["watch-disk"]
        (p.config_dir / "rules.yaml").write_text(AUTO.replace("watch-disk", "renamed"))
        answer = await rpc(p.socket_path, "config.reload")
        assert answer["result"]["reloaded"] is True
        listed = (await rpc(p.socket_path, "rules.list"))["result"]
        assert [item["id"] for item in listed] == ["renamed"]
        assert (await rpc(p.socket_path, "rules.disable", {"id": "renamed"}))["result"] == {"ok": True}
        assert (await rpc(p.socket_path, "rules.list"))["result"][0]["disabled"] is True
        code = await asyncio.to_thread(
            main, ["rules", "enable", "renamed"], client_factory=lambda: ControlClient(p.socket_path))
        assert code == 0
        assert (await rpc(p.socket_path, "rules.list"))["result"][0]["disabled"] is False
    finally:
        await stopped(d)


AUTO = """rules:
  - id: watch-disk
    when:
      event: monitor.state_changed
      match: {monitor_id: backup, state: crit}
    steps:
      - name: notify-start
        tool: notify
        args: {text: "hello {event.summary}"}
"""


async def test_confirm_rule_waits_for_button_and_approval_runs_through_daemon(tmp_path, monkeypatch):
    FakeTelegram.made = []
    monkeypatch.setattr(daemon_module, "TelegramChannel", FakeTelegram)
    p = paths(tmp_path)
    backup = age_file(tmp_path / "backup.tar", 7200)
    write_config(
        p,
        policy_yaml=("desktop:\n  enabled: false\ntelegram:\n  allowed_user_ids: [1]\n"
                     "scripts:\n  cleanup:\n    path: scripts/cleanup.sh\n    timeout: 30s\n"),
        monitors_yaml=crit_monitor(backup),
        rules_yaml=RULES.replace("  - id: disk-cleanup\n    when:", "  - id: disk-cleanup\n    mode: confirm\n    when:"),
    )
    write_script(p)
    write_secret(p, "telegram_token", "bot-token-one")
    fake = FakeExecute()
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None, rule_execute=fake)
    await d.start()
    try:
        def asked():
            rows = db_rows(p, "SELECT id, status FROM pending_confirmations")
            return rows and rows[0]["status"] == "pending"

        await until(asked, what="the rule confirmation request")
        await until(lambda: FakeTelegram.made and any(
            item.get("inline_keyboard") for item in FakeTelegram.made[0].sent),
            what="the confirmation message")
        assert db_rows(p, "SELECT id FROM runs WHERE def_id = 'disk-cleanup'") == []
        assert fake.calls == []
        channel = FakeTelegram.made[0]
        assert isinstance(channel.handler, TelegramCommandHandler)
        message = next(item for item in channel.sent if item.get("inline_keyboard"))
        button = message["inline_keyboard"][0][0]["callback_data"]
        assert button.startswith("confirm:")
        assert button.endswith(":approve")
        assert await channel.handler.handle_update(
            update_id=1, user_id=1, chat_id=1, chat_type="private", callback_data=button) is True

        def ran():
            rows = db_rows(p, "SELECT status FROM runs WHERE def_id = 'disk-cleanup'")
            return rows and rows[0]["status"] == "succeeded"

        await until(ran, what="the confirmed rule run")
        assert len(fake.calls) == 1
        final_confirmation = db_rows(p, "SELECT status, resolved_at FROM pending_confirmations")[0]
        assert final_confirmation["status"] == "approved" and final_confirmation["resolved_at"] is not None
        await until(lambda: any("done 0" in item.get("text", "") for item in channel.sent),
                    what="the rule notify step in the chat")
    finally:
        await stopped(d)


async def test_restart_interrupts_approved_rule_confirmation(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon_module, "SHUTDOWN_GRACE", 0.2)
    monkeypatch.setattr(daemon_module, "SHUTDOWN_CANCEL_WAIT", 0.2)
    FakeTelegram.made = []
    monkeypatch.setattr(daemon_module, "TelegramChannel", FakeTelegram)
    p = paths(tmp_path)
    backup = age_file(tmp_path / "backup.tar", 7200)
    write_config(
        p,
        policy_yaml=("desktop:\n  enabled: false\ntelegram:\n  allowed_user_ids: [1]\n"
                     "scripts:\n  cleanup:\n    path: scripts/cleanup.sh\n    timeout: 30s\n"),
        monitors_yaml=crit_monitor(backup),
        rules_yaml=RULES.replace("  - id: disk-cleanup\n    when:", "  - id: disk-cleanup\n    mode: confirm\n    when:"),
    )
    write_script(p)
    write_secret(p, "telegram_token", "bot-token-one")
    fake = FakeExecute()
    started = asyncio.Event()
    gate = asyncio.Event()

    async def hang(argv, **kw):
        started.set()
        try:
            await gate.wait()
        except asyncio.CancelledError:
            fake.cancelled = True
            raise
        return ManualOutcome(exit_code=0)

    fake.handler = hang
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None, rule_execute=fake)
    await d.start()
    try:
        await until(lambda: FakeTelegram.made and any(
            item.get("inline_keyboard") for item in FakeTelegram.made[0].sent),
            what="the confirmation message")
        channel = FakeTelegram.made[0]
        button = next(item for item in channel.sent if item.get("inline_keyboard"))[
            "inline_keyboard"][0][0]["callback_data"]
        assert await channel.handler.handle_update(
            update_id=1, user_id=1, chat_id=1, chat_type="private", callback_data=button) is True
        await until(started.is_set, what="the confirmed run to start")
        run = db_rows(p, "SELECT id, status FROM runs WHERE def_id = 'disk-cleanup'")[0]
        assert run["status"] == "running"
        pending = db_rows(p, "SELECT status, resolved_at FROM pending_confirmations")[0]
        assert pending["status"] == "approved" and pending["resolved_at"] is None
    finally:
        await stopped(d)
    gate.set()
    assert fake.cancelled is True
    assert db_rows(p, "SELECT status FROM runs WHERE id = ?", (run["id"],))[0]["status"] == "running"

    FakeTelegram.made = []
    d2 = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d2.start()
    try:
        await until(lambda: db_rows(
            p, "SELECT status FROM runs WHERE id = ?", (run["id"],))[0]["status"] == "interrupted",
            what="the interrupted rule run")
        await until(lambda: db_rows(
            p, "SELECT status, resolved_at FROM pending_confirmations")[0]["status"] == "expired",
            what="the interrupted rule confirmation")
        confirmation = db_rows(p, "SELECT status, resolved_at FROM pending_confirmations")[0]
        assert confirmation["status"] == "expired" and confirmation["resolved_at"] is not None
        audit = db_rows(
            p, "SELECT result, detail, run_id FROM audit_log "
               "WHERE action = 'rule.confirm_expired' ORDER BY id")
        assert audit and (audit[-1]["result"], audit[-1]["detail"], audit[-1]["run_id"]) == (
            "expired", "interrupted", run["id"])
        assert [row["id"] for row in db_rows(
            p, "SELECT id FROM runs WHERE def_id = 'disk-cleanup'")] == [run["id"]]
        await until(lambda: FakeTelegram.made and any(
            "исполнение прервано рестартом" in item.get("text", "")
            for item in FakeTelegram.made[0].sent),
            what="the interrupted confirmation chat notice")
    finally:
        await stopped(d2)


async def test_restart_interrupts_queued_confirmed_rule_run(tmp_path, monkeypatch):
    FakeTelegram.made = []
    monkeypatch.setattr(daemon_module, "TelegramChannel", FakeTelegram)
    p = paths(tmp_path)
    write_config(
        p,
        policy_yaml=("desktop:\n  enabled: false\ntelegram:\n  allowed_user_ids: [1]\n"
                     "scripts:\n  cleanup:\n    path: scripts/cleanup.sh\n    timeout: 30s\n"),
        rules_yaml=RULES.replace("  - id: disk-cleanup\n    when:", "  - id: disk-cleanup\n    mode: confirm\n    when:"),
    )
    write_script(p)
    write_secret(p, "telegram_token", "bot-token-one")
    p.data_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(p.data_dir, 0o700)
    now = utc_now()
    event_payload = {"monitor_id": "backup", "previous_state": "ok", "state": "crit", "value": 7200.0,
                     "summary": "disk full", "details": {"path": "/tmp/backup"}, "ts": format_utc(now)}
    db = Database(p.db_path)
    db.open()
    runs, confirmations = RunRepo(db), ConfirmationRepo(db)
    with db.transaction():
        run_id = runs.create(
            def_type="rule", def_id="disk-cleanup", trigger_type="event", trigger_event_id=1,
            dedup_key="rule:disk-cleanup:1", status="queued",
            params={"event": event_payload, "confirmation_id": 1, "rule_hash": "pinned"},
            created_at=now)
        confirmation_id = confirmations.create(
            kind="rule", def_type="rule", def_id="disk-cleanup",
            payload={"rule_id": "disk-cleanup", "event_id": 1, "event": event_payload,
                     "dedup_key": "rule:disk-cleanup:1", "rule_hash": "pinned"},
            channel="telegram", user_id=0, created_at=now, expires_at=now + timedelta(minutes=10))
        assert confirmation_id == 1 and confirmations.claim(confirmation_id, APPROVED, now=now) is True
    db.close()

    fake = FakeExecute()
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None, rule_execute=fake)
    await d.start()
    try:
        await until(lambda: db_rows(
            p, "SELECT status FROM runs WHERE id = ?", (run_id,))[0]["status"] == "interrupted",
            what="the queued run interrupted")
        await until(lambda: db_rows(
            p, "SELECT status FROM pending_confirmations WHERE id = 1")[0]["status"] == "expired",
            what="the queued confirmation interrupted")
        confirmation = db_rows(
            p, "SELECT status, resolved_at FROM pending_confirmations WHERE id = 1")[0]
        assert confirmation["status"] == "expired" and confirmation["resolved_at"] is not None
        audits = db_rows(
            p, "SELECT result, detail, run_id FROM audit_log "
               "WHERE action = 'rule.confirm_expired' ORDER BY id")
        assert audits and (audits[-1]["result"], audits[-1]["detail"], audits[-1]["run_id"]) == (
            "expired", "interrupted", run_id)
        assert fake.calls == []
        await until(lambda: FakeTelegram.made and any(
            "исполнение прервано рестартом" in item.get("text", "")
            for item in FakeTelegram.made[0].sent),
            what="the interrupted confirmation chat notice")
    finally:
        await stopped(d)


async def test_shutdown_cancels_running_rule_step_and_restart_marks_interrupted(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon_module, "SHUTDOWN_GRACE", 0.2)
    monkeypatch.setattr(daemon_module, "SHUTDOWN_CANCEL_WAIT", 0.2)
    p = paths(tmp_path)
    backup = age_file(tmp_path / "backup.tar", 7200)
    write_config(p, policy_yaml=POLICY, monitors_yaml=crit_monitor(backup), rules_yaml=RULES)
    write_script(p)
    fake = FakeExecute()
    started = asyncio.Event()
    gate = asyncio.Event()

    async def hang(argv, **kw):
        started.set()
        try:
            await gate.wait()
        except asyncio.CancelledError:
            fake.cancelled = True
            raise
        return ManualOutcome(exit_code=0)

    fake.handler = hang
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None, rule_execute=fake)
    await d.start()
    try:
        await until(started.is_set, what="the rule step to start")
        run = db_rows(p, "SELECT id, status FROM runs WHERE def_id = 'disk-cleanup'")[0]
        assert run["status"] == "running"
        began = time.monotonic()
    finally:
        await stopped(d)
    assert time.monotonic() - began < 2.0
    assert fake.cancelled is True
    assert db_rows(p, "SELECT status FROM runs WHERE id = ?", (run["id"],))[0]["status"] == "running"

    tr = FakeTransport()
    d2 = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d2.start()
    try:
        def interrupted():
            rows = db_rows(p, "SELECT status, error FROM runs WHERE id = ?", (run["id"],))
            return rows and rows[0]["status"] == "interrupted"

        await until(interrupted, what="the interrupted run recovery")
        row = db_rows(p, "SELECT status, error FROM runs WHERE id = ?", (run["id"],))[0]
        assert row["status"] == "interrupted" and row["error"] == "interrupted"
        step = db_rows(p, "SELECT status, error, finished_at FROM run_steps "
                          "WHERE run_id = ? AND name = 'cleanup'", (run["id"],))[0]
        assert step["status"] == "failed" and step["error"] == "interrupted" and step["finished_at"] is None
        await until(lambda: any("прервано запусков" in item.get("text", "") for item in tr.sent),
                    what="the interrupted runs alert")
    finally:
        await stopped(d2)
