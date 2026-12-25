"""Live checks against the real systemd-run --user (skipped where it is unavailable)."""

import asyncio
import os
import shlex
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from assistantd.audit import AuditLogger
from assistantd.bus import Event
from assistantd.config.loader import ConfigLoader
from assistantd.config.models import PolicyConfig
from assistantd.executor.service import RunExecutor
from assistantd.manual_run import ManualRunner, execute_command
from assistantd.rules.engine import RuleEngine
from assistantd.store.db import Database
from assistantd.store.definitions import DefinitionStateRepo
from assistantd.store.outbox import OutboxRepo
from assistantd.store.runs import RunRepo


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


async def test_real_rule_executor_sandbox_and_readwrite_paths():
    repo = Path(__file__).resolve().parents[1]
    resolved = repo.resolve()
    if any(resolved.is_relative_to(Path(prefix)) for prefix in ("/tmp", "/var/tmp")):
        pytest.skip("PrivateTmp=yes hides /tmp and /var/tmp; live rule sandbox needs a config outside them")
    root = Path(tempfile.mkdtemp(prefix=".rule-live-", dir=resolved))
    db = None
    try:
        cfg = root / "cfg"
        scripts = cfg / "scripts"
        outdir = root / "out"
        scripts.mkdir(parents=True)
        outdir.mkdir()
        outfile = outdir / "result.txt"
        script = scripts / "probe.sh"
        script.write_text(
            "#!/bin/sh\nset -eu\n"
            f"echo \"arg=$1\" > {shlex.quote(str(outfile))}\n"
            "test -n \"${INVOCATION_ID:-}\"\n"
            "echo rule-live-stdout\n")
        os.chmod(script, 0o755)
        (cfg / "policy.yaml").write_text(f"""scripts:
  probe:
    path: scripts/probe.sh
    timeout: 10s
    sandbox:
      read_write_paths: ["{outdir}"]
      memory_max: 128M
      cpu_quota: "50%"
defaults:
  step_max_output_bytes: 4096
""")
        (cfg / "rules.yaml").write_text("""rules:
  - id: live-rule
    when: {event: monitor.state_changed, match: {monitor_id: live}}
    steps:
      - name: probe-step
        tool: run_script
        args: {name: probe, args: ["{event.value}"]}
""")
        snapshot = ConfigLoader(cfg).load_initial()
        db = Database(root / "state.db")
        db.open()
        now = datetime.now(timezone.utc)
        outbox, audit = OutboxRepo(db), AuditLogger(db)
        runs, definitions = RunRepo(db), DefinitionStateRepo(db)
        executor = RunExecutor(
            db=db, snapshot_provider=lambda: snapshot, outbox=outbox, audit=audit,
            config_dir=cfg, runs=runs, definitions=definitions)
        engine = RuleEngine(
            db=db, snapshot=snapshot, outbox=outbox, audit=audit, runs=runs, definitions=definitions)
        engine.handle_event(Event(
            id=1, type="monitor.state_changed", ts=now,
            payload={"monitor_id": "live", "state": "crit", "value": 42}))
        assert await executor.run_next() is True
        run = runs.list()[0]
        step = runs.steps(run.id)[0]
        assert run.status == "succeeded" and run.error is None
        assert step.status == "succeeded" and step.exit_code == 0 and step.error is None
        assert "rule-live-stdout" in (step.stdout_tail or "")
        assert outfile.read_text().strip() == "arg=42"
    finally:
        if db is not None:
            db.close()
        shutil.rmtree(root, ignore_errors=True)
