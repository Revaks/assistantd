"""Stage 2 acceptance through the real daemon: monitors run, persist, alert, reload, doctor and Telegram."""

import asyncio
import json
import os
import sqlite3
import time
from types import SimpleNamespace

from assistantd import daemon as daemon_module
from assistantd.channels.telegram_commands import TelegramCommandHandler
from assistantd.cli import ControlClient, main
from assistantd.daemon import Daemon
from assistantd.monitors import checks as monitor_checks
from assistantd.monitors.checks import CheckResult, CommandResult
from assistantd.paths import default_paths

T0_DISK = 'monitors:\n  - id: disk-root\n    type: disk_usage\n    params: {path: /}\n' \
          '    thresholds: {warn: 1000, crit: 2000}\n    interval: 1h\n'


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


def paths(tmp_path):
    return default_paths(env={"XDG_CONFIG_HOME": str(tmp_path / "c"),
                              "XDG_DATA_HOME": str(tmp_path / "d"),
                              "XDG_RUNTIME_DIR": str(tmp_path / "r")},
                         home=tmp_path, uid=os.getuid())


def write_config(p, monitors_yaml, policy_yaml=""):
    p.config_dir.mkdir(parents=True, exist_ok=True)
    (p.config_dir / "monitors.yaml").write_text(monitors_yaml)
    if policy_yaml:
        (p.config_dir / "policy.yaml").write_text(policy_yaml)


def write_secret(p, name, text):
    folder = p.config_dir / "secrets"
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    target = folder / name
    target.write_text(text)
    os.chmod(target, 0o600)


def age_file(path, seconds_ago):
    path.write_text("data")
    stamp = time.time() - seconds_ago
    os.utime(path, (stamp, stamp))
    return path


def file_age_monitor(monitor_id, path, *, interval="1h"):
    return (
        f"  - id: {monitor_id}\n"
        f"    type: file_age\n"
        f"    params: {{path: {json.dumps(str(path))}}}\n"
        f"    thresholds: {{warn: 1h, crit: 1d}}\n"
        f"    interval: {interval}\n"
        f"    repeat_every: 0s\n"
    )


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
        if asyncio.iscoroutine(result):
            result.close()
            raise AssertionError("until() needs a synchronous condition")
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


# --- acceptance ------------------------------------------------------------


async def test_monitor_state_alert_cli_api_and_restart_persistence(tmp_path, capsys):
    p = paths(tmp_path)
    backup = age_file(tmp_path / "backup.tar", 7200)
    write_config(p, "monitors:\n" + file_age_monitor("backup", backup))
    tr = FakeTransport()
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d.start()
    try:
        def warn_recorded():
            rows = db_rows(p, "SELECT status, value_json FROM monitor_state WHERE monitor_id = 'backup'")
            return rows and rows[0]["status"] == "warn"

        await until(warn_recorded, what="the backup monitor to become warn")
        await until(lambda: tr.sent, what="the monitor alert to be delivered")
        alert = tr.sent[0]
        assert alert["severity"] == "warning"
        assert "backup" in alert["text"] and "warn" in alert["text"] and "возраст" in alert["text"]

        row = db_rows(p, "SELECT * FROM monitor_state WHERE monitor_id = 'backup'")[0]
        assert 7000 < json.loads(row["value_json"]) < 7400
        assert row["consecutive_errors"] == 0 and row["last_notified_level"] == "warn"
        events = db_rows(p, "SELECT type, payload_json FROM events ORDER BY id")
        assert len(events) == 1 and events[0]["type"] == "monitor.state_changed"
        payload = json.loads(events[0]["payload_json"])
        assert payload["monitor_id"] == "backup" and payload["previous_state"] == "unknown"
        assert payload["state"] == "warn" and payload["value"] == json.loads(row["value_json"])

        listed = (await rpc(p.socket_path, "monitors.list"))["result"]
        assert len(listed) == 1 and listed[0]["id"] == "backup"
        assert listed[0]["type"] == "file_age" and listed[0]["status"] == "warn"
        assert listed[0]["value"] == json.loads(row["value_json"])
        assert listed[0]["details"]["path"] == str(backup)
        got = (await rpc(p.socket_path, "monitors.get", {"id": "backup"}))["result"]
        assert got == listed[0]
        missing = await rpc(p.socket_path, "monitors.get", {"id": "nope"})
        assert missing["error"]["code"] == -32001
        status = (await rpc(p.socket_path, "system.status"))["result"]
        assert status["counts"]["active_alerts"] == 1

        code = await asyncio.to_thread(
            main, ["monitors"], client_factory=lambda: ControlClient(p.socket_path))
        assert code == 0
        output = capsys.readouterr().out
        assert "backup [warn] value=" in output

        old_since = row["since"]
        old_checked = row["last_checked_at"]
        old_notified = row["last_notified_at"]
    finally:
        await stopped(d)

    await asyncio.sleep(0.02)
    tr2 = FakeTransport()
    d2 = Daemon(p, outbox_transports={"desktop": tr2}, notify=lambda s: None)
    await d2.start()
    try:
        def checked_again():
            rows = db_rows(p, "SELECT last_checked_at FROM monitor_state WHERE monitor_id = 'backup'")
            return rows and rows[0]["last_checked_at"] > old_checked

        await until(checked_again, what="the monitor to be checked after restart")
        row = db_rows(p, "SELECT * FROM monitor_state WHERE monitor_id = 'backup'")[0]
        assert row["status"] == "warn" and row["since"] == old_since
        assert row["last_notified_at"] == old_notified
        assert len(db_rows(p, "SELECT id FROM events")) == 1       # same state: no new transition
        assert tr2.sent == []
    finally:
        await stopped(d2)


async def test_reload_keeps_resets_removes_and_schedules_monitors(tmp_path):
    p = paths(tmp_path)
    old_file = age_file(tmp_path / "old.log", 10)
    gone_file = age_file(tmp_path / "gone.log", 10)
    new_file = age_file(tmp_path / "new.log", 10)
    write_config(p, "monitors:\n" + file_age_monitor("old", old_file) + file_age_monitor("gone", gone_file))
    tr = FakeTransport()
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d.start()
    try:
        def both_ok():
            rows = db_rows(p, "SELECT monitor_id, status FROM monitor_state ORDER BY monitor_id")
            return [(row["monitor_id"], row["status"]) for row in rows] == [("gone", "ok"), ("old", "ok")]

        await until(both_ok, what="both initial monitors to be ok")
        assert len(db_rows(p, "SELECT id FROM events WHERE type = 'monitor.state_changed' "
                              "AND payload_json LIKE '%\"gone\"%'")) == 1
        old_checked = db_rows(p, "SELECT last_checked_at FROM monitor_state WHERE monitor_id = 'old'")[0][0]
        await asyncio.sleep(0.02)

        updated = (
            "monitors:\n"
            "  - id: old\n"
            "    type: disk_usage\n"
            "    params: {path: /}\n"
            "    thresholds: {warn: 1000, crit: 2000}\n"
            "    interval: 1h\n"
            + file_age_monitor("new", new_file)
        )
        (p.config_dir / "monitors.yaml").write_text(updated)
        answer = await rpc(p.socket_path, "config.reload")
        assert answer["result"]["reloaded"] is True

        def reloaded():
            old_rows = db_rows(p, "SELECT status, details_json FROM monitor_state WHERE monitor_id = 'old'")
            new_rows = db_rows(p, "SELECT status FROM monitor_state WHERE monitor_id = 'new'")
            if not old_rows or not new_rows:
                return False
            details = json.loads(old_rows[0]["details_json"])
            return (old_rows[0]["status"] == "ok" and new_rows[0]["status"] == "ok"
                    and details.get("path") == "/")

        await until(reloaded, what="the reloaded monitors to be checked")
        assert db_rows(p, "SELECT monitor_id FROM monitor_state WHERE monitor_id = 'gone'") == []
        audits = db_rows(p, "SELECT actor, action, target, result, detail FROM audit_log "
                            "WHERE action LIKE 'monitor.%' ORDER BY id")
        assert [(row["actor"], row["action"], row["target"], row["result"], row["detail"]) for row in audits] == [
            ("system", "monitor.removed", "gone", "ok", "removed"),
            ("system", "monitor.reset", "old", "ok", "type changed: file_age -> disk_usage"),
        ]
        # event history of the removed monitor stays
        assert db_rows(p, "SELECT id FROM events WHERE type = 'monitor.state_changed' "
                          "AND payload_json LIKE '%\"gone\"%'")
        listed = (await rpc(p.socket_path, "monitors.list"))["result"]
        assert [item["id"] for item in listed] == ["old", "new"]
        assert [item["type"] for item in listed] == ["disk_usage", "file_age"]
        old_after = db_rows(p, "SELECT last_checked_at FROM monitor_state WHERE monitor_id = 'old'")[0][0]
        assert old_after > old_checked
    finally:
        await stopped(d)


# --- doctor ----------------------------------------------------------------


BASELINE_CHECKS = ["config", "database", "scripts", "api_token", "http_server", "telegram", "desktop", "outbox", "socket", "workers", "recent_errors"]
ALL_MONITOR_TYPES = """monitors:
  - id: journal
    type: journal_errors
    params: {}
    thresholds: {warn: 2, crit: 5}
  - id: temp
    type: temperature
    params: {}
    thresholds: {warn: 70, crit: 90}
  - id: battery
    type: battery
    thresholds: {warn: 30, crit: 10}
  - id: ping
    type: ping_check
    params: {host: 192.168.1.1}
  - id: tail
    type: tailscale_status
    params: {}
  - id: ups
    type: ups_nut
    params: {ups: ups}
    thresholds: {warn: 40, crit: 20}
"""


async def test_doctor_checks_journal_sensors_ping_and_tailscale_when_configured(tmp_path, monkeypatch):
    p = paths(tmp_path)
    write_config(p, ALL_MONITOR_TYPES, policy_yaml="desktop:\n  enabled: false\n")
    calls = []
    secret = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"

    async def healthy_run(argv, timeout):
        calls.append(list(argv))
        if argv[0] == "journalctl":
            return CommandResult(0, '{"MESSAGE":"x"}\n', "")
        if argv[0] == "ping":
            return CommandResult(0, "time=1.2 ms\n", "")
        if argv[0] == "tailscale":
            return CommandResult(0, json.dumps({"BackendState": "Running", "Peer": {}}), "")
        if argv[0].endswith("upsc"):
            return CommandResult(0, "ups.status: OL\nbattery.charge: 100\nups.load: 10\n", "")
        raise AssertionError(argv)

    monkeypatch.setattr(monitor_checks, "run_command", healthy_run)
    real_which = daemon_module.shutil.which
    monkeypatch.setattr(daemon_module.shutil, "which",
                        lambda name: "/test/bin/upsc" if name == "upsc" else real_which(name))
    monkeypatch.setattr(monitor_checks.psutil, "sensors_temperatures",
                        lambda: {"coretemp": [SimpleNamespace(label="Package id 0", current=50.0)]})
    monkeypatch.setattr(monitor_checks.psutil, "sensors_battery",
                        lambda: SimpleNamespace(percent=80.0, power_plugged=True))
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        checks = await d.run_doctor()
        assert [check["name"] for check in checks] == BASELINE_CHECKS + ["journal", "sensors", "ping", "tailscale",
                                                                           "ups_nut"]
        by_name = {check["name"]: check for check in checks}
        assert all(check["ok"] for check in checks), checks
        assert by_name["journal"]["detail"] == "system journal readable"
        assert "temperature sensors ok" in by_name["sensors"]["detail"]
        assert "battery 80%" in by_name["sensors"]["detail"]
        assert by_name["ping"]["detail"] == "ping works"
        assert by_name["tailscale"]["detail"] == "state=Running"
        assert by_name["ups_nut"]["detail"] == "ups@127.0.0.1 ok"
        assert any(argv and argv[0] == "ping" for argv in calls)
        assert any(argv and argv[0] == "tailscale" for argv in calls)
        assert any(argv and argv[0].endswith("upsc") and argv[1] == "ups@127.0.0.1" for argv in calls)
        journal_args = [argv for argv in calls if argv and argv[0] == "journalctl"]
        assert journal_args and all("--system" in argv and "--quiet" not in argv for argv in journal_args)

        monkeypatch.setattr(monitor_checks.psutil, "sensors_battery",
                            lambda: SimpleNamespace(percent=None, power_plugged=True))
        checks = {check["name"]: check for check in await d.run_doctor()}
        assert checks["sensors"]["ok"] is False
        assert "battery percent unavailable" in checks["sensors"]["detail"]

        async def broken_run(argv, timeout):
            if argv[0] == "journalctl":
                return CommandResult(1, "", f"permission denied {secret}")
            if argv[0] == "ping":
                return CommandResult(2, "", "ping: socket: Operation not permitted")
            if argv[0] == "tailscale":
                return CommandResult(1, "", "not logged in")
            if argv[0].endswith("upsc"):
                return CommandResult(1, "", f"upsd unavailable {secret}")
            raise AssertionError(argv)

        monkeypatch.setattr(monitor_checks, "run_command", broken_run)
        monkeypatch.setattr(monitor_checks.psutil, "sensors_temperatures", lambda: {})
        monkeypatch.setattr(monitor_checks.psutil, "sensors_battery", lambda: None)
        checks = {check["name"]: check for check in await d.run_doctor()}
        assert checks["journal"]["ok"] is False
        assert "permission denied" in checks["journal"]["detail"] and secret not in checks["journal"]["detail"]
        assert "***" in checks["journal"]["detail"]
        assert checks["sensors"]["ok"] is False
        assert "temperature sensors unavailable" in checks["sensors"]["detail"]
        assert "battery not found" in checks["sensors"]["detail"]
        assert checks["ping"] == {"name": "ping", "ok": False, "detail": "ping: socket: Operation not permitted"}
        assert checks["tailscale"] == {"name": "tailscale", "ok": False, "detail": "not logged in"}
        assert checks["ups_nut"]["ok"] is False
        assert "upsd unavailable" in checks["ups_nut"]["detail"]
        assert secret not in checks["ups_nut"]["detail"] and "***" in checks["ups_nut"]["detail"]
        assert all(checks[name]["ok"] for name in BASELINE_CHECKS)
    finally:
        await stopped(d)


async def test_doctor_reports_missing_upsc(tmp_path, monkeypatch):
    p = paths(tmp_path)
    write_config(p, "monitors:\n  - id: ups\n    type: ups_nut\n", policy_yaml="desktop:\n  enabled: false\n")
    monkeypatch.setattr(daemon_module.shutil, "which", lambda name: None)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        checks = {check["name"]: check for check in await d.run_doctor()}
        assert checks["ups_nut"]["ok"] is False and "upsc" in checks["ups_nut"]["detail"]
    finally:
        await stopped(d)


async def test_doctor_journal_hint_on_stderr_is_not_readable(tmp_path, monkeypatch):
    p = paths(tmp_path)
    write_config(p, "monitors:\n  - id: journal\n    type: journal_errors\n    params: {}\n"
                    "    thresholds: {warn: 1, crit: 2}\n", policy_yaml="desktop:\n  enabled: false\n")
    secret = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"

    async def run(argv, timeout):
        if argv[0] == "journalctl":
            return CommandResult(0, "", f"Hint: You are currently not seeing messages from other users and the system. {secret}")
        raise AssertionError(argv)

    monkeypatch.setattr(monitor_checks, "run_command", run)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        checks = {check["name"]: check for check in await d.run_doctor()}
        assert checks["journal"]["ok"] is False
        assert "not seeing messages" in checks["journal"]["detail"]
        assert secret not in checks["journal"]["detail"] and "***" in checks["journal"]["detail"]
    finally:
        await stopped(d)


async def test_shutdown_cancels_monitor_check_in_flight(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon_module, "SHUTDOWN_GRACE", 0.2)
    monkeypatch.setattr(daemon_module, "SHUTDOWN_CANCEL_WAIT", 0.2)
    p = paths(tmp_path)
    write_config(p, T0_DISK, policy_yaml="desktop:\n  enabled: false\n")
    started = asyncio.Event()

    async def slow(monitor, context):
        started.set()
        await asyncio.sleep(30)
        return CheckResult(OK, 1.0, "late")

    monkeypatch.setattr(monitor_checks, "run_check", slow)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        await until(started.is_set, what="the monitor check to start")
        began = time.monotonic()
    finally:
        await stopped(d)
    assert time.monotonic() - began < 2.0
    assert db_rows(p, "SELECT monitor_id FROM monitor_state") == []
    assert db_rows(p, "SELECT id FROM events") == []


async def test_doctor_adds_no_monitor_checks_for_other_types(tmp_path):
    p = paths(tmp_path)
    write_config(p, T0_DISK, policy_yaml="desktop:\n  enabled: false\n")
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        checks = await d.run_doctor()
        assert [check["name"] for check in checks] == BASELINE_CHECKS
        assert all(check["ok"] for check in checks)
    finally:
        await stopped(d)


# --- Telegram wiring -------------------------------------------------------


async def test_telegram_monitors_command_through_the_daemon(tmp_path, monkeypatch):
    FakeTelegram.made = []
    monkeypatch.setattr(daemon_module, "TelegramChannel", FakeTelegram)
    p = paths(tmp_path)
    fresh = age_file(tmp_path / "fresh.log", 10)
    write_config(p, "monitors:\n" + file_age_monitor("backup", fresh),
                 policy_yaml="desktop:\n  enabled: false\ntelegram:\n  allowed_user_ids: [1]\n")
    write_secret(p, "telegram_token", "bot-token-one")
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        def monitor_ok():
            rows = db_rows(p, "SELECT status FROM monitor_state WHERE monitor_id = 'backup'")
            return rows and rows[0]["status"] == "ok"

        await until(monitor_ok, what="the backup monitor to be ok")
        channel = FakeTelegram.made[0]
        assert isinstance(channel.handler, TelegramCommandHandler)
        assert await channel.handler.handle_update(
            update_id=1, user_id=1, chat_id=1, chat_type="private", text="/monitors") is True
        await until(lambda: any(item.get("chat_id") == 1 and str(item.get("text", "")).startswith("backup: ok")
                                for item in channel.sent),
                    what="the /monitors reply to be sent")
        reply = next(item for item in channel.sent
                     if item.get("chat_id") == 1 and str(item.get("text", "")).startswith("backup: ok"))
        assert reply["chat_id"] == 1
    finally:
        await stopped(d)
