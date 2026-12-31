"""Monitor checks (spec §5.3, §7.1): every type returns raw status, optional value, summary and details."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import signal
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx
import psutil

from ..audit import redact_text
from ..config.models import PolicyConfig
from ..config.monitors import (
    HIGHER_IS_WORSE,
    BatteryMonitor,
    DiskUsageMonitor,
    FileAgeMonitor,
    HttpCheckMonitor,
    JournalErrorsMonitor,
    LoadMonitor,
    MemoryMonitor,
    MonitorConfig,
    PingCheckMonitor,
    ServiceActiveMonitor,
    SystemdFailedMonitor,
    TailscaleStatusMonitor,
    TemperatureMonitor,
    TcpCheckMonitor,
    UpsNutMonitor,
    numeric_thresholds,
)
from ..timeutil import format_utc, parse_duration

OK, WARN, CRIT, ERROR = "ok", "warn", "crit", "error"
_LEVEL_RANK = {OK: 0, WARN: 1, CRIT: 2}


def worse_level(first: str, second: str) -> str:
    """The more severe of two known levels (unknown/error values rank as ok)."""
    return first if _LEVEL_RANK.get(first, 0) >= _LEVEL_RANK.get(second, 0) else second


@dataclass(frozen=True)
class CheckResult:
    raw_status: str
    value: Any = None
    summary: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[Sequence[str], float], Awaitable[CommandResult]]
HttpGetter = Callable[[str, float], Awaitable[tuple[int, float]]]


def _kill(proc: asyncio.subprocess.Process) -> None:
    """The command and anything it started: a wrapper must not leave its child behind."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


async def run_command(argv: Sequence[str], timeout: float) -> CommandResult:
    """Run one external command without a shell; a timeout or cancellation kills its process group."""
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, start_new_session=True)
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=max(0.1, timeout))
    except TimeoutError:
        _kill(proc)
        await proc.wait()
        raise TimeoutError(f"{argv[0]} не ответил за {timeout:g} с") from None
    except asyncio.CancelledError:
        _kill(proc)
        await proc.wait()
        raise
    return CommandResult(
        returncode=proc.returncode if proc.returncode is not None else -1,
        stdout=stdout.decode("utf-8", "replace"),
        stderr=stderr.decode("utf-8", "replace"),
    )


async def http_get(url: str, timeout: float) -> tuple[int, float]:
    """One GET without redirects; returns status code and latency in milliseconds."""
    started = time.monotonic()
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
        response = await client.get(url)
    return response.status_code, (time.monotonic() - started) * 1000.0


@dataclass(frozen=True)
class CheckContext:
    now: datetime
    policy: PolicyConfig
    timeout: float
    run_command: CommandRunner = run_command
    http_get: HttpGetter = http_get


def _raw_level(value: float, monitor: MonitorConfig) -> str:
    thresholds = numeric_thresholds(monitor)
    if thresholds is None:
        raise ValueError(f"{monitor.type} has no numeric thresholds")
    warn, crit = thresholds
    if monitor.type in HIGHER_IS_WORSE:
        if value >= crit:
            return CRIT
        if value >= warn:
            return WARN
        return OK
    if value <= crit:
        return CRIT
    if value <= warn:
        return WARN
    return OK


def _safe(text: str) -> str:
    return redact_text(text)


# --- local checks ----------------------------------------------------------


async def check_disk_usage(monitor: DiskUsageMonitor, ctx: CheckContext) -> CheckResult:
    path = monitor.params.path
    try:
        usage = await asyncio.to_thread(shutil.disk_usage, path)
    except OSError as exc:
        raise RuntimeError(f"{_safe(path)}: {exc.strerror or type(exc).__name__}") from None
    if usage.total <= 0:
        raise RuntimeError(f"{_safe(path)}: total size is zero")
    value = round(usage.used / usage.total * 100, 1)
    return CheckResult(
        _raw_level(value, monitor), value, f"{path}: {value:.1f}% занято",
        {"path": path, "total": usage.total, "used": usage.used, "free": usage.free})


async def check_memory(monitor: MemoryMonitor, ctx: CheckContext) -> CheckResult:
    kind = monitor.params.kind
    if kind == "used_percent":
        data = await asyncio.to_thread(psutil.virtual_memory)
    else:
        data = await asyncio.to_thread(psutil.swap_memory)
    value = round(float(data.percent), 1)
    label = "память" if kind == "used_percent" else "swap"
    return CheckResult(_raw_level(value, monitor), value, f"{label}: {value:.1f}%", {"kind": kind})


async def check_load(monitor: LoadMonitor, ctx: CheckContext) -> CheckResult:
    period = monitor.params.period
    values = await asyncio.to_thread(os.getloadavg)
    value = round(float(values[{"1m": 0, "5m": 1, "15m": 2}[period]]), 2)
    return CheckResult(_raw_level(value, monitor), value, f"load {period}: {value:.2f}", {"period": period})


async def check_temperature(monitor: TemperatureMonitor, ctx: CheckContext) -> CheckResult:
    sensors = await asyncio.to_thread(psutil.sensors_temperatures)
    if not sensors:
        raise RuntimeError("датчики температуры недоступны")
    chip_filter, sensor_filter = monitor.params.chip, monitor.params.sensor
    readings: list[float] = []
    for chip, entries in sensors.items():
        if chip_filter is not None and chip != chip_filter:
            continue
        for entry in entries:
            label = getattr(entry, "label", None) or ""
            if sensor_filter is not None and label != sensor_filter:
                continue
            current = getattr(entry, "current", None)
            if current is None:
                continue
            readings.append(float(current))
    if not readings:
        raise RuntimeError("подходящих датчиков температуры нет")
    value = round(max(readings), 1)
    return CheckResult(_raw_level(value, monitor), value, f"температура: {value:.1f}°C",
                       {"sensors": len(readings), "chip": chip_filter, "sensor": sensor_filter})


async def check_systemd_failed(monitor: SystemdFailedMonitor, ctx: CheckContext) -> CheckResult:
    scope = monitor.params.scope
    argv = ["systemctl", *(["--user"] if scope == "user" else []),
            "list-units", "--state=failed", "--no-legend", "--plain", "--no-pager"]
    result = await ctx.run_command(argv, ctx.timeout)
    if result.returncode != 0:
        raise RuntimeError(_safe(f"systemctl: {result.stderr.strip() or result.stdout.strip() or result.returncode}"))
    units: list[str] = []
    for line in result.stdout.splitlines():
        text = line.strip()
        if text.startswith("●"):
            text = text[1:].strip()
        if not text or text.startswith("0 loaded"):
            continue
        units.append(text.split()[0])
    units = sorted(set(units))
    value = len(units)
    return CheckResult(_raw_level(value, monitor), value, f"упавших юнитов ({scope}): {value}",
                       {"scope": scope, "units": units})


async def check_battery(monitor: BatteryMonitor, ctx: CheckContext) -> CheckResult:
    battery = await asyncio.to_thread(psutil.sensors_battery)
    if battery is None:
        raise RuntimeError("батарея не найдена")
    value = round(float(battery.percent), 1)
    details: dict[str, Any] = {"percent": value}
    plugged = getattr(battery, "power_plugged", None)
    if plugged is not None:
        details["plugged"] = bool(plugged)
    return CheckResult(_raw_level(value, monitor), value, f"заряд {value:.1f}%", details)


async def check_file_age(monitor: FileAgeMonitor, ctx: CheckContext) -> CheckResult:
    path = monitor.params.path
    try:
        info = await asyncio.to_thread(os.stat, path)
    except FileNotFoundError:
        return CheckResult(CRIT, None, f"{path}: файл отсутствует", {"path": path, "error": "missing"})
    except OSError as exc:
        raise RuntimeError(f"{_safe(path)}: {exc.strerror or type(exc).__name__}") from None
    age = max(0.0, ctx.now.timestamp() - info.st_mtime)
    value = round(age, 3)
    mtime = format_utc(datetime.fromtimestamp(info.st_mtime, tz=timezone.utc))
    return CheckResult(_raw_level(value, monitor), value, f"{path}: возраст {int(age)} с",
                       {"path": path, "mtime": mtime, "age_seconds": value})


# --- command / network checks ----------------------------------------------


async def check_service_active(monitor: ServiceActiveMonitor, ctx: CheckContext) -> CheckResult:
    unit, scope = monitor.params.unit, monitor.params.scope
    argv = ["systemctl", *(["--user"] if scope == "user" else []), "is-active", unit]
    result = await ctx.run_command(argv, ctx.timeout)
    state = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
    details = {"unit": unit, "scope": scope, "state": state}
    if result.returncode == 0 and state == "active":
        return CheckResult(OK, True, f"{unit}: active", details)
    known = ("inactive", "failed", "activating", "deactivating", "reloading", "maintenance", "unknown")
    if state in known or result.returncode == 3:
        return CheckResult(CRIT, False, f"{unit}: {state or 'not active'}", details)
    raise RuntimeError(_safe(f"systemctl is-active {unit}: {result.stderr.strip() or state or result.returncode}"))


async def check_journal_errors(monitor: JournalErrorsMonitor, ctx: CheckContext) -> CheckResult:
    params = monitor.params
    since = int((ctx.now - parse_duration(params.window)).timestamp())
    scope_flag = "--user" if params.scope == "user" else "--system"
    argv = ["journalctl", scope_flag, "--no-pager", "--output=json", "--priority", params.priority,
            "--since", f"@{since}"]
    if params.unit:
        argv += ["-u", params.unit]
    result = await ctx.run_command(argv, ctx.timeout)
    if result.returncode != 0:
        raise RuntimeError(_safe(f"journalctl: {result.stderr.strip() or result.stdout.strip() or result.returncode}"))
    if result.stderr.strip():
        # journalctl exits 0 with only a hint on stderr when the journal is not readable (missing
        # systemd-journal/adm access or no system journal); that must not look like zero errors.
        raise RuntimeError(_safe(f"journalctl: {result.stderr.strip()}"))
    count = sum(1 for line in result.stdout.splitlines() if line.strip())
    return CheckResult(
        _raw_level(count, monitor), count,
        f"ошибок в журнале за {params.window}: {count}",
        {"unit": params.unit, "scope": params.scope, "window": params.window, "priority": params.priority})


async def check_http(monitor: HttpCheckMonitor, ctx: CheckContext) -> CheckResult:
    params = monitor.params
    status, latency = await ctx.http_get(params.url, ctx.timeout)
    matched = status == params.expected_status
    return CheckResult(
        OK if matched else CRIT, matched,
        f"{params.url}: HTTP {status} за {latency:.0f} мс",
        {"url": params.url, "status": status, "expected_status": params.expected_status,
         "latency_ms": round(latency, 1)})


async def check_tcp(monitor: TcpCheckMonitor, ctx: CheckContext) -> CheckResult:
    host, port = monitor.params.host, monitor.params.port
    started = time.monotonic()
    try:
        _reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=ctx.timeout)
    except TimeoutError:
        raise
    except OSError as exc:
        reason = _safe(str(exc) or type(exc).__name__)
        return CheckResult(CRIT, False, f"{host}:{port} недоступен: {reason}",
                           {"host": host, "port": port, "error": reason})
    latency = (time.monotonic() - started) * 1000.0
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        pass
    return CheckResult(OK, True, f"{host}:{port} доступен за {latency:.1f} мс",
                       {"host": host, "port": port, "latency_ms": round(latency, 1)})


async def check_ping(monitor: PingCheckMonitor, ctx: CheckContext) -> CheckResult:
    # The monitor timeout must cover the whole command: iputils sends one packet per second and
    # waits up to params.timeout for the last reply (~ (count - 1) + timeout seconds).
    params = monitor.params
    timeout_seconds = max(1, int(parse_duration(params.timeout).total_seconds()))
    argv = ["ping", "-n", "-c", str(params.count), "-W", str(timeout_seconds), "--", params.host]
    result = await ctx.run_command(argv, ctx.timeout)
    if result.returncode == 0:
        match = re.search(r"time[=<]\s*([\d.]+)\s*ms", result.stdout)
        latency = float(match[1]) if match else None
        details: dict[str, Any] = {"host": params.host, "count": params.count, "latency_ms": latency}
        return CheckResult(OK, True, f"{params.host}: ping ok", details)
    if result.returncode == 1:
        return CheckResult(CRIT, False, f"{params.host}: нет ответа на ping",
                           {"host": params.host, "count": params.count})
    error = _safe(result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}")
    hint = "если ping не может открыть сокет (нужен cap_net_raw или setuid ping), используйте tcp_check"
    return CheckResult(ERROR, None, f"ping: {error}", {"error": error, "hint": hint})


_UPS_CRIT_TOKENS = frozenset({"OB", "LB", "FSD", "OFF"})
_UPS_WARN_TOKENS = frozenset({"RB", "OVER", "DISCHRG"})
_UPS_KNOWN_TOKENS = frozenset({
    "OL", "OB", "LB", "RB", "CHR", "DISCHRG", "BYPASS", "CAL", "OFF", "OVER", "TRIM", "BOOST", "FSD", "AL",
})
_UPS_REASONS = {
    "OB": "работает от батареи",
    "LB": "низкий заряд батареи",
    "RB": "требуется замена батареи",
    "OVER": "перегрузка",
    "FSD": "принудительное отключение (FSD)",
    "OFF": "выход выключен (OFF)",
    "DISCHRG": "разряд батареи",
}


def upsc_target(monitor: UpsNutMonitor) -> str:
    """The NUT target passed to upsc: `<ups>@<host>[:<port>]`."""
    params = monitor.params
    host = params.host
    if params.port is not None:
        host = f"[{host}]:{params.port}" if ":" in host else f"{host}:{params.port}"
    return f"{params.ups}@{host}"


def parse_upsc_output(text: str) -> dict[str, str]:
    """Parse `key: value` lines printed by upsc into a mapping (blank/garbled lines are skipped)."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        key = key.strip()
        if separator and key:
            values[key] = value.strip()
    return values


def _finite_float(data: dict[str, str], key: str) -> float | None:
    raw = data.get(key)
    if raw is None:
        return None
    try:
        number = float(raw)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _ups_token_level(tokens: Sequence[str]) -> str:
    level = OK
    for token in tokens:
        if token in _UPS_CRIT_TOKENS:
            level = worse_level(level, CRIT)
        elif token in _UPS_WARN_TOKENS:
            level = worse_level(level, WARN)
    return level


async def check_ups_nut(monitor: UpsNutMonitor, ctx: CheckContext) -> CheckResult:
    params = monitor.params
    target = upsc_target(monitor)
    result = await ctx.run_command(["upsc", target], ctx.timeout)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or str(result.returncode)
        raise RuntimeError(_safe(f"upsc {target}: {detail}"))
    if not result.stdout.strip():
        raise RuntimeError(_safe(f"upsc {target}: пустой вывод"))
    data = parse_upsc_output(result.stdout)
    if not data:
        raise RuntimeError(_safe(f"upsc {target}: не удалось разобрать вывод"))
    status = data.get("ups.status", "").strip()
    if not status:
        raise RuntimeError(_safe(f"upsc {target}: нет ups.status"))
    tokens = status.split()
    token_level = _ups_token_level(tokens)
    charge = _finite_float(data, "battery.charge")
    level = token_level
    reasons = [
        _UPS_REASONS[token] for token in ("OB", "LB", "RB", "OVER", "FSD", "OFF", "DISCHRG")
        if token in tokens and not (token == "DISCHRG" and "OB" in tokens)
    ]
    thresholds = numeric_thresholds(monitor)
    if charge is not None and thresholds is not None:
        warn, crit = thresholds
        if charge <= crit:
            charge_level = CRIT
        elif charge <= warn:
            charge_level = WARN
        else:
            charge_level = OK
        level = worse_level(level, charge_level)
        if charge_level != OK and "LB" not in tokens:
            reasons.append("низкий заряд батареи")
    if not reasons:
        reasons.append("работает от сети" if "OL" in tokens else f"статус {status}")
    note = f" (заряд {charge:g}%)" if charge is not None else ""
    details: dict[str, Any] = {
        "ups": params.ups,
        "host": params.host,
        "status": status,
        "status_flags": tokens,
        "unknown_flags": [token for token in tokens if token not in _UPS_KNOWN_TOKENS],
        "status_level": token_level,
        "charge": charge,
        "load": _finite_float(data, "ups.load"),
        "voltage": _finite_float(data, "battery.voltage"),
    }
    if params.port is not None:
        details["port"] = params.port
    return CheckResult(level, charge, f"ИБП {params.ups}: {', '.join(reasons)}{note}", details)


async def check_tailscale(monitor: TailscaleStatusMonitor, ctx: CheckContext) -> CheckResult:
    binary = ctx.policy.network.tailscale.bin
    result = await ctx.run_command([binary, "status", "--json"], ctx.timeout)
    if result.returncode != 0:
        raise RuntimeError(_safe(f"tailscale status: {result.stderr.strip() or result.stdout.strip() or result.returncode}"))
    try:
        payload = json.loads(result.stdout or "null")
    except ValueError:
        raise RuntimeError("tailscale status: некорректный JSON") from None
    if not isinstance(payload, dict):
        raise RuntimeError("tailscale status: ожидался объект JSON")
    state = str(payload.get("BackendState") or "unknown")
    required = list(monitor.params.required_peers)
    peers = payload.get("Peer") if isinstance(payload.get("Peer"), dict) else {}
    peer_values = [peer for peer in peers.values() if isinstance(peer, dict)] if isinstance(peers, dict) else []
    if state != "Running":
        return CheckResult(CRIT, False, f"tailscale: {state}",
                           {"backend_state": state, "offline_peers": required})
    offline: list[str] = []
    for wanted in required:
        found: dict[str, Any] | None = None
        for peer in peer_values:
            host = str(peer.get("HostName") or "")
            dns = str(peer.get("DNSName") or "").rstrip(".")
            ips = peer.get("TailscaleIPs") if isinstance(peer.get("TailscaleIPs"), list) else []
            if wanted == host or wanted.rstrip(".") == dns or wanted in [str(ip) for ip in ips]:
                found = peer
                break
        if found is None or found.get("Online") is not True:
            offline.append(wanted)
    if offline:
        return CheckResult(CRIT, False, f"tailscale: офлайн пиры: {', '.join(offline)}",
                           {"backend_state": state, "offline_peers": offline})
    return CheckResult(OK, True, f"tailscale: Running{', пиров ' + str(len(required)) if required else ''}",
                       {"backend_state": state, "offline_peers": []})


CHECKS: dict[str, Callable[[Any, CheckContext], Awaitable[CheckResult]]] = {
    "disk_usage": check_disk_usage,
    "memory": check_memory,
    "load": check_load,
    "temperature": check_temperature,
    "systemd_failed": check_systemd_failed,
    "service_active": check_service_active,
    "journal_errors": check_journal_errors,
    "http_check": check_http,
    "tcp_check": check_tcp,
    "battery": check_battery,
    "file_age": check_file_age,
    "tailscale_status": check_tailscale,
    "ping_check": check_ping,
    "ups_nut": check_ups_nut,
}


async def run_check(monitor: MonitorConfig, ctx: CheckContext) -> CheckResult:
    return await CHECKS[monitor.type](monitor, ctx)
