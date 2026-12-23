"""Live checks against the real systemd-run --user (skipped where it is unavailable)."""

import asyncio
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from assistantd.config.models import PolicyConfig
from assistantd.manual_run import ManualRunner, execute_command


def _systemd_user_available() -> bool:
    if not (shutil.which("systemd-run") and shutil.which("systemctl")):
        return False
    try:
        probe = subprocess.run(
            ["systemd-run", "--user", "--quiet", "--pipe", "--wait", "--collect", "--", "/bin/true"],
            capture_output=True, timeout=15)
    except Exception:
        return False
    return probe.returncode == 0


pytestmark = pytest.mark.skipif(not _systemd_user_available(), reason="systemd --user is not available")


def shell_runner(timeout="5s"):
    policy = PolicyConfig.model_validate({
        "telegram": {"allowed_user_ids": [1], "manual": {
            "confirm": True, "shell": {"enabled": True, "timeout": timeout, "max_output": 4096}}}})
    return ManualRunner(config_dir=Path.home(), policy_provider=lambda: policy, home=Path.home())


async def _unit_stopped(unit: str) -> bool:
    for _ in range(40):
        probe = subprocess.run(["systemctl", "--user", "is-active", f"{unit}.service"],
                               capture_output=True, text=True, timeout=10)
        if probe.stdout.strip() != "active":
            return True
        await asyncio.sleep(0.05)
    return False


async def test_real_shell_command_runs_and_returns_output():
    runner = shell_runner()
    prepared, error = runner.shell_command("echo live")
    assert error is None
    outcome = await runner.run(prepared)
    assert outcome.ok and outcome.stdout.strip() == "live"
    assert await _unit_stopped(prepared.unit)


async def test_real_timeout_ends_the_unit():
    runner = shell_runner(timeout="1s")
    prepared, _ = runner.shell_command("sleep 20")
    started = time.monotonic()
    outcome = await runner.run(prepared)
    assert outcome.timed_out is True and outcome.ok is False
    assert time.monotonic() - started < 8
    assert await _unit_stopped(prepared.unit)


async def test_real_cancel_stops_the_unit():
    runner = shell_runner(timeout="30s")
    prepared, _ = runner.shell_command("sleep 20")
    task = asyncio.create_task(execute_command(
        list(prepared.argv), timeout_seconds=prepared.timeout_seconds, max_output=4096, unit=prepared.unit))
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _unit_stopped(prepared.unit)
