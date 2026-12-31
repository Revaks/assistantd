"""Monitor checks (spec §5.3): every type, its argv/params, details and failure modes."""

import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from assistantd.config.models import PolicyConfig
from assistantd.config.monitors import MonitorsDocument
from assistantd.monitors import checks
from assistantd.monitors.checks import CRIT, ERROR, OK, WARN, CheckContext, CheckResult, CommandResult

T0 = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)


def mon(**spec):
    return MonitorsDocument.model_validate({"monitors": [{"id": "mon", **spec}]}).monitors[0]


def ctx(*, now=T0, timeout=5.0, run_command=None, http_get=None, policy=None):
    return CheckContext(
        now=now, policy=policy or PolicyConfig(), timeout=timeout,
        run_command=run_command or checks.run_command, http_get=http_get or checks.http_get)


def command(*, returncode=0, stdout="", stderr="", calls=None):
    async def runner(argv, timeout):
        if calls is not None:
            calls.append((list(argv), timeout))
        return CommandResult(returncode, stdout, stderr)

    return runner


def http_answer(status=200, latency=12.5, calls=None):
    async def getter(url, timeout):
        if calls is not None:
            calls.append((url, timeout))
        return status, latency

    return getter


# --- local checks ----------------------------------------------------------


async def test_disk_usage_values_details_and_errors(monkeypatch):
    monitor = mon(type="disk_usage", params={"path": "/"}, thresholds={"warn": 85, "crit": 95})
    for used, expected in ((84.94, OK), (85, WARN), (95, CRIT), (100, CRIT)):
        monkeypatch.setattr(checks.shutil, "disk_usage",
                            lambda path, used=used: SimpleNamespace(total=100, used=used, free=100 - used))
        result = await checks.check_disk_usage(monitor, ctx())
        assert result.raw_status == expected
        assert result.value == round(used / 100 * 100, 1)
        assert result.details == {"path": "/", "total": 100, "used": used, "free": 100 - used}
        assert "% занято" in result.summary

    def missing(path):
        raise OSError(2, "No such file or directory")

    monkeypatch.setattr(checks.shutil, "disk_usage", missing)
    with pytest.raises(RuntimeError, match="No such file or directory"):
        await checks.check_disk_usage(monitor, ctx())
    monkeypatch.setattr(checks.shutil, "disk_usage",
                        lambda path: SimpleNamespace(total=0, used=0, free=0))
    with pytest.raises(RuntimeError, match="total size is zero"):
        await checks.check_disk_usage(monitor, ctx())


async def test_memory_used_and_swap(monkeypatch):
    monkeypatch.setattr(checks.psutil, "virtual_memory", lambda: SimpleNamespace(percent=61.24))
    monkeypatch.setattr(checks.psutil, "swap_memory", lambda: SimpleNamespace(percent=92.0))
    used = mon(type="memory", params={"kind": "used_percent"}, thresholds={"warn": 80, "crit": 90})
    result = await checks.check_memory(used, ctx())
    assert (result.raw_status, result.value) == (OK, 61.2)
    assert result.details == {"kind": "used_percent"}
    assert "память" in result.summary
    swap = mon(type="memory", params={"kind": "swap_used_percent"}, thresholds={"warn": 80, "crit": 90})
    result = await checks.check_memory(swap, ctx())
    assert (result.raw_status, result.value) == (CRIT, 92.0)
    assert result.details == {"kind": "swap_used_percent"}
    assert "swap" in result.summary


async def test_load_picks_the_period(monkeypatch):
    monkeypatch.setattr(checks.os, "getloadavg", lambda: (0.5, 1.25, 2.125))
    for period, value in (("1m", 0.5), ("5m", 1.25), ("15m", 2.12)):
        monitor = mon(type="load", params={"period": period}, thresholds={"warn": 1, "crit": 2})
        result = await checks.check_load(monitor, ctx())
        assert result.value == value
        assert result.raw_status == (CRIT if value >= 2 else WARN if value >= 1 else OK)
        assert result.details == {"period": period}


async def test_temperature_filters_and_takes_the_max(monkeypatch):
    sensors = {
        "coretemp": [
            SimpleNamespace(label="Package id 0", current=71.26),
            SimpleNamespace(label="Core 0", current=65.0),
            SimpleNamespace(label="No reading", current=None),
        ],
        "nvme": [SimpleNamespace(label="Composite", current=45.0)],
    }
    monkeypatch.setattr(checks.psutil, "sensors_temperatures", lambda: sensors)
    monitor = mon(type="temperature", params={}, thresholds={"warn": 70, "crit": 90})
    result = await checks.check_temperature(monitor, ctx())
    assert (result.raw_status, result.value) == (WARN, 71.3)
    assert result.details["sensors"] == 3
    only = mon(type="temperature", params={"chip": "coretemp", "sensor": "Package id 0"},
               thresholds={"warn": 70, "crit": 90})
    result = await checks.check_temperature(only, ctx())
    assert result.value == 71.3 and result.details["chip"] == "coretemp"
    other = mon(type="temperature", params={"chip": "nvme"}, thresholds={"warn": 70, "crit": 90})
    result = await checks.check_temperature(other, ctx())
    assert (result.raw_status, result.value) == (OK, 45.0)
    absent = mon(type="temperature", params={"chip": "nope"}, thresholds={"warn": 70, "crit": 90})
    with pytest.raises(RuntimeError, match="датчиков"):
        await checks.check_temperature(absent, ctx())
    monkeypatch.setattr(checks.psutil, "sensors_temperatures", lambda: {})
    with pytest.raises(RuntimeError, match="недоступны"):
        await checks.check_temperature(monitor, ctx())


async def test_systemd_failed_parses_units_and_scope():
    calls = []
    stdout = "● nginx.service loaded failed failed A high performance web server\n" \
             "foo.service loaded failed failed foo\n" \
             "foo.service loaded failed failed foo\n" \
             "0 loaded units listed.\n\n"
    monitor = mon(type="systemd_failed", params={"scope": "user"}, thresholds={"warn": 1, "crit": 3})
    result = await checks.check_systemd_failed(monitor, ctx(run_command=command(stdout=stdout, calls=calls)))
    assert result.raw_status == WARN and result.value == 2
    assert result.details == {"scope": "user", "units": ["foo.service", "nginx.service"]}
    argv, timeout = calls[0]
    assert argv == ["systemctl", "--user", "list-units", "--state=failed",
                    "--no-legend", "--plain", "--no-pager"]
    assert timeout == 5.0
    system = mon(type="systemd_failed", params={"scope": "system"}, thresholds={"warn": 1, "crit": 1})
    result = await checks.check_systemd_failed(system, ctx(run_command=command(stdout="")))
    assert (result.raw_status, result.value) == (OK, 0)
    assert "юнитов" in result.summary
    with pytest.raises(RuntimeError, match="boom"):
        await checks.check_systemd_failed(system, ctx(run_command=command(returncode=1, stderr="boom")))
    with pytest.raises(RuntimeError) as exc:
        await checks.check_systemd_failed(system, ctx(run_command=command(returncode=1, stderr="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef")))
    assert "ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in str(exc.value)


async def test_service_active_states_and_scope():
    calls = []
    monitor = mon(type="service_active", params={"unit": "nginx.service", "scope": "system"})
    result = await checks.check_service_active(monitor, ctx(run_command=command(stdout="active\n", calls=calls)))
    assert (result.raw_status, result.value) == (OK, True)
    assert result.details == {"unit": "nginx.service", "scope": "system", "state": "active"}
    assert calls[0][0] == ["systemctl", "is-active", "nginx.service"]
    user = mon(type="service_active", params={"unit": "foo.service", "scope": "user"})
    user_calls = []
    result = await checks.check_service_active(
        user, ctx(run_command=command(returncode=3, stdout="inactive\n", calls=user_calls)))
    assert (result.raw_status, result.value) == (CRIT, False)
    assert result.details["state"] == "inactive"
    assert user_calls[0][0] == ["systemctl", "--user", "is-active", "foo.service"]
    failed = await checks.check_service_active(user, ctx(run_command=command(returncode=0, stdout="failed\n")))
    assert (failed.raw_status, failed.value) == (CRIT, False)
    with pytest.raises(RuntimeError, match="nope"):
        await checks.check_service_active(monitor, ctx(run_command=command(returncode=1, stderr="nope")))
    with pytest.raises(RuntimeError, match="not found"):
        await checks.check_service_active(monitor, ctx(run_command=command(returncode=4, stdout="", stderr="not found")))


async def test_journal_errors_counts_and_builds_window():
    calls = []
    stdout = '{"MESSAGE":"a"}\n{"MESSAGE":"b"}\n\n'
    monitor = mon(type="journal_errors",
                  params={"unit": "nginx.service", "scope": "user", "window": "10m", "priority": "warning"},
                  thresholds={"warn": 2, "crit": 3})
    result = await checks.check_journal_errors(monitor, ctx(run_command=command(stdout=stdout, calls=calls)))
    assert (result.raw_status, result.value) == (WARN, 2)
    assert result.details == {"unit": "nginx.service", "scope": "user", "window": "10m", "priority": "warning"}
    argv, _ = calls[0]
    since = f"@{int((T0 - timedelta(minutes=10)).timestamp())}"
    assert argv == ["journalctl", "--user", "--no-pager", "--output=json",
                    "--priority", "warning", "--since", since, "-u", "nginx.service"]
    no_unit = mon(type="journal_errors", params={}, thresholds={"warn": 1, "crit": 1})
    calls.clear()
    result = await checks.check_journal_errors(no_unit, ctx(run_command=command(stdout="", calls=calls)))
    assert (result.raw_status, result.value) == (OK, 0)
    assert calls[0][0] == ["journalctl", "--system", "--no-pager", "--output=json",
                           "--priority", "err", "--since", f"@{int((T0 - timedelta(minutes=5)).timestamp())}"]
    assert "-u" not in calls[0][0]
    assert "quiet" not in " ".join(calls[0][0])
    with pytest.raises(RuntimeError, match="denied"):
        await checks.check_journal_errors(no_unit, ctx(run_command=command(returncode=1, stderr="denied")))


async def test_journal_errors_stderr_hint_is_an_error_not_zero():
    monitor = mon(type="journal_errors", params={}, thresholds={"warn": 1, "crit": 1})
    hint = "Hint: You are currently not seeing messages from other users and the system."
    with pytest.raises(RuntimeError, match="not seeing"):
        await checks.check_journal_errors(
            monitor, ctx(run_command=command(returncode=0, stdout='{"MESSAGE":"user"}\n', stderr=hint)))


async def test_http_check_matches_status_and_keeps_latency():
    calls = []
    monitor = mon(type="http_check", params={"url": "http://127.0.0.1:9999/health", "expected_status": 204})
    result = await checks.check_http(monitor, ctx(http_get=http_answer(204, 7.25, calls)))
    assert (result.raw_status, result.value) == (OK, True)
    assert result.details == {"url": "http://127.0.0.1:9999/health", "status": 204,
                              "expected_status": 204, "latency_ms": 7.2}
    assert calls == [("http://127.0.0.1:9999/health", 5.0)]
    result = await checks.check_http(monitor, ctx(http_get=http_answer(500, 3.0)))
    assert (result.raw_status, result.value) == (CRIT, False)
    assert "HTTP 500" in result.summary


async def test_tcp_check_refused_and_open(monkeypatch):
    # Server.wait_closed() waits for accepted connections on Python 3.12.
    # Close the server side too, instead of just dropping the writer reference.
    async def accept(reader, writer):
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        monitor = mon(type="tcp_check", params={"host": "127.0.0.1", "port": port})
        result = await checks.check_tcp(monitor, ctx())
        assert (result.raw_status, result.value) == (OK, True)
        assert result.details["host"] == "127.0.0.1" and result.details["port"] == port
        assert result.details["latency_ms"] >= 0
    finally:
        server.close()
        await server.wait_closed()
    result = await checks.check_tcp(monitor, ctx())
    assert (result.raw_status, result.value) == (CRIT, False)
    assert result.details["error"]

    async def hanging(host, port):
        raise TimeoutError("no route")

    monkeypatch.setattr(checks.asyncio, "open_connection", hanging)
    with pytest.raises(TimeoutError):
        await checks.check_tcp(monitor, ctx())


async def test_battery_lower_is_worse_and_power_plugged(monkeypatch):
    monitor = mon(type="battery", thresholds={"warn": 30, "crit": 10})
    for percent, expected in ((30.05, OK), (30, WARN), (10, CRIT), (5, CRIT)):
        monkeypatch.setattr(checks.psutil, "sensors_battery",
                            lambda percent=percent: SimpleNamespace(percent=percent, power_plugged=False))
        result = await checks.check_battery(monitor, ctx())
        assert result.raw_status == expected
        assert result.value == round(percent, 1)
        assert result.details == {"percent": round(percent, 1), "plugged": False}
    monkeypatch.setattr(checks.psutil, "sensors_battery", lambda: SimpleNamespace(percent=55.5))
    result = await checks.check_battery(monitor, ctx())
    assert result.raw_status == OK and "plugged" not in result.details
    monkeypatch.setattr(checks.psutil, "sensors_battery", lambda: None)
    with pytest.raises(RuntimeError, match="батарея"):
        await checks.check_battery(monitor, ctx())


async def test_ups_nut_online_battery_tokens_and_thresholds():
    calls = []
    monitor = mon(type="ups_nut", params={"ups": "ups"}, thresholds={"warn": 40, "crit": 20})

    async def answer(status, charge="100"):
        stdout = (f"ups.status: {status}\nbattery.charge: {charge}\nups.load: 12\n"
                  "battery.voltage: 27.4\nbattery.runtime: Basic\n")
        return await checks.check_ups_nut(monitor, ctx(run_command=command(stdout=stdout, calls=calls)))

    online = await answer("OL")
    assert (online.raw_status, online.value) == (OK, 100.0)
    assert calls[0][0] == ["upsc", "ups@127.0.0.1"]
    assert online.details == {
        "ups": "ups", "host": "127.0.0.1", "status": "OL", "status_flags": ["OL"], "unknown_flags": [],
        "status_level": OK, "charge": 100.0, "load": 12.0, "voltage": 27.4}
    assert "работает от сети" in online.summary and "100%" in online.summary

    battery = await answer("OB", "100")          # a full battery still critical while on battery
    assert (battery.raw_status, battery.details["status_level"]) == (CRIT, CRIT)
    assert "работает от батареи" in battery.summary
    low_battery = await answer("OB LB")
    assert low_battery.raw_status == CRIT and "низкий заряд" in low_battery.summary
    charging = await answer("OL CHR")
    assert charging.raw_status == OK and charging.details["status_flags"] == ["OL", "CHR"]
    replace = await answer("OL RB")
    assert (replace.raw_status, replace.details["status_level"]) == (WARN, WARN)
    overload = await answer("OL OVER")
    assert overload.raw_status == WARN
    unknown = await answer("OL FOO")
    assert (unknown.raw_status, unknown.details["unknown_flags"]) == (OK, ["FOO"])
    warn_charge = await answer("OL", "35")
    assert (warn_charge.raw_status, warn_charge.value, warn_charge.details["status_level"]) == (WARN, 35.0, OK)
    crit_charge = await answer("OL", "15")
    assert (crit_charge.raw_status, crit_charge.value) == (CRIT, 15.0)
    assert "низкий заряд" in crit_charge.summary


async def test_ups_nut_missing_charge_port_and_failures():
    calls = []
    monitor = mon(type="ups_nut", params={"ups": "main", "host": "10.0.0.2", "port": 3500},
                  thresholds={"warn": 40, "crit": 20})
    stdout = "ups.status: OL\nbattery.runtime: Basic\nbattery.charge: n/a\n"
    result = await checks.check_ups_nut(monitor, ctx(run_command=command(stdout=stdout, calls=calls)))
    assert (result.raw_status, result.value) == (OK, None)
    assert result.details["charge"] is None and result.details["load"] is None
    assert result.details["voltage"] is None and result.details["port"] == 3500
    assert calls[0] == (["upsc", "main@10.0.0.2:3500"], 5.0)
    assert "заряд" not in result.summary
    no_charge = await checks.check_ups_nut(
        monitor, ctx(run_command=command(stdout="ups.status: OB\n")))
    assert (no_charge.raw_status, no_charge.value) == (CRIT, None)

    with pytest.raises(RuntimeError, match="not available"):
        await checks.check_ups_nut(monitor, ctx(run_command=command(returncode=1, stderr="not available")))
    with pytest.raises(RuntimeError, match="пустой вывод"):
        await checks.check_ups_nut(monitor, ctx(run_command=command(stdout="")))
    with pytest.raises(RuntimeError, match="разобрать"):
        await checks.check_ups_nut(monitor, ctx(run_command=command(stdout="garbage without colon\n")))
    with pytest.raises(RuntimeError, match="ups.status"):
        await checks.check_ups_nut(monitor, ctx(run_command=command(stdout="battery.charge: 100\n")))


async def test_file_age_missing_and_thresholds(tmp_path):
    path = tmp_path / "backup.tar"
    path.write_text("x")
    mtime = (T0 - timedelta(hours=30)).timestamp()
    os.utime(path, (mtime, mtime))
    monitor = mon(type="file_age", params={"path": str(path)}, thresholds={"warn": "26h", "crit": "50h"})
    result = await checks.check_file_age(monitor, ctx())
    assert result.raw_status == WARN
    assert result.value == pytest.approx(30 * 3600, abs=1.0)
    assert result.details["path"] == str(path)
    assert result.details["age_seconds"] == result.value
    assert "mtime" in result.details and result.details["mtime"].endswith("Z")

    missing = mon(type="file_age", params={"path": str(tmp_path / "nope")}, thresholds={"warn": "26h", "crit": "50h"})
    result = await checks.check_file_age(missing, ctx())
    assert result.raw_status == CRIT
    assert result.value is None
    assert result.details == {"path": str(tmp_path / "nope"), "error": "missing"}

    future = tmp_path / "future"
    future.write_text("x")
    stamp = (T0 + timedelta(hours=1)).timestamp()
    os.utime(future, (stamp, stamp))
    monitor = mon(type="file_age", params={"path": str(future)}, thresholds={"warn": "26h", "crit": "50h"})
    result = await checks.check_file_age(monitor, ctx())
    assert result.raw_status == OK and result.value == 0.0


async def test_tailscale_running_offline_and_broken(monkeypatch):
    calls = []
    payload = {
        "BackendState": "Running",
        "Peer": {
            "a": {"HostName": "home-server", "DNSName": "home-server.tail.ts.net.",
                  "TailscaleIPs": ["100.64.0.1"], "Online": True},
            "b": {"HostName": "router", "DNSName": "router.tail.ts.net.",
                  "TailscaleIPs": ["100.64.0.2"], "Online": False},
        },
    }
    payload["Peer"]["c"] = {"HostName": "nas", "DNSName": "nas.tail.ts.net.",
                            "TailscaleIPs": ["100.64.0.3"], "Online": True}
    monitor = mon(type="tailscale_status",
                  params={"required_peers": ["home-server", "router.tail.ts.net", "100.64.0.1", "100.64.0.2"]})
    policy = PolicyConfig(network={"tailscale": {"bin": "/opt/tailscale"}})
    result = await checks.check_tailscale(
        monitor, ctx(policy=policy, run_command=command(stdout=json.dumps(payload), calls=calls)))
    assert (result.raw_status, result.value) == (CRIT, False)
    assert result.details["backend_state"] == "Running"
    assert result.details["offline_peers"] == ["router.tail.ts.net", "100.64.0.2"]
    assert calls[0][0] == ["/opt/tailscale", "status", "--json"]

    online = mon(type="tailscale_status",
                 params={"required_peers": ["home-server", "router", "nas.tail.ts.net", "100.64.0.1"]})
    payload["Peer"]["b"]["Online"] = True
    result = await checks.check_tailscale(online, ctx(run_command=command(stdout=json.dumps(payload))))
    assert (result.raw_status, result.value) == (OK, True)
    assert result.details == {"backend_state": "Running", "offline_peers": []}

    missing = mon(type="tailscale_status", params={"required_peers": ["ghost"]})
    result = await checks.check_tailscale(missing, ctx(run_command=command(stdout=json.dumps(payload))))
    assert (result.raw_status, result.value) == (CRIT, False)
    assert result.details["offline_peers"] == ["ghost"]

    plain = mon(type="tailscale_status", params={})
    result = await checks.check_tailscale(plain, ctx(run_command=command(stdout=json.dumps(payload))))
    assert (result.raw_status, result.value) == (OK, True)

    for backend_state in ("Stopped", "NeedsLogin", "NeedsMachineAuth"):
        dead = dict(payload, BackendState=backend_state)
        result = await checks.check_tailscale(online, ctx(run_command=command(stdout=json.dumps(dead))))
        assert (result.raw_status, result.value) == (CRIT, False)
        assert result.details == {"backend_state": backend_state, "offline_peers": online.params.required_peers}

    with pytest.raises(RuntimeError, match="failed"):
        await checks.check_tailscale(plain, ctx(run_command=command(returncode=1, stderr="failed")))
    with pytest.raises(RuntimeError, match="JSON"):
        await checks.check_tailscale(plain, ctx(run_command=command(stdout="not json")))
    with pytest.raises(RuntimeError, match="JSON"):
        await checks.check_tailscale(plain, ctx(run_command=command(stdout="[]")))


async def test_ping_check_ok_unreachable_and_permission_error():
    calls = []
    monitor = mon(type="ping_check", params={"host": "192.168.1.1", "count": 2, "timeout": "3s"})
    stdout = "64 bytes from 192.168.1.1: icmp_seq=1 ttl=64 time=12.3 ms\n"
    result = await checks.check_ping(monitor, ctx(run_command=command(stdout=stdout, calls=calls)))
    assert (result.raw_status, result.value) == (OK, True)
    assert result.details == {"host": "192.168.1.1", "count": 2, "latency_ms": 12.3}
    assert calls[0][0] == ["ping", "-n", "-c", "2", "-W", "3", "--", "192.168.1.1"]
    no_time = await checks.check_ping(monitor, ctx(run_command=command(stdout="1 packets transmitted, 1 received\n")))
    assert no_time.details["latency_ms"] is None
    down = await checks.check_ping(monitor, ctx(run_command=command(returncode=1)))
    assert (down.raw_status, down.value) == (CRIT, False)
    assert down.details == {"host": "192.168.1.1", "count": 2}
    denied = await checks.check_ping(monitor, ctx(run_command=command(returncode=2, stderr="ping: socket: Operation not permitted")))
    assert (denied.raw_status, denied.value) == (ERROR, None)
    assert "tcp_check" in denied.details["hint"]
    assert "Operation not permitted" in denied.details["error"] and "Operation not permitted" in denied.summary


async def test_run_check_dispatches_every_type():
    assert set(checks.CHECKS) == {
        "disk_usage", "memory", "load", "temperature", "systemd_failed", "service_active", "journal_errors",
        "http_check", "tcp_check", "battery", "file_age", "tailscale_status", "ping_check", "ups_nut"}
    monitor = mon(type="http_check", params={"url": "http://127.0.0.1:9/x"})
    result = await checks.run_check(monitor, ctx(http_get=http_answer(200, 1.0)))
    assert result.raw_status == OK


# --- command and HTTP helpers ----------------------------------------------


async def test_run_command_stdout_stderr_and_exit_code():
    result = await checks.run_command(
        [sys.executable, "-c", "import sys; sys.stdout.write('out'); sys.stderr.write('err'); sys.exit(3)"], 5)
    assert result == CommandResult(3, "out", "err")
    result = await checks.run_command([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff')"], 5)
    assert result.returncode == 0 and result.stdout and "\ufffd" in result.stdout


async def test_run_command_timeout_kills_the_process_and_missing_binary():
    started = time.monotonic()
    with pytest.raises(TimeoutError) as exc:
        await checks.run_command([sys.executable, "-c", "import time; time.sleep(30)"], 0.2)
    assert "не ответил" in str(exc.value)
    assert time.monotonic() - started < 3
    with pytest.raises(FileNotFoundError):
        await checks.run_command(["/nonexistent/binary-for-test"], 1)


async def test_run_command_cancellation_kills_the_process():
    task = asyncio.create_task(checks.run_command([sys.executable, "-c", "import time; time.sleep(30)"], 10))
    await asyncio.sleep(0.1)
    started = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < 3


async def test_run_command_timeout_kills_the_process_group(tmp_path):
    pid_file = tmp_path / "child.pid"
    code = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(30)\n"
    )
    with pytest.raises(TimeoutError):
        await checks.run_command([sys.executable, "-c", code], 0.5)
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text().strip():
            break
        await asyncio.sleep(0.01)
    child_pid = int(pid_file.read_text().strip())
    alive = True
    for _ in range(100):
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            alive = False
            break
        await asyncio.sleep(0.02)
    assert alive is False


async def test_http_get_real_response_without_redirects():
    seen = []

    async def serve(reader, writer):
        request = await reader.readuntil(b"\r\n\r\n")
        seen.append(request)
        if b"GET /redirect HTTP/1.1" in request:
            response = b"HTTP/1.1 302 Found\r\nLocation: /ping\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        else:
            response = b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        writer.write(response)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        status, latency = await checks.http_get(f"http://127.0.0.1:{port}/ping", 2.0)
        assert status == 204 and latency >= 0
        status, latency = await checks.http_get(f"http://127.0.0.1:{port}/redirect", 2.0)
        assert status == 302 and latency >= 0            # a redirect is not followed
        assert len(seen) == 2
        assert seen[0].startswith(b"GET /ping ") and seen[1].startswith(b"GET /redirect ")
    finally:
        server.close()
        await server.wait_closed()


async def test_redact_text_hides_secret_shapes():
    from assistantd.audit import redact_details, redact_text
    token = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
    assert redact_text(f"bad {token} here") == "bad *** here"
    assert redact_text("Authorization: Bearer abcdef") == "Authorization: ***"
    assert redact_text("Authorization: Basic dXNlcjpwYXNz") == "Authorization: ***"
    assert redact_text("Authorization: bearer abc123") == "Authorization: ***"
    assert redact_text("Basic configuration error") == "Basic configuration error"
    assert redact_text("bearer abc123") == "***"
    assert redact_text("Basic dXNlcjpwYXNz") == "***"
    assert redact_text("refresh_token=abc123 client_secret=s3 id_token=t1 secret_key=k9") == (
        "refresh_token=*** client_secret=*** id_token=*** secret_key=***")
    assert redact_text("http://user:pass@host/x?api_key=abc") == "http://***@host/x?api_key=***"
    assert redact_text("key " + "a" * 32) == "key ***"
    assert redact_text("plain text 42") == "plain text 42"
    assert redact_text("http://nas/health?api_key=abc123&x=1") == "http://nas/health?api_key=***&x=1"
    assert redact_text("password=hunter2 secret: zzz") == "password=*** secret: ***"
    assert redact_text('{"api_key": "abc"}') == '{"api_key": ***}'
    long_id = "my-very-long-monitor-identifier-1234"
    long_path = "/var/backups/very-long-backup-name-1234567890.tar.zst"
    long_unit = "very-long-service-unit-name-1234567890.service"
    assert redact_details({"id": long_id, "path": long_path, "units": [long_unit],
                           "url": "http://nas/x?token=abc", "password": "p",
                           "nested": [{"api_key": "k"}], "note": "secret=zzz", "n": 3}) == {
        "id": long_id, "path": long_path, "units": [long_unit],
        "url": "http://nas/x?token=***", "password": "***", "nested": [{"api_key": "***"}],
        "note": "secret=***", "n": 3}
    assert redact_details({"refresh_token": "abc123", "X-Api-Key": "k"}) == {
        "refresh_token": "***", "X-Api-Key": "***"}
    assert redact_details("Basic configuration error") == "Basic configuration error"
    assert redact_details("Authorization: bearer abc123") == "Authorization: ***"


async def test_tcp_check_real_timeout(monkeypatch):
    monitor = mon(type="tcp_check", params={"host": "127.0.0.1", "port": 1})

    async def hanging(host, port):
        await asyncio.sleep(30)

    monkeypatch.setattr(checks.asyncio, "open_connection", hanging)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await checks.check_tcp(monitor, ctx(timeout=0.05))
    assert time.monotonic() - started < 2.0
