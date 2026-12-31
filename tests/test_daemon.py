"""Daemon lifecycle (plan Task 14): the plan's tests verbatim, then the failure modes of the spec."""

import asyncio
import json
import logging
import os
import shutil
import signal
import socket
import sqlite3
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import ClientConnectorError, ClientSession

from assistantd import __version__
from assistantd import daemon as daemon_module
from assistantd.channels.base import DeliveryError, PermanentDeliveryError
from assistantd.config.loader import ConfigError
from assistantd.daemon import Daemon, run_daemon
from assistantd.paths import default_paths
from assistantd.timeutil import format_utc, utc_now


# --- tests from the plan ---------------------------------------------------


class FakeTransport:
    def __init__(self): self.sent = []
    async def send(self, payload): self.sent.append(payload)

def paths(tmp_path):
    p = default_paths(env={"XDG_CONFIG_HOME": str(tmp_path / "c"),
                           "XDG_DATA_HOME": str(tmp_path / "d"),
                           "XDG_RUNTIME_DIR": str(tmp_path / "r")}, home=tmp_path, uid=os.getuid())
    return p

async def rpc(sock, method, params=None, id=1):
    r, w = await asyncio.open_unix_connection(str(sock))
    w.write((json.dumps({"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}) + "\n").encode())
    await w.drain(); resp = json.loads(await r.readline()); w.close(); await w.wait_closed(); return resp

async def test_daemon_reminder_roundtrip_and_clean_shutdown(tmp_path):
    p = paths(tmp_path); tr = FakeTransport(); notes = []
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=notes.append)
    await d.start()
    r = await rpc(p.socket_path, "reminders.add", {"text": "tea", "in": "0s"})
    rid = r["result"]["id"]
    for _ in range(100):
        if tr.sent: break
        await asyncio.sleep(0.01)
    assert tr.sent and tr.sent[0]["text"] == "tea" and "READY=1" in notes
    assert (await rpc(p.socket_path, "reminders.list"))["result"][0]["status"] == "notified"
    await stopped(d)
    assert "STOPPING=1" in notes

async def test_startup_reconciliation_misfire_and_unclean_restart(tmp_path):
    p = paths(tmp_path); tr = FakeTransport()
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d.start(); await stopped(d)
    # insert overdue pending reminder and interrupted run, then simulate unclean shutdown
    import sqlite3
    from assistantd.timeutil import format_utc
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    con = sqlite3.connect(p.db_path)
    con.execute("INSERT INTO reminders(text,due_at,created_at,created_by,status,misfire,snooze_count) VALUES (?,?,?,?,?,?,?)",
                ("old", format_utc(now - timedelta(minutes=5)), format_utc(now), "user", "pending", 0, 0))
    con.execute("INSERT INTO runs(id,def_type,def_id,trigger_type,status,created_at) VALUES ('r1','job','j','manual','running',?)", (format_utc(now),))
    con.execute("UPDATE meta SET value='0' WHERE key='last_shutdown_clean'"); con.commit(); con.close()
    tr2 = FakeTransport()
    d2 = Daemon(p, outbox_transports={"desktop": tr2}, notify=lambda s: None)
    await d2.start()
    for _ in range(100):
        if len(tr2.sent) >= 2: break
        await asyncio.sleep(0.01)
    assert any(m["text"].startswith("⏰ Пропущено") for m in tr2.sent)
    assert any("перезапуск после сбоя" in m["text"] for m in tr2.sent)
    con = sqlite3.connect(p.db_path)
    assert con.execute("SELECT status FROM runs WHERE id='r1'").fetchone()[0] == "interrupted"
    con.close(); await stopped(d2)


# --- own tests -------------------------------------------------------------


TELEGRAM_POLICY = "telegram:\n  allowed_user_ids: [1]\n"
HTTP_TOKEN = "h" * 48
CHECKS = ["config", "database", "scripts", "api_token", "http_server", "telegram", "desktop", "outbox", "socket", "workers", "recent_errors"]


class FakeTelegram:
    """Stands for the TelegramChannel: no polling, no network, a memory of what it was asked."""

    made = []
    start_error = None

    def __init__(self, *, token, allowed_user_ids, handler, meta, **options):
        self.token, self.allowed_user_ids, self.handler, self.meta = token, set(allowed_user_ids), handler, meta
        self.started = self.stopped = 0
        self.sent = []
        self.check_result = "assistant_bot"
        self.check_error = None
        FakeTelegram.made.append(self)

    async def start(self):
        if FakeTelegram.start_error is not None:
            raise FakeTelegram.start_error
        self.started += 1

    async def stop(self):
        self.stopped += 1

    async def check(self):
        if self.check_error is not None:
            raise self.check_error
        return self.check_result

    async def send(self, payload):
        self.sent.append(payload)


@pytest.fixture
def fake_telegram(monkeypatch):
    FakeTelegram.made = []
    FakeTelegram.start_error = None
    monkeypatch.setattr(daemon_module, "TelegramChannel", FakeTelegram)
    return FakeTelegram


@pytest.fixture(autouse=True)
def short_shutdown_grace(monkeypatch):
    """Every test cuts the 10 s grace of a shutdown short; the tests about the grace set their own."""
    monkeypatch.setattr(daemon_module, "SHUTDOWN_GRACE", 0.2)


def write_policy(p, text):
    p.config_dir.mkdir(parents=True, exist_ok=True)
    (p.config_dir / "policy.yaml").write_text(text)


def write_secret(p, name, text):
    folder = p.config_dir / "secrets"
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    file = folder / name
    file.write_text(text)
    os.chmod(file, 0o600)
    return file


def telegram_paths(tmp_path, token="bot-token-one"):
    p = paths(tmp_path)
    write_secret(p, "telegram_token", token)
    write_policy(p, TELEGRAM_POLICY)
    return p


def http_policy(port, *, enabled=True):
    return ("network:\n"
            "  http:\n"
            f"    enabled: {'true' if enabled else 'false'}\n"
            "    bind: 127.0.0.1\n"
            f"    port: {port}\n"
            '    allowed_cidrs: ["127.0.0.1/32"]\n'
            "    token_file: secrets/api_token\n")


def free_port():
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


async def until(condition, seconds=5.0, what="the condition"):
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while not condition():
        if loop.time() > end:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.01)


async def stopped(d, seconds=1.5):
    """Stop the daemon, bounded: a stop that never returns must fail a test, not hang the suite.

    In these tests a sound stop takes milliseconds (the grace is cut short by the fixture), so
    1.5 s is well over it. A stop that did not end in time is cancelled here, or the task behind
    it would hang on in the loop and cost every later stop of the same test another wait.
    """
    try:
        await asyncio.wait_for(d.stop(), seconds)
    except TimeoutError:
        task = d._stop_task                                   # white-box: the stuck shutdown of this daemon
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        raise


def db_rows(p, sql, params=()):
    con = sqlite3.connect(p.db_path)
    try:
        return [tuple(row) for row in con.execute(sql, params).fetchall()]
    finally:
        con.close()


def db_exec(p, sql, params=()):
    con = sqlite3.connect(p.db_path)
    try:
        con.execute(sql, params)
        con.commit()
    finally:
        con.close()


async def http_rpc(port, body, *, auth=None):
    headers = {"Authorization": auth} if auth else {}
    async with ClientSession() as session:
        async with session.post(f"http://127.0.0.1:{port}/rpc", data=body, headers=headers) as response:
            return response.status, await response.text()


STATUS_BODY = '{"jsonrpc":"2.0","id":1,"method":"system.status","params":{}}'


# before start


async def test_before_start_the_daemon_has_no_snapshot_and_refuses_its_own_methods(tmp_path):
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    with pytest.raises(RuntimeError):
        d.snapshot
    with pytest.raises(RuntimeError):
        await d.reload_config()
    with pytest.raises(RuntimeError):
        await d.run_doctor()
    await stopped(d)                                      # nothing started: nothing to stop and nothing touched
    assert not p.config_dir.exists() and not p.data_dir.exists() and not p.runtime_dir.exists()


async def test_start_prepares_private_directories_and_the_socket(tmp_path):
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        assert stat.S_IMODE(p.data_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(p.runtime_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(p.socket_path.stat().st_mode) == 0o600
        assert d.snapshot.config_hash
    finally:
        await stopped(d)


async def test_status_over_the_socket_reports_the_channels_and_the_config(tmp_path):
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        st = (await rpc(p.socket_path, "system.status"))["result"]
        assert st["version"] == __version__ == "0.1.0"
        assert st["config_hash"] == d.snapshot.config_hash
        assert st["channels"] == {"desktop": True, "telegram": False}
        assert st["counts"] == {"pending_reminders": 0, "notified_reminders": 0, "outbox_pending": 0,
                                "queued_runs": 0, "active_alerts": 0}
    finally:
        await stopped(d)


async def test_a_second_start_is_refused(tmp_path):
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        with pytest.raises(RuntimeError, match="already"):
            await d.start()
    finally:
        await stopped(d)


async def test_stop_before_start_and_twice_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon_module, "SHUTDOWN_GRACE", 3.0)   # long enough to see a stop that waits it out
    notes = []
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=notes.append)
    await stopped(d)
    assert notes == []
    await d.start()
    assert db_rows(p, "SELECT value FROM meta WHERE key = 'last_shutdown_clean'") == [("0",)]   # dirty while running
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(d.stop(), 6.0)
    assert asyncio.get_running_loop().time() - started < 2.0      # an idle daemon stops at once, not after its grace
    await stopped(d)
    assert notes == ["READY=1", "STOPPING=1"]
    assert not Path(str(p.db_path) + "-wal").exists()              # the database was closed, the log is gone with it
    assert db_rows(p, "SELECT value FROM meta WHERE key = 'last_shutdown_clean'") == [("1",)]
    assert not p.socket_path.exists()


async def test_run_serves_until_stop_and_then_returns(tmp_path):
    p = paths(tmp_path)
    notes = []
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=notes.append)
    task = asyncio.create_task(d.run())
    try:
        await until(lambda: p.socket_path.exists() and notes == ["READY=1"], what="the control socket")
        assert (await rpc(p.socket_path, "system.status"))["result"]["version"] == "0.1.0"
    finally:
        await stopped(d)
    await asyncio.wait_for(task, 5.0)
    assert notes == ["READY=1", "STOPPING=1"]
    assert db_rows(p, "SELECT value FROM meta WHERE key = 'last_shutdown_clean'") == [("1",)]


# startup reconciliation


async def test_interrupted_runs_and_their_unfinished_steps_are_marked_and_announced(tmp_path):
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start(); await stopped(d)                     # a database and a clean marker to work on
    stamp = format_utc(utc_now())
    db_exec(p, "INSERT INTO runs (id, def_type, def_id, trigger_type, status, created_at) "
               "VALUES ('r-queued', 'job', 'j', 'manual', 'queued', ?)", (stamp,))
    db_exec(p, "INSERT INTO runs (id, def_type, def_id, trigger_type, status, created_at) "
               "VALUES ('r-running', 'job', 'j', 'manual', 'running', ?)", (stamp,))
    db_exec(p, "INSERT INTO run_steps (run_id, step_index, name, tool, status) "
               "VALUES ('r-queued', 0, 's', 't', 'succeeded')")
    db_exec(p, "INSERT INTO run_steps (run_id, step_index, name, tool, status, finished_at) "
               "VALUES ('r-running', 0, 's', 't', 'succeeded', ?)", (stamp,))
    db_exec(p, "INSERT INTO run_steps (run_id, step_index, name, tool, status) "
               "VALUES ('r-running', 1, 's2', 't2', 'succeeded')")
    db_exec(p, "INSERT INTO runs (id, def_type, def_id, trigger_type, status, finished_at, created_at) "
               "VALUES ('r-done', 'job', 'j', 'manual', 'succeeded', ?, ?)", (stamp, stamp))
    db_exec(p, "UPDATE meta SET value = '2020-01-01T00:00:00.000Z' WHERE key = 'first_started_at'")
    tr = FakeTransport()
    d2 = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)     # clean restart: only the runs talk
    await d2.start()
    try:
        await until(lambda: len(tr.sent) == 1, what="the alert about the interrupted runs")
        await asyncio.sleep(0.05)
    finally:
        await stopped(d2)
    assert [m["text"] for m in tr.sent] == ["assistantd: прервано запусков: 2"]
    assert tr.sent[0]["severity"] == "warning"
    assert db_rows(p, "SELECT value FROM meta WHERE key = 'first_started_at'") == [("2020-01-01T00:00:00.000Z",)]
    assert db_rows(p, "SELECT id, status, error, finished_at IS NOT NULL FROM runs ORDER BY id") == [
        ("r-done", "succeeded", None, 1), ("r-queued", "interrupted", "interrupted", 1),
        ("r-running", "interrupted", "interrupted", 1)]
    assert db_rows(p, "SELECT run_id, step_index, status, error FROM run_steps ORDER BY run_id, step_index") == [
        ("r-queued", 0, "failed", "interrupted"), ("r-running", 0, "succeeded", None),
        ("r-running", 1, "failed", "interrupted")]


async def test_without_a_first_start_a_dirty_marker_does_not_make_an_unclean_restart(tmp_path):
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start(); await stopped(d)
    db_exec(p, "DELETE FROM meta WHERE key = 'first_started_at'")
    db_exec(p, "UPDATE meta SET value = '0' WHERE key = 'last_shutdown_clean'")
    tr = FakeTransport()
    d2 = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d2.start()
    try:
        assert db_rows(p, "SELECT COUNT(*) FROM meta WHERE key = 'first_started_at'") == [(1,)]
        await rpc(p.socket_path, "reminders.add", {"text": "tea", "in": "0s"})
        await until(lambda: len(tr.sent) == 1, what="the reminder")
        await asyncio.sleep(0.05)
    finally:
        await stopped(d2)
    assert [m["text"] for m in tr.sent] == ["tea"]


async def test_overdue_reminders_are_already_delivered_when_the_control_socket_starts(tmp_path, monkeypatch):
    p = paths(tmp_path)
    d0 = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d0.start(); await stopped(d0)
    now = utc_now()
    db_exec(p, "INSERT INTO reminders (text, due_at, created_at, created_by) VALUES ('old', ?, ?, 'user')",
            (format_utc(now - timedelta(minutes=5)), format_utc(now)))
    seen = []
    original = daemon_module.UnixRpcServer.start

    async def looking(self):
        seen.append(db_rows(p, "SELECT status FROM reminders"))   # what reconciliation has done before the socket
        await original(self)

    monkeypatch.setattr(daemon_module.UnixRpcServer, "start", looking)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        assert seen == [[("notified",)]]                 # spec §12.1: reconciliation before the socket listens
    finally:
        await stopped(d)


async def test_a_clean_restart_has_nothing_to_report(tmp_path):
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start(); await stopped(d)
    tr = FakeTransport()
    d2 = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d2.start()
    try:
        await rpc(p.socket_path, "reminders.add", {"text": "tea", "in": "0s"})
        await until(lambda: len(tr.sent) == 1, what="the reminder")
        await asyncio.sleep(0.05)                       # nothing else is on its way
    finally:
        await stopped(d2)
    assert [m["text"] for m in tr.sent] == ["tea"]


async def test_an_overdue_reminder_is_delivered_as_missed_and_a_future_one_waits(tmp_path):
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start(); await stopped(d)
    now = utc_now()
    db_exec(p, "INSERT INTO reminders (text, due_at, created_at, created_by) VALUES ('old', ?, ?, 'user')",
            (format_utc(now - timedelta(minutes=5)), format_utc(now)))
    tr = FakeTransport()
    d2 = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d2.start()
    try:
        await until(lambda: len(tr.sent) == 1, what="the missed reminder")
        await rpc(p.socket_path, "reminders.add", {"text": "later", "in": "1h"})
        await asyncio.sleep(0.1)
    finally:
        await stopped(d2)
    assert tr.sent[0]["text"].startswith("⏰ Пропущено") and tr.sent[0]["text"].endswith(": old")
    assert len(tr.sent) == 1
    assert db_rows(p, "SELECT text, status, misfire FROM reminders ORDER BY id") == [
        ("old", "notified", 1), ("later", "pending", 0)]


# desktop channel


async def test_an_enabled_desktop_is_made_again_when_the_config_turns_it_on(tmp_path, monkeypatch):
    made = []

    class FakeDesktop:
        def __init__(self, *, enabled=True, **options):
            self.enabled, self.sent = enabled, []
            made.append(self)

        async def send(self, payload):
            if not self.enabled:
                raise PermanentDeliveryError("desktop notifications are disabled")
            self.sent.append(payload)

    monkeypatch.setattr(daemon_module, "DesktopChannel", FakeDesktop)
    p = paths(tmp_path)
    write_policy(p, "desktop:\n  enabled: false\n")
    d = Daemon(p, notify=lambda s: None)
    await d.start()
    try:
        assert [m.enabled for m in made] == [False]
        write_policy(p, "desktop:\n  enabled: true\n")
        await d.reload_config()
        assert [m.enabled for m in made] == [False, True]
        await rpc(p.socket_path, "reminders.add", {"text": "tea", "in": "0s"})
        await until(lambda: len(made[1].sent) == 1, what="the reminder on the new desktop channel")
        assert made[0].sent == []
    finally:
        await stopped(d)


# reload


async def test_reload_updates_the_snapshot_and_the_flags_without_a_restart(tmp_path):
    p = paths(tmp_path); tr = FakeTransport()
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d.start()
    try:
        before = d.snapshot
        write_policy(p, "desktop:\n  enabled: false\n")
        after = await d.reload_config()
        assert after is d.snapshot and after.config_hash != before.config_hash
        st = (await rpc(p.socket_path, "system.status"))["result"]
        assert st["channels"] == {"desktop": False, "telegram": False}
        assert st["config_hash"] == after.config_hash
        await rpc(p.socket_path, "reminders.add", {"text": "tea", "in": "0s"})
        await until(lambda: db_rows(p, "SELECT status FROM reminders") == [("notified",)], what="the reminder")
        await asyncio.sleep(0.05)
    finally:
        await stopped(d)
    assert tr.sent == [] and db_rows(p, "SELECT COUNT(*) FROM outbox") == [(0,)]


async def test_reload_via_the_socket_returns_the_new_hash_and_is_audited(tmp_path):
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        write_policy(p, "desktop:\n  enabled: false\n")
        res = (await rpc(p.socket_path, "config.reload"))["result"]
        assert res == {"reloaded": True, "config_hash": d.snapshot.config_hash}
        assert db_rows(p, "SELECT actor, action, result FROM audit_log WHERE action = 'config.reload'") == [
            ("user", "config.reload", "ok")]
    finally:
        await stopped(d)


async def test_an_invalid_reload_keeps_the_config_and_queues_a_critical_alert(tmp_path, caplog):
    p = paths(tmp_path); tr = FakeTransport()
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d.start()
    try:
        before = d.snapshot
        write_policy(p, "desktop:\n  enabled: maybe\n")
        with caplog.at_level(logging.ERROR, logger="assistantd.daemon"):
            with pytest.raises(ConfigError):
                await d.reload_config()
        assert d.snapshot is before
        assert any("desktop.enabled" in record.getMessage() for record in caplog.records)
        await until(lambda: len(tr.sent) == 1, what="the alert")
        alert = tr.sent[0]
        assert alert["severity"] == "critical" and "ошибка конфигурации" in alert["text"]
        assert "desktop.enabled" in alert["text"] and "maybe" not in alert["text"]
        write_policy(p, "desktop:\n  enabled: false\n")            # the file is fixed again: reload works
        await d.reload_config()
        assert d.snapshot.policy.desktop.enabled is False
    finally:
        await stopped(d)


async def test_the_same_config_error_is_announced_once_an_hour_and_per_channel(tmp_path, fake_telegram):
    p = telegram_paths(tmp_path); tr = FakeTransport()
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d.start()
    try:
        write_policy(p, "desktop:\n  enabled: maybe\n" + TELEGRAM_POLICY)
        first = await rpc(p.socket_path, "config.reload")
        second = await rpc(p.socket_path, "config.reload")
        assert first["error"]["code"] == -32003 and second["error"]["code"] == -32003
        await until(lambda: len(tr.sent) == 1, what="the desktop alert")
        tg = fake_telegram.made[-1]
        await until(lambda: len(tg.sent) == 1, what="the telegram alert")
        await asyncio.sleep(0.05)
        assert len(tr.sent) == 1 and len(tg.sent) == 1
        keys = [row[0] for row in db_rows(p, "SELECT dedup_key FROM outbox WHERE dedup_key LIKE 'config-error:%' ORDER BY dedup_key")]
        assert len(keys) == 2 and keys[0].endswith(":desktop") and keys[1].endswith(":telegram")
        assert keys[0].rsplit(":", 1)[0] == keys[1].rsplit(":", 1)[0]
        assert keys[0].split(":")[0] == "config-error" and len(keys[0].split(":")[1]) == 16
        assert "ошибка конфигурации" in tg.sent[0]["text"]
        assert db_rows(p, "SELECT result FROM audit_log WHERE action = 'config.reload' ORDER BY id") == [("error",), ("error",)]
    finally:
        await stopped(d)


# Telegram wiring


async def test_telegram_is_enabled_only_with_a_token_and_follows_the_allowed_list(tmp_path, fake_telegram):
    p = telegram_paths(tmp_path, token="token-one")
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        assert len(fake_telegram.made) == 1
        first = fake_telegram.made[0]
        assert first.token == "token-one" and first.allowed_user_ids == {1}
        assert first.started == 1 and first.handler.allowed_user_ids == {1}
        assert first.meta is not None
        assert (await rpc(p.socket_path, "system.status"))["result"]["channels"] == {"desktop": True, "telegram": True}
        write_policy(p, "telegram:\n  allowed_user_ids: [1, 2]\n")
        await d.reload_config()
        assert len(fake_telegram.made) == 1                     # the same channel, not a new one
        assert first.allowed_user_ids == {1, 2} and first.handler.allowed_user_ids == {1, 2}
        assert first.started == 1 and first.stopped == 0
    finally:
        await stopped(d)
    assert first.stopped == 1


async def test_without_a_token_telegram_stays_off_even_if_configured(tmp_path, fake_telegram):
    p = paths(tmp_path)
    write_policy(p, TELEGRAM_POLICY)                          # a telegram section, but no secrets/telegram_token
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        assert fake_telegram.made == []
        assert (await rpc(p.socket_path, "system.status"))["result"]["channels"] == {"desktop": True, "telegram": False}
    finally:
        await stopped(d)


async def test_a_new_telegram_token_restarts_the_channel(tmp_path, fake_telegram):
    p = telegram_paths(tmp_path, token="token-one")
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        first = fake_telegram.made[0]
        write_secret(p, "telegram_token", "token-two")
        await d.reload_config()
        assert len(fake_telegram.made) == 2
        second = fake_telegram.made[1]
        assert first.stopped == 1 and second.started == 1 and second.token == "token-two"
        assert second.allowed_user_ids == {1}
        await rpc(p.socket_path, "reminders.add", {"text": "tea", "in": "0s"})
        await until(lambda: any("tea" in m["text"] for m in second.sent), what="the reminder on the new channel")
        assert first.sent == []
    finally:
        await stopped(d)


async def test_turning_telegram_off_stops_the_channel_and_its_transport(tmp_path, fake_telegram):
    p = telegram_paths(tmp_path)
    tr = FakeTransport()
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d.start()
    try:
        first = fake_telegram.made[0]
        write_policy(p, "desktop:\n  enabled: true\n")        # no telegram section any more
        await d.reload_config()
        assert first.stopped == 1
        assert len(fake_telegram.made) == 1             # выключенный Telegram не создаёт новый канал
        assert (await rpc(p.socket_path, "system.status"))["result"]["channels"] == {"desktop": True, "telegram": False}
        await rpc(p.socket_path, "reminders.add", {"text": "tea", "in": "0s"})
        await until(lambda: db_rows(p, "SELECT status FROM reminders") == [("notified",)], what="the reminder")
        await asyncio.sleep(0.05)
        assert first.sent == []
        assert db_rows(p, "SELECT COUNT(*) FROM outbox WHERE channel = 'telegram'") == [(0,)]
        assert [m["text"] for m in tr.sent] == ["tea"]          # the reminder, and no alert: turning it off is no failure
    finally:
        await stopped(d)


# HTTP wiring


async def test_reload_turns_the_http_server_on_moves_it_and_turns_it_off(tmp_path):
    p = paths(tmp_path)
    write_secret(p, "api_token", HTTP_TOKEN)
    port, other = free_port(), free_port()
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        checks = {c["name"]: c for c in await d.run_doctor()}
        assert checks["http_server"] == {"name": "http_server", "ok": True, "detail": "disabled"}
        assert checks["api_token"] == {"name": "api_token", "ok": True, "detail": "disabled"}
        write_policy(p, http_policy(port))
        await d.reload_config()
        checks = {c["name"]: c for c in await d.run_doctor()}
        assert checks["http_server"] == {"name": "http_server", "ok": True, "detail": f"127.0.0.1:{port}"}
        assert checks["api_token"] == {"name": "api_token", "ok": True, "detail": "configured"}
        status, text = await http_rpc(port, STATUS_BODY, auth=f"Bearer {HTTP_TOKEN}")
        assert status == 200 and json.loads(text)["result"]["version"] == __version__
        status, _ = await http_rpc(port, STATUS_BODY)
        assert status == 401
        write_policy(p, http_policy(other))
        await d.reload_config()
        assert not d._retiring_http                        # a server stopped for good is forgotten
        with pytest.raises(ClientConnectorError):
            await http_rpc(port, STATUS_BODY, auth=f"Bearer {HTTP_TOKEN}")
        status, _ = await http_rpc(other, STATUS_BODY, auth=f"Bearer {HTTP_TOKEN}")
        assert status == 200
        write_policy(p, http_policy(other, enabled=False))
        await d.reload_config()
        with pytest.raises(ClientConnectorError):
            await http_rpc(other, STATUS_BODY, auth=f"Bearer {HTTP_TOKEN}")
        checks = {c["name"]: c for c in await d.run_doctor()}
        assert checks["http_server"]["detail"] == "disabled"
    finally:
        await stopped(d)


async def test_an_http_server_that_cannot_start_is_reported_to_the_doctor_and_the_channels(tmp_path):
    p = paths(tmp_path); tr = FakeTransport()
    write_secret(p, "api_token", HTTP_TOKEN)
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    try:
        port = busy.getsockname()[1]
        d = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
        await d.start()
        try:
            write_policy(p, http_policy(port))
            await d.reload_config()                          # does not raise: the daemon goes on without the server
            checks = {c["name"]: c for c in await d.run_doctor()}
            assert checks["http_server"] == {"name": "http_server", "ok": False, "detail": f"127.0.0.1:{port}"}
            await until(lambda: len(tr.sent) == 1, what="the alert")
            assert tr.sent[0]["severity"] == "critical" and "HTTP" in tr.sent[0]["text"]
        finally:
            await stopped(d)
    finally:
        busy.close()


async def test_an_http_server_enabled_from_the_start_is_listening(tmp_path):
    p = paths(tmp_path)
    write_secret(p, "api_token", HTTP_TOKEN)
    port = free_port()
    write_policy(p, http_policy(port))
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        status, text = await http_rpc(port, STATUS_BODY, auth=f"Bearer {HTTP_TOKEN}")
        assert status == 200 and json.loads(text)["result"]["version"] == __version__
        checks = {c["name"]: c for c in await d.run_doctor()}
        assert checks["http_server"] == {"name": "http_server", "ok": True, "detail": f"127.0.0.1:{port}"}
    finally:
        await stopped(d)


# doctor


async def test_doctor_checks_every_part_of_the_daemon(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon_module.shutil, "which",
                        lambda name: "/usr/bin/notify-send" if name == "notify-send" else None)
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        checks = await d.run_doctor()
        assert [c["name"] for c in checks] == CHECKS
        assert checks == [
            {"name": "config", "ok": True, "detail": d.snapshot.config_hash},
            {"name": "database", "ok": True, "detail": "ok"},
            {"name": "scripts", "ok": True, "detail": "none configured"},
            {"name": "api_token", "ok": True, "detail": "disabled"},
            {"name": "http_server", "ok": True, "detail": "disabled"},
            {"name": "telegram", "ok": True, "detail": "disabled"},
            {"name": "desktop", "ok": True, "detail": "/usr/bin/notify-send"},
            {"name": "outbox", "ok": True, "detail": "pending=0 dead=0"},
            {"name": "socket", "ok": True, "detail": "listening, owner-only (0600)"},
            {"name": "workers", "ok": True, "detail": "8 running"},
            {"name": "recent_errors", "ok": True, "detail": "none"},
        ]
        assert (await rpc(p.socket_path, "doctor"))["result"] == {"checks": checks}
    finally:
        await stopped(d)


async def test_doctor_sees_what_is_wrong(tmp_path, monkeypatch, fake_telegram):
    p = telegram_paths(tmp_path)
    monkeypatch.setattr(daemon_module.shutil, "which", lambda name: None)
    script = p.config_dir / "scripts" / "hello.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(0o755)
    write_policy(p, TELEGRAM_POLICY + "scripts:\n  hello:\n    path: scripts/hello.sh\n")
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        tg = fake_telegram.made[0]
        checks = {c["name"]: c for c in await d.run_doctor()}
        assert checks["scripts"] == {"name": "scripts", "ok": True, "detail": "1 executable"}
        assert checks["telegram"] == {"name": "telegram", "ok": True, "detail": "assistant_bot"}
        assert checks["desktop"] == {"name": "desktop", "ok": False, "detail": "not found"}
        script.chmod(0o644)
        stamp = format_utc(utc_now())
        db_exec(p, "INSERT INTO outbox (channel, payload_json, status, attempts, next_attempt_at, created_at, last_error) "
                   "VALUES ('desktop', '{\"text\": \"x\"}', 'dead', 10, ?, ?, 'no')", (stamp, stamp))
        tg.check_error = DeliveryError("telegram did not answer")
        checks = {c["name"]: c for c in await d.run_doctor()}
        assert checks["scripts"] == {"name": "scripts", "ok": False, "detail": "not executable: hello"}
        assert checks["telegram"] == {"name": "telegram", "ok": False, "detail": "telegram did not answer"}
        assert checks["outbox"] == {"name": "outbox", "ok": False, "detail": "pending=0 dead=1"}
    finally:
        await stopped(d)


# clocks, watchdog, housekeeping


async def test_the_watchdog_says_the_loop_is_alive_and_the_housekeeping_runs_at_once_and_then_on_its_clock(tmp_path, monkeypatch):
    p = paths(tmp_path)
    d0 = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d0.start(); await stopped(d0)
    old_ts = format_utc(utc_now() - timedelta(days=40))
    db_exec(p, "INSERT INTO events (ts, type, payload_json) VALUES (?, 'x', '{}')", (old_ts,))
    monkeypatch.setattr(daemon_module, "WATCHDOG_INTERVAL", 0.05)
    monkeypatch.setattr(daemon_module, "HOUSEKEEPING_INTERVAL", 0.05)
    notes = []
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=notes.append)
    await d.start()
    try:
        await until(lambda: notes.count("WATCHDOG=1") >= 2, what="two watchdog beats")
        await until(lambda: db_rows(p, "SELECT COUNT(*) FROM events")[0][0] == 0, what="the startup housekeeping")
        db_exec(p, "INSERT INTO events (ts, type, payload_json) VALUES (?, 'x', '{}')", (old_ts,))
        await until(lambda: db_rows(p, "SELECT COUNT(*) FROM events")[0][0] == 0, what="the periodic housekeeping")
    finally:
        await stopped(d)


async def test_housekeeping_prunes_at_start_before_serving(tmp_path):
    p = paths(tmp_path)
    d0 = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d0.start(); await stopped(d0)
    old_ts = format_utc(utc_now() - timedelta(days=40))
    db_exec(p, "INSERT INTO events (ts, type, payload_json) VALUES (?, 'x', '{}')", (old_ts,))
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()                                        # the day-long loop has not run once yet
    try:
        assert db_rows(p, "SELECT COUNT(*) FROM events") == [(0,)]
    finally:
        await stopped(d)


async def test_the_periodic_housekeeping_follows_the_reloaded_retention(tmp_path, monkeypatch):
    p = paths(tmp_path)
    monkeypatch.setattr(daemon_module, "HOUSEKEEPING_INTERVAL", 0.05)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        two_days_ago = format_utc(utc_now() - timedelta(days=2))
        db_exec(p, "INSERT INTO events (ts, type, payload_json) VALUES (?, 'x', '{}')", (two_days_ago,))
        await asyncio.sleep(0.2)
        assert db_rows(p, "SELECT COUNT(*) FROM events") == [(1,)]       # 30 days by default: kept
        write_policy(p, "retention:\n  events_days: 1\n")
        await d.reload_config()
        await until(lambda: db_rows(p, "SELECT COUNT(*) FROM events")[0][0] == 0,
                    what="housekeeping with the new retention")
    finally:
        await stopped(d)


# shutdown


async def test_stop_does_not_wait_forever_for_a_send_in_flight(tmp_path, monkeypatch):
    class Stuck:
        def __init__(self):
            self.entered = asyncio.Event()

        async def send(self, payload):
            self.entered.set()
            await asyncio.Event().wait()                 # never answers

    monkeypatch.setattr(daemon_module, "SHUTDOWN_GRACE", 0.1)
    p = paths(tmp_path)
    stuck = Stuck()
    d = Daemon(p, outbox_transports={"desktop": stuck}, notify=lambda s: None)
    await d.start()
    try:
        await rpc(p.socket_path, "reminders.add", {"text": "tea", "in": "0s"})
        await asyncio.wait_for(stuck.entered.wait(), 5.0)
        started = asyncio.get_running_loop().time()
        await asyncio.wait_for(d.stop(), 5.0)
        assert asyncio.get_running_loop().time() - started < 3.0
    finally:
        await stopped(d)
    assert db_rows(p, "SELECT value FROM meta WHERE key = 'last_shutdown_clean'") == [("1",)]
    assert db_rows(p, "SELECT status FROM outbox") == [("pending",)]          # not lost: the next start sends it
    names = [task.get_coro().__qualname__ for task in asyncio.all_tasks()]
    assert not [name for name in names if "OutboxSender.run" in name or "Scheduler.run" in name]


async def test_a_send_in_flight_finishes_within_the_grace(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon_module, "SHUTDOWN_GRACE", 2.0)

    class Slow:
        def __init__(self):
            self.entered = asyncio.Event()
            self.sent = []

        async def send(self, payload):
            self.entered.set()
            await asyncio.sleep(0.15)                    # a send that is under way, not stuck
            self.sent.append(payload)

    p = paths(tmp_path)
    slow = Slow()
    d = Daemon(p, outbox_transports={"desktop": slow}, notify=lambda s: None)
    await d.start()
    try:
        await rpc(p.socket_path, "reminders.add", {"text": "tea", "in": "0s"})
        await asyncio.wait_for(slow.entered.wait(), 5.0)
        await stopped(d)
    finally:
        await stopped(d)
    assert [m["text"] for m in slow.sent] == ["tea"]
    assert db_rows(p, "SELECT status FROM outbox") == [("sent",)]


async def test_stop_leaves_no_worker_task_behind(tmp_path):
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    await stopped(d)
    names = [task.get_coro().__qualname__ for task in asyncio.all_tasks()]
    assert not [name for name in names if "Scheduler.run" in name or "Daemon._watchdog" in name
                or "Daemon._housekeeping_loop" in name]


# entry point


async def test_run_daemon_returns_one_on_an_invalid_config(tmp_path, monkeypatch, caplog):
    configured = []
    monkeypatch.setattr(daemon_module, "configure_logging", lambda *args, **kwargs: configured.append(1))
    p = paths(tmp_path)
    write_policy(p, "desktop:\n  enabled: maybe\n")
    with caplog.at_level(logging.ERROR, logger="assistantd.daemon"):
        assert await run_daemon(p) == 1
    assert configured == [1]
    assert any("desktop.enabled" in record.getMessage() for record in caplog.records)
    assert all(record.exc_info is None for record in caplog.records)           # concise: no traceback


async def test_run_daemon_starts_reloads_on_sighup_and_stops_on_sigterm(tmp_path):
    p = paths(tmp_path)
    env = {**os.environ, "XDG_CONFIG_HOME": str(tmp_path / "c"), "XDG_DATA_HOME": str(tmp_path / "d"),
           "XDG_RUNTIME_DIR": str(tmp_path / "r"), "PYTHONUNBUFFERED": "1"}
    env.pop("NOTIFY_SOCKET", None)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "assistantd", "run", env=env, cwd=str(tmp_path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        await until(lambda: p.socket_path.exists(), seconds=20.0, what="the daemon to listen")
        for _ in range(150):
            try:
                await rpc(p.socket_path, "system.status")
                break
            except OSError:
                await asyncio.sleep(0.02)
        write_policy(p, "desktop:\n  enabled: false\n")
        proc.send_signal(signal.SIGHUP)
        switched = False
        for _ in range(150):
            result = (await rpc(p.socket_path, "system.status"))["result"]
            if result["channels"]["desktop"] is False:
                switched = True
                break
            await asyncio.sleep(0.02)
        assert switched, "SIGHUP did not reload the configuration"
        write_policy(p, "desktop:\n  enabled: maybe\n")
        proc.send_signal(signal.SIGHUP)                        # a bad reload: the daemon stays, the good config stays
        seen = b""
        loop = asyncio.get_running_loop()
        end = loop.time() + 10.0
        while b"configuration was not reloaded" not in seen:   # wait for the line, not for a guessed pause
            assert loop.time() < end, "the refused SIGHUP reload was not logged"
            line = await asyncio.wait_for(proc.stdout.readline(), max(0.1, end - loop.time()))
            assert line, "the daemon went away before it logged the refused reload"
            seen += line
        assert proc.returncode is None
        assert (await rpc(p.socket_path, "system.status"))["result"]["channels"]["desktop"] is False
        proc.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(proc.wait(), 10.0) == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    out = seen + await proc.stdout.read()
    err = await proc.stderr.read()
    assert b"Traceback" not in err
    assert db_rows(p, "SELECT value FROM meta WHERE key = 'last_shutdown_clean'") == [("1",)]
    assert not p.socket_path.exists()


async def test_run_daemon_stops_cleanly_on_sigint(tmp_path):
    p = paths(tmp_path)
    env = {**os.environ, "XDG_CONFIG_HOME": str(tmp_path / "c"), "XDG_DATA_HOME": str(tmp_path / "d"),
           "XDG_RUNTIME_DIR": str(tmp_path / "r"), "PYTHONUNBUFFERED": "1"}
    env.pop("NOTIFY_SOCKET", None)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "assistantd", "run", env=env, cwd=str(tmp_path),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        await until(lambda: p.socket_path.exists(), seconds=20.0, what="the daemon to listen")
        proc.send_signal(signal.SIGINT)
        assert await asyncio.wait_for(proc.wait(), 10.0) == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    _out, err = await proc.communicate()
    assert b"Traceback" not in err
    assert db_rows(p, "SELECT value FROM meta WHERE key = 'last_shutdown_clean'") == [("1",)]


def test_the_daemon_entry_knows_version_run_help_and_nothing_else(capsys, monkeypatch):
    from assistantd import __main__ as main_module
    assert main_module.main(["version"]) == 0
    assert capsys.readouterr().out.strip() == __version__
    assert main_module.main(["--help"]) == 0
    assert "run" in capsys.readouterr().out
    assert main_module.main([]) == 2
    assert "run" in capsys.readouterr().out
    assert main_module.main(["bogus"]) == 2
    seen = {}

    async def fake_run_daemon(paths):
        seen["paths"] = paths
        return 0

    monkeypatch.setattr(main_module, "run_daemon", fake_run_daemon)
    monkeypatch.setattr(main_module, "default_paths", lambda: "the-paths")
    assert main_module.main(["run"]) == 0 and seen == {"paths": "the-paths"}


# --- what the review of the branch found ------------------------------------


HTTP_TOKEN_2 = "j" * 48


async def test_a_config_reload_coming_through_http_restarts_the_server_after_the_answer(tmp_path):
    p = paths(tmp_path)
    write_secret(p, "api_token", HTTP_TOKEN)
    port, other = free_port(), free_port()
    write_policy(p, http_policy(port))
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        write_policy(p, http_policy(other))
        write_secret(p, "api_token", HTTP_TOKEN_2)
        reload_body = '{"jsonrpc":"2.0","id":1,"method":"config.reload","params":{}}'
        status, text = await http_rpc(port, reload_body, auth=f"Bearer {HTTP_TOKEN}")
        assert status == 200
        assert json.loads(text)["result"] == {"reloaded": True, "config_hash": d.snapshot.config_hash}

        async def answers(on_port, token):
            try:
                status, _ = await http_rpc(on_port, STATUS_BODY, auth=f"Bearer {token}")
                return status == 200
            except ClientConnectorError:
                return False

        loop = asyncio.get_running_loop()
        end = loop.time() + 5.0
        while not await answers(other, HTTP_TOKEN_2):         # the new server comes up right after the answer
            assert loop.time() < end, "the new HTTP server did not come up"
            await asyncio.sleep(0.02)
        with pytest.raises(ClientConnectorError):
            await http_rpc(port, STATUS_BODY, auth=f"Bearer {HTTP_TOKEN_2}")  # the old port is closed
        status, _ = await http_rpc(other, STATUS_BODY, auth=f"Bearer {HTTP_TOKEN}")
        assert status == 401                                  # and the old token is no longer accepted
        checks = {c["name"]: c for c in await d.run_doctor()}
        assert checks["http_server"] == {"name": "http_server", "ok": True, "detail": f"127.0.0.1:{other}"}
    finally:
        await stopped(d)


async def test_a_reminder_overdue_by_half_a_minute_is_still_missed_at_start(tmp_path):
    p = paths(tmp_path)
    d0 = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d0.start(); await stopped(d0)
    now = utc_now()
    db_exec(p, "INSERT INTO reminders (text, due_at, created_at, created_by) VALUES ('soon', ?, ?, 'user')",
            (format_utc(now - timedelta(seconds=30)), format_utc(now - timedelta(minutes=5))))
    tr = FakeTransport()
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d.start()
    try:
        await until(lambda: len(tr.sent) == 1, what="the missed reminder")
    finally:
        await stopped(d)
    assert tr.sent[0]["text"].startswith("⏰ Пропущено") and tr.sent[0]["severity"] == "warning"
    assert db_rows(p, "SELECT text, status, misfire FROM reminders") == [("soon", "notified", 1)]


async def test_a_stop_that_arrives_while_start_is_running_stops_the_daemon(tmp_path, monkeypatch):
    p = paths(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    original = daemon_module.UnixRpcServer.start

    async def slow(self):
        entered.set()
        await release.wait()
        await original(self)

    monkeypatch.setattr(daemon_module.UnixRpcServer, "start", slow)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    starting = asyncio.create_task(d.start())
    await asyncio.wait_for(entered.wait(), 5.0)
    stopping = asyncio.create_task(d.stop())
    await asyncio.sleep(0.05)
    assert not stopping.done()                           # it waits for the start to finish
    release.set()
    await asyncio.wait_for(starting, 5.0)
    await asyncio.wait_for(stopping, 5.0)
    assert not p.socket_path.exists()
    assert db_rows(p, "SELECT value FROM meta WHERE key = 'last_shutdown_clean'") == [("1",)]


async def test_a_second_start_while_the_first_is_still_running_is_refused(tmp_path, monkeypatch):
    p = paths(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    original = daemon_module.UnixRpcServer.start

    async def slow(self):
        entered.set()
        await release.wait()
        await original(self)

    monkeypatch.setattr(daemon_module.UnixRpcServer, "start", slow)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    starting = asyncio.create_task(d.start())
    try:
        await asyncio.wait_for(entered.wait(), 5.0)
        with pytest.raises(RuntimeError, match="already"):
            await d.start()
    finally:
        release.set()
    await asyncio.wait_for(starting, 5.0)
    await stopped(d)
    # the refused second start left the first one alone: it started, served and stopped cleanly
    assert db_rows(p, "SELECT value FROM meta WHERE key = 'last_shutdown_clean'") == [("1",)]


async def test_a_second_daemon_on_the_same_paths_is_refused(tmp_path):
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        second = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
        with pytest.raises(RuntimeError, match="already running"):
            await second.start()
        assert p.socket_path.exists()                    # the first daemon's socket is still its own
    finally:
        await stopped(d)
    third = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await third.start()                                  # the lock went away with the first daemon
    await stopped(third)


async def test_the_daemon_refuses_to_run_as_root(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon_module.os, "geteuid", lambda: 0)
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    with pytest.raises(RuntimeError, match="root"):
        await d.start()
    assert not p.data_dir.exists()                       # refused before anything was created


async def test_a_transport_that_swallows_the_cancellation_does_not_mark_the_message_sent(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon_module, "SHUTDOWN_GRACE", 0.1)

    class Swallowing:
        def __init__(self):
            self.entered = asyncio.Event()

        async def send(self, payload):
            self.entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return                                   # as a careless transport might

    p = paths(tmp_path)
    sw = Swallowing()
    d = Daemon(p, outbox_transports={"desktop": sw}, notify=lambda s: None)
    await d.start()
    try:
        await rpc(p.socket_path, "reminders.add", {"text": "tea", "in": "0s"})
        await asyncio.wait_for(sw.entered.wait(), 5.0)
        await stopped(d)
    finally:
        await stopped(d)
    assert db_rows(p, "SELECT status FROM outbox") == [("pending",)]     # it never left: not 'sent'


async def test_stop_does_not_wait_forever_for_a_transport_that_ignores_its_cancellation(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon_module, "SHUTDOWN_GRACE", 0.1)
    monkeypatch.setattr(daemon_module, "SHUTDOWN_CANCEL_WAIT", 0.1)

    class Stubborn:
        def __init__(self):
            self.entered = asyncio.Event()

        async def send(self, payload):
            self.entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.Event().wait()             # ignores it once; a second cancellation ends it

    p = paths(tmp_path)
    stubborn = Stubborn()
    d = Daemon(p, outbox_transports={"desktop": stubborn}, notify=lambda s: None)
    await d.start()
    try:
        await rpc(p.socket_path, "reminders.add", {"text": "tea", "in": "0s"})
        await asyncio.wait_for(stubborn.entered.wait(), 5.0)
        started = asyncio.get_running_loop().time()
        await stopped(d)
        assert asyncio.get_running_loop().time() - started < 1.5
    finally:
        await stopped(d)
    assert db_rows(p, "SELECT value FROM meta WHERE key = 'last_shutdown_clean'") == [("1",)]


async def test_a_reload_after_the_stop_is_refused(tmp_path):
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    await stopped(d)
    with pytest.raises(RuntimeError):
        await d.reload_config()
    with pytest.raises(RuntimeError):
        await d.run_doctor()


async def test_two_reloads_at_once_do_not_race(tmp_path):
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        first, second = await asyncio.gather(d.reload_config(), d.reload_config())
        assert first.config_hash == second.config_hash == d.snapshot.config_hash
    finally:
        await stopped(d)


async def test_a_symlinked_directory_is_refused_and_its_target_is_not_touched(tmp_path):
    p = paths(tmp_path)
    target = tmp_path / "elsewhere"
    target.mkdir()
    os.chmod(target, 0o755)
    p.runtime_dir.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, p.runtime_dir)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    with pytest.raises(RuntimeError, match="symbolic link"):
        await d.start()
    assert stat.S_IMODE(target.stat().st_mode) == 0o755  # not tightened through the link
    assert not p.db_path.exists()


async def test_an_existing_directory_of_our_own_is_made_private(tmp_path):
    p = paths(tmp_path)
    p.data_dir.mkdir(parents=True)
    os.chmod(p.data_dir, 0o755)
    p.runtime_dir.mkdir(parents=True)
    os.chmod(p.runtime_dir, 0o755)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        assert stat.S_IMODE(p.data_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(p.runtime_dir.stat().st_mode) == 0o700
    finally:
        await stopped(d)


async def test_doctor_rechecks_the_api_token_file(tmp_path):
    p = paths(tmp_path)
    write_secret(p, "api_token", HTTP_TOKEN)
    port = free_port()
    write_policy(p, http_policy(port))
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        checks = {c["name"]: c for c in await d.run_doctor()}
        assert checks["api_token"] == {"name": "api_token", "ok": True, "detail": "configured"}
        token_file = p.config_dir / "secrets" / "api_token"
        os.chmod(token_file, 0o644)
        checks = {c["name"]: c for c in await d.run_doctor()}
        assert checks["api_token"]["ok"] is False and "mode 0644" in checks["api_token"]["detail"]
        os.chmod(token_file, 0o600)
        token_file.write_text("short")
        checks = {c["name"]: c for c in await d.run_doctor()}
        assert checks["api_token"] == {"name": "api_token", "ok": False, "detail": "token is shorter than 32 bytes"}
        token_file.unlink()
        checks = {c["name"]: c for c in await d.run_doctor()}
        assert checks["api_token"] == {"name": "api_token", "ok": False, "detail": "file does not exist"}
    finally:
        await stopped(d)


async def test_a_telegram_channel_that_fails_to_start_is_reported_off_and_not_used(tmp_path, fake_telegram):
    p = telegram_paths(tmp_path, token="token-one")
    tr = FakeTransport()
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d.start()
    try:
        write_secret(p, "telegram_token", "token-two")
        fake_telegram.start_error = RuntimeError("bad token")
        await d.reload_config()                          # the old one stopped, the new one did not start
        assert (await rpc(p.socket_path, "system.status"))["result"]["channels"] == {"desktop": True, "telegram": False}
        checks = {c["name"]: c for c in await d.run_doctor()}
        assert checks["telegram"] == {"name": "telegram", "ok": False, "detail": "not running"}
        await rpc(p.socket_path, "reminders.add", {"text": "tea", "in": "0s"})
        await until(lambda: db_rows(p, "SELECT status FROM reminders") == [("notified",)], what="the reminder")
        await asyncio.sleep(0.05)
        assert db_rows(p, "SELECT COUNT(*) FROM outbox WHERE channel = 'telegram'") == [(0,)]
        assert any("Telegram" in m["text"] for m in tr.sent)       # the alert went to the desktop
    finally:
        await stopped(d)


# --- what the re-review found -------------------------------------------------


async def test_a_stop_right_after_an_http_reload_leaves_no_server_listening(tmp_path):
    p = paths(tmp_path)
    write_secret(p, "api_token", HTTP_TOKEN)
    port, other = free_port(), free_port()
    write_policy(p, http_policy(port))
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        write_policy(p, http_policy(other))
        reload_body = '{"jsonrpc":"2.0","id":1,"method":"config.reload","params":{}}'
        status, _ = await http_rpc(port, reload_body, auth=f"Bearer {HTTP_TOKEN}")
        assert status == 200
        await stopped(d)                                   # right after the answer: the deferred restart is cut short
    finally:
        await stopped(d)
    for closed_port in (port, other):
        with pytest.raises(ClientConnectorError):
            await http_rpc(closed_port, STATUS_BODY, auth=f"Bearer {HTTP_TOKEN}")


async def test_two_reloads_changing_the_http_port_at_once_end_with_one_server(tmp_path):
    p = paths(tmp_path)
    write_secret(p, "api_token", HTTP_TOKEN)
    port, other = free_port(), free_port()
    write_policy(p, http_policy(port))
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        write_policy(p, http_policy(other))
        first, second = await asyncio.gather(d.reload_config(), d.reload_config())
        assert first.config_hash == second.config_hash == d.snapshot.config_hash
        status, _ = await http_rpc(other, STATUS_BODY, auth=f"Bearer {HTTP_TOKEN}")
        assert status == 200
        checks = {c["name"]: c for c in await d.run_doctor()}
        assert checks["http_server"] == {"name": "http_server", "ok": True, "detail": f"127.0.0.1:{other}"}
        assert db_rows(p, "SELECT COUNT(*) FROM outbox") == [(0,)]     # no critical alert about a failed start
    finally:
        await stopped(d)


async def test_a_reload_that_waited_for_another_does_not_run_after_the_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon_module, "SHUTDOWN_GRACE", 2.0)
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        await d._reload_lock.acquire()                      # white-box: another reload is in flight
        waiting = asyncio.create_task(d.reload_config())
        await asyncio.sleep(0.01)                           # it passed the first check and waits for the lock
        stopping = asyncio.create_task(d.stop())            # the stop begins while it waits
        await asyncio.sleep(0.01)
        d._reload_lock.release()
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(waiting, 5.0)
        await asyncio.wait_for(stopping, 5.0)
    finally:
        if d._reload_lock.locked():
            d._reload_lock.release()
        await stopped(d)


async def test_a_failed_start_releases_the_lock(tmp_path):
    p = paths(tmp_path)
    write_policy(p, "desktop:\n  enabled: maybe\n")
    broken = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    with pytest.raises(ConfigError):
        await broken.start()
    write_policy(p, "desktop:\n  enabled: true\n")
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()                                          # the lock went away with the failed start
    await stopped(d)


async def test_a_startup_alert_reaches_telegram_too(tmp_path, fake_telegram):
    p = telegram_paths(tmp_path)
    d0 = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d0.start(); await stopped(d0)
    db_exec(p, "UPDATE meta SET value = '0' WHERE key = 'last_shutdown_clean'")
    tr = FakeTransport()
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d.start()
    try:
        tg = fake_telegram.made[-1]
        await until(lambda: any("перезапуск после сбоя" in m["text"] for m in tg.sent), what="the telegram alert")
        assert any("перезапуск после сбоя" in m["text"] for m in tr.sent)
    finally:
        await stopped(d)


async def test_a_server_that_came_up_after_the_stop_began_is_stopped_at_once(tmp_path, monkeypatch):
    p = paths(tmp_path)
    write_secret(p, "api_token", HTTP_TOKEN)
    port, other = free_port(), free_port()
    write_policy(p, http_policy(port))
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        entered, release = asyncio.Event(), asyncio.Event()
        original = daemon_module.HttpRpcServer.start

        async def slow_start(self):
            entered.set()
            await release.wait()
            await original(self)

        monkeypatch.setattr(daemon_module.HttpRpcServer, "start", slow_start)
        write_policy(p, http_policy(other))
        reloading = asyncio.create_task(d.reload_config())   # the old server is stopped, the new one is coming up
        await asyncio.wait_for(entered.wait(), 5.0)
        await stopped(d)                                     # the stop does not wait for that reload for ever
        release.set()
        await asyncio.wait_for(reloading, 5.0)
    finally:
        release.set()
        await stopped(d)
    with pytest.raises(ClientConnectorError):                # the server that came up too late was stopped at once
        await http_rpc(other, STATUS_BODY, auth=f"Bearer {HTTP_TOKEN}")


async def test_a_retired_http_server_is_still_stopped_when_its_deferred_stop_was_cut_short(tmp_path, monkeypatch):
    p = paths(tmp_path)
    write_secret(p, "api_token", HTTP_TOKEN)
    port, other = free_port(), free_port()
    write_policy(p, http_policy(port))
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    original_stop = daemon_module.HttpRpcServer.stop
    first_call = True

    async def slow_first_stop(self):
        nonlocal first_call
        if first_call:
            first_call = False
            await asyncio.sleep(5)                       # longer than the shutdown grace: the deferred task is cut
        await original_stop(self)

    try:
        monkeypatch.setattr(daemon_module, "SHUTDOWN_GRACE", 0.1)
        monkeypatch.setattr(daemon_module.HttpRpcServer, "stop", slow_first_stop)
        write_policy(p, http_policy(other))
        reload_body = '{"jsonrpc":"2.0","id":1,"method":"config.reload","params":{}}'
        status, _ = await http_rpc(port, reload_body, auth=f"Bearer {HTTP_TOKEN}")
        assert status == 200
        started = asyncio.get_running_loop().time()
        await asyncio.wait_for(d.stop(), 5.0)
        assert asyncio.get_running_loop().time() - started < 3.0
    finally:
        await stopped(d)
    with pytest.raises(ClientConnectorError):            # the retired server was still stopped by the shutdown
        await http_rpc(port, STATUS_BODY, auth=f"Bearer {HTTP_TOKEN}")


async def test_run_daemon_returns_one_when_start_is_refused(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(daemon_module, "configure_logging", lambda *args, **kwargs: None)
    p = paths(tmp_path)
    target = tmp_path / "elsewhere"
    target.mkdir()
    p.runtime_dir.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, p.runtime_dir)
    with caplog.at_level(logging.ERROR, logger="assistantd.daemon"):
        assert await run_daemon(p) == 1
    assert any("symbolic link" in record.getMessage() for record in caplog.records)
    assert all(record.exc_info is None for record in caplog.records)


# Manual control from Telegram: startup recovery and the watchdog sweep


def _insert_confirmation(p, *, kind, def_id, payload, status, created_at, expires_at, resolved_at=None):
    con = sqlite3.connect(p.db_path)
    con.execute(
        "INSERT INTO pending_confirmations "
        "(kind, def_type, def_id, run_payload_json, channel, user_id, created_at, expires_at, status, resolved_at) "
        "VALUES (?, 'manual', ?, ?, 'telegram', 1, ?, ?, ?, ?)",
        (kind, def_id, json.dumps(payload), format_utc(created_at), format_utc(expires_at), status,
         None if resolved_at is None else format_utc(resolved_at)))
    con.commit()
    con.close()


async def test_startup_recovery_expires_interrupted_and_overdue_manual_confirmations(tmp_path, fake_telegram,
                                                                                      monkeypatch):
    from assistantd import manual_run
    stopped_units = []
    seen_at_stop = []

    async def fake_stop_unit(unit):
        seen_at_stop.append((unit, db_rows(p, "SELECT status FROM pending_confirmations ORDER BY id")))
        stopped_units.append(unit)

    monkeypatch.setattr(manual_run, "_stop_unit", fake_stop_unit)
    p = telegram_paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    await stopped(d)
    now = utc_now()
    _insert_confirmation(
        p, kind="manual_shell", def_id="shell",
        payload={"command": "echo hi", "chat_id": 1, "unit": "assistantd-manual-crashed"},
        status="approved", created_at=now - timedelta(minutes=1), expires_at=now + timedelta(minutes=5))
    _insert_confirmation(
        p, kind="manual_run", def_id="backup", payload={"script": "backup", "args": [], "chat_id": 1},
        status="pending", created_at=now - timedelta(minutes=5), expires_at=now - timedelta(seconds=1))

    d2 = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d2.start()
    try:
        rows = db_rows(p, "SELECT status, resolved_at IS NOT NULL FROM pending_confirmations ORDER BY id")
        assert rows == [("expired", 1), ("expired", 1)]
        assert stopped_units == ["assistantd-manual-crashed"]      # юнит упавшего демона остановлен
        # порядок §12.1: юнит останавливается ДО того, как строки помечены expired
        assert seen_at_stop == [("assistantd-manual-crashed", [("approved",), ("pending",)])]
        audits = db_rows(p, "SELECT action, result, detail FROM audit_log "
                            "WHERE action IN ('manual.run_script', 'manual.shell') ORDER BY id")
        assert audits == [("manual.run_script", "expired", "expired"),
                          ("manual.shell", "expired", "interrupted")]
        tg = fake_telegram.made[-1]
        await until(lambda: len(tg.sent) == 1, what="the interrupted notice")
        assert "прервано рестартом, результат неизвестен" in tg.sent[0]["text"]
        assert tg.sent[0]["chat_id"] == 1
    finally:
        await stopped(d2)


async def test_watchdog_expires_overdue_manual_confirmations(tmp_path, fake_telegram, monkeypatch):
    monkeypatch.setattr(daemon_module, "WATCHDOG_INTERVAL", 0.05)
    p = telegram_paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        now = utc_now()
        _insert_confirmation(
            p, kind="manual_run", def_id="backup", payload={"script": "backup", "args": [], "chat_id": 1},
            status="pending", created_at=now - timedelta(minutes=5), expires_at=now - timedelta(seconds=1))
        await until(lambda: db_rows(p, "SELECT status FROM pending_confirmations") == [("expired",)],
                    what="the watchdog sweep")
        audits = db_rows(p, "SELECT action, result, detail FROM audit_log WHERE action = 'manual.run_script'")
        assert audits == [("manual.run_script", "expired", "expired")]
    finally:
        await stopped(d)


async def test_stopping_the_daemon_cancels_a_running_manual_command(tmp_path, fake_telegram):
    from assistantd.manual_run import ManualRunner

    class Holding:
        def __init__(self):
            self.started = asyncio.Event()
            self.cancelled = False

        async def __call__(self, argv, *, timeout_seconds, max_output, grace_seconds, unit=None):
            self.started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise

    p = telegram_paths(tmp_path)
    write_policy(p, TELEGRAM_POLICY + "  manual:\n    confirm: false\n"
                 "scripts:\n  backup:\n    path: scripts/backup.sh\n")
    (p.config_dir / "scripts").mkdir(parents=True)
    script = p.config_dir / "scripts" / "backup.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    os.chmod(script, 0o755)
    holder = {}
    executor = Holding()
    runner = ManualRunner(config_dir=p.config_dir, policy_provider=lambda: holder["d"]._snapshot.policy,
                          home=tmp_path, execute=executor)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None, manual_runner=runner)
    holder["d"] = d
    await d.start()
    try:
        handler = fake_telegram.made[-1].handler
        assert await handler.handle_update(update_id=1, user_id=1, chat_id=1, chat_type="private",
                                           text="/run backup") is True
        await asyncio.wait_for(executor.started.wait(), 2.0)
        await asyncio.wait_for(d.stop(), 5.0)
        assert executor.cancelled is True
        assert handler._tasks == set()
        assert db_rows(p, "SELECT action, result FROM audit_log WHERE action LIKE 'manual.%'") == [
            ("manual.run_script", "requested")]      # немедленный запуск: строки подтверждения нет
    finally:
        await stopped(d)


async def test_reloading_telegram_interrupts_a_running_manual_command(tmp_path, fake_telegram):
    from assistantd.manual_run import ManualRunner

    class Holding:
        def __init__(self):
            self.started = asyncio.Event()
            self.cancelled = False

        async def __call__(self, argv, *, timeout_seconds, max_output, grace_seconds, unit=None):
            self.started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise

    p = telegram_paths(tmp_path, token="token-one")
    write_policy(p, TELEGRAM_POLICY + "  manual:\n    confirm: true\n"
                 "scripts:\n  backup:\n    path: scripts/backup.sh\n")
    (p.config_dir / "scripts").mkdir(parents=True)
    script = p.config_dir / "scripts" / "backup.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    os.chmod(script, 0o755)
    holder = {}
    executor = Holding()
    runner = ManualRunner(config_dir=p.config_dir, policy_provider=lambda: holder["d"]._snapshot.policy,
                          home=tmp_path, execute=executor)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None, manual_runner=runner)
    holder["d"] = d
    await d.start()
    try:
        handler = fake_telegram.made[-1].handler
        assert await handler.handle_update(update_id=1, user_id=1, chat_id=1, chat_type="private",
                                           text="/run backup") is True
        assert await handler.handle_update(update_id=2, user_id=1, chat_id=1, chat_type="private",
                                           callback_data="manual:approve:1") is True
        await asyncio.wait_for(executor.started.wait(), 2.0)
        stopped_before_shutdown = []
        original_shutdown = handler.shutdown

        async def checked_shutdown(*args, **kwargs):
            stopped_before_shutdown.append(fake_telegram.made[0].stopped)
            return await original_shutdown(*args, **kwargs)

        handler.shutdown = checked_shutdown
        write_secret(p, "telegram_token", "token-two")
        await d.reload_config()
        assert stopped_before_shutdown == [1]      # старый polling остановлен до shutdown старого handler'а
        assert executor.cancelled is True
        assert db_rows(p, "SELECT status, resolved_at IS NOT NULL FROM pending_confirmations") == [("expired", 1)]
        audits = db_rows(p, "SELECT action, result, detail FROM audit_log "
                            "WHERE action LIKE 'manual.%' ORDER BY id")
        assert audits == [("manual.run_script", "requested", "confirmation 1"),
                          ("manual.run_script", "expired", "interrupted")]
        assert len(fake_telegram.made) == 2
        await until(lambda: any("прервано рестартом" in m.get("text", "")
                                for channel in fake_telegram.made for m in channel.sent),
                    what="the interrupted notice")
        notice = next(m for channel in fake_telegram.made for m in channel.sent
                      if "прервано рестартом" in m.get("text", ""))
        assert notice["chat_id"] == 1
    finally:
        await stopped(d)


async def test_turning_telegram_off_interrupts_manual_command_without_a_chat_message(tmp_path, fake_telegram):
    from assistantd.manual_run import ManualRunner

    class Holding:
        def __init__(self):
            self.started = asyncio.Event()
            self.cancelled = False

        async def __call__(self, argv, *, timeout_seconds, max_output, grace_seconds, unit=None):
            self.started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise

    p = telegram_paths(tmp_path, token="token-one")
    write_policy(p, TELEGRAM_POLICY + "  manual:\n    confirm: true\n"
                 "scripts:\n  backup:\n    path: scripts/backup.sh\n")
    (p.config_dir / "scripts").mkdir(parents=True)
    script = p.config_dir / "scripts" / "backup.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    os.chmod(script, 0o755)
    holder = {}
    executor = Holding()
    runner = ManualRunner(config_dir=p.config_dir, policy_provider=lambda: holder["d"]._snapshot.policy,
                          home=tmp_path, execute=executor)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None, manual_runner=runner)
    holder["d"] = d
    await d.start()
    try:
        handler = fake_telegram.made[-1].handler
        assert await handler.handle_update(update_id=1, user_id=1, chat_id=1, chat_type="private",
                                           text="/run backup") is True
        assert await handler.handle_update(update_id=2, user_id=1, chat_id=1, chat_type="private",
                                           callback_data="manual:approve:1") is True
        await asyncio.wait_for(executor.started.wait(), 2.0)
        write_policy(p, "desktop:\n  enabled: true\n")          # telegram выключен
        await d.reload_config()
        assert executor.cancelled is True
        assert db_rows(p, "SELECT status, resolved_at IS NOT NULL FROM pending_confirmations") == [("expired", 1)]
        audits = db_rows(p, "SELECT action, result, detail FROM audit_log "
                            "WHERE action LIKE 'manual.%' ORDER BY id")
        assert audits == [("manual.run_script", "requested", "confirmation 1"),
                          ("manual.run_script", "expired", "interrupted")]
        # канал выключен: сообщение в чат не ставится (только аудит), никаких dead-писем
        assert db_rows(p, "SELECT COUNT(*) FROM outbox WHERE channel = 'telegram' "
                          "AND payload_json LIKE '%прервано%'") == [(0,)]
        assert db_rows(p, "SELECT COUNT(*) FROM audit_log WHERE action = 'outbox.dead'") == [(0,)]
    finally:
        await stopped(d)


async def test_stage6_worker_failure_exits_dirty_and_stops_watchdog(tmp_path, monkeypatch):
    p = paths(tmp_path)
    notes = []
    monkeypatch.setattr(daemon_module, "WATCHDOG_INTERVAL", .02)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=notes.append)
    task = asyncio.create_task(d.run())
    try:
        await until(lambda: "WATCHDOG=1" in notes, what="watchdog heartbeat")
        d._outbox_task.cancel()
        with pytest.raises(RuntimeError, match="core worker stopped unexpectedly: outbox"):
            await asyncio.wait_for(task, 5)
        assert notes[-1] == "STOPPING=1"
        assert db_rows(p, "SELECT value FROM meta WHERE key = 'last_shutdown_clean'") == [("0",)]
    finally:
        if not task.done():
            await stopped(d)
            await asyncio.gather(task, return_exceptions=True)


async def test_stage6_doctor_reports_socket_permissions_and_disk_drift(tmp_path):
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={"desktop": FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        p.socket_path.chmod(0o666)
        write_policy(p, "desktop: {enabled: false}\n")
        checks = {c["name"]: c for c in await d.run_doctor()}
        assert not checks["socket"]["ok"] and "0666" in checks["socket"]["detail"]
        assert not checks["config"]["ok"] and "reload required" in checks["config"]["detail"]
        assert d.snapshot.policy.desktop.enabled
        assert p.socket_path.stat().st_mode & 0o777 == 0o666
    finally:
        await stopped(d)

async def test_otp_rpc_is_only_available_on_actual_unix_endpoint(tmp_path):
    p = paths(tmp_path)
    d = Daemon(p, outbox_transports={'desktop': FakeTransport()}, notify=lambda s: None)
    await d.start()
    try:
        generated = await rpc(p.socket_path, 'otp.generate')
        assert len(generated['result']['codes']) == 1
        request = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'otp.generate', 'params': {}})
        remote = json.loads(await d._dispatcher.handle_line(request))
        assert remote['error']['code'] == -32601
    finally:
        await stopped(d)
