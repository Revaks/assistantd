"""Manual control primitives (spec §5.2, §10.2): run/shell command building and bounded execution."""

import asyncio
import time
from datetime import timedelta
from pathlib import Path

import pytest

from assistantd import manual_run
from assistantd.config.models import PolicyConfig
from assistantd.manual_run import (
    KIND_SCRIPT,
    KIND_SHELL,
    ManualOutcome,
    ManualRunner,
    execute_command,
    format_outcome,
    script_properties,
    shell_properties,
    split_run_arguments,
    systemd_run_argv,
)
from assistantd.timeutil import parse_duration

SCRIPT = "scripts/backup.sh"


def policy(doc_extra=None, *, confirm=True, shell_enabled=False, shell_timeout="60s", shell_max=4096,
           dry_run=False, scripts=None):
    doc = {
        "telegram": {"allowed_user_ids": [1], "manual": {
            "confirm": confirm,
            "shell": {"enabled": shell_enabled, "timeout": shell_timeout, "max_output": shell_max}}},
        "scripts": scripts if scripts is not None else {
            "backup": {"path": SCRIPT, "timeout": "30s", "sandbox": {
                "read_write_paths": ["/tmp", "/var/tmp"], "memory_max": "256M", "cpu_quota": "50%"}}},
        "defaults": {"dry_run": dry_run},
    }
    return PolicyConfig.model_validate(doc)


def runner(tmp_path, current_policy, execute=None):
    return ManualRunner(config_dir=tmp_path, policy_provider=lambda: current_policy,
                        home=tmp_path / "home", execute=execute or (lambda *a, **k: None))


# --- argument splitting ----------------------------------------------------


def test_split_run_arguments_uses_shlex_rules():
    assert split_run_arguments("backup --fast 'two words' \"a b\"") == (
        "backup", ("--fast", "two words", "a b"))
    assert split_run_arguments("  backup  ") == ("backup", ())


@pytest.mark.parametrize("rest, message", [
    ("", "нужно имя"),
    ("'unclosed", "кавычки"),
    ("backup " + " ".join(["a"] * 33), "слишком много аргументов"),
    ("backup " + "a" * 4097, "длиннее 4096"),
])
def test_split_run_arguments_refuses_bad_input(rest, message):
    with pytest.raises(ValueError, match=message):
        split_run_arguments(rest)


# --- argv and properties ---------------------------------------------------


def test_shell_properties_have_no_protect_system():
    assert shell_properties(60) == ["NoNewPrivileges=yes", "PrivateTmp=yes", "RuntimeMaxSec=60s"]


def test_script_properties_add_the_script_sandbox():
    script = policy().scripts["backup"]
    props = script_properties(script, 30)
    assert props[:4] == ["NoNewPrivileges=yes", "PrivateTmp=yes", "RuntimeMaxSec=30s", "ProtectSystem=strict"]
    assert "ReadWritePaths=/tmp /var/tmp" in props and "MemoryMax=256M" in props and "CPUQuota=50%" in props


def test_systemd_run_argv_puts_user_arguments_after_the_double_dash():
    argv = systemd_run_argv(properties=["NoNewPrivileges=yes"], working_directory=Path("/tmp"),
                            argv=["/bin/sh", "-c", "--user; rm -rf /"], unit="assistantd-manual-x")
    assert argv[:7] == ["systemd-run", "--user", "--quiet", "--pipe", "--wait", "--collect",
                        "--unit=assistantd-manual-x"]
    assert argv[7:9] == ["-p", "NoNewPrivileges=yes"]
    assert argv[9] == "--working-directory=/tmp"
    separator = argv.index("--")
    assert separator == 10
    assert argv[separator + 1:] == ["/bin/sh", "-c", "--user; rm -rf /"]   # не опции systemd-run
    plain = systemd_run_argv(properties=[], working_directory=None, argv=["/bin/true"])
    assert plain[:6] == ["systemd-run", "--user", "--quiet", "--pipe", "--wait", "--collect"]
    assert "--unit=assistantd-manual-x" not in plain


def test_script_command_builds_the_sandboxed_command(tmp_path):
    prepared, error = runner(tmp_path, policy()).script_command("backup", ["--fast", "two words"])
    assert error is None
    argv = list(prepared.argv)
    separator = argv.index("--")
    assert argv[separator:] == ["--", str((tmp_path / SCRIPT).resolve()), "--fast", "two words"]
    assert f"--working-directory={tmp_path / 'scripts'}" in argv
    assert "RuntimeMaxSec=30s" in argv and "ProtectSystem=strict" in argv
    assert (prepared.kind, prepared.target, prepared.timeout_seconds, prepared.max_output) == (
        KIND_SCRIPT, "backup", 30, 65536)
    assert "/run backup --fast 'two words'" in prepared.description
    assert str((tmp_path / SCRIPT).resolve()) in prepared.description
    assert "таймаут: 30 с" in prepared.description
    assert prepared.unit.startswith("assistantd-manual-") and f"--unit={prepared.unit}" in argv


def test_durations_are_normalized_to_seconds(tmp_path):
    scripts = {"slow": {"path": SCRIPT, "timeout": "2m"}}
    prepared, error = runner(tmp_path, policy(scripts=scripts)).script_command("slow", [])
    assert error is None and prepared.timeout_seconds == 120
    assert "RuntimeMaxSec=120s" in prepared.argv

    prepared_shell, error = runner(tmp_path, policy(shell_enabled=True, shell_timeout="2m")).shell_command("true")
    assert error is None and prepared_shell.timeout_seconds == 120
    assert "RuntimeMaxSec=120s" in prepared_shell.argv
    assert "таймаут: 120 с" in prepared_shell.description


def test_shell_command_is_disabled_by_default_and_enabled_by_policy(tmp_path):
    prepared, error = runner(tmp_path, policy()).shell_command("echo hi")
    assert prepared is None and "выключен в policy" in error

    prepared, error = runner(tmp_path, policy(shell_enabled=True, shell_timeout="45s", shell_max=2048)).shell_command("echo -n hi")
    assert error is None
    argv = list(prepared.argv)
    separator = argv.index("--")
    assert argv[separator:] == ["--", "/bin/sh", "-c", "echo -n hi"]
    assert f"--working-directory={tmp_path / 'home'}" in argv
    props = [argv[i + 1] for i, item in enumerate(argv) if item == "-p"]
    assert props == ["NoNewPrivileges=yes", "PrivateTmp=yes", "RuntimeMaxSec=45s"]
    assert not any(prop.startswith("ProtectSystem") for prop in props)
    assert (prepared.kind, prepared.target, prepared.timeout_seconds, prepared.max_output) == (
        KIND_SHELL, "shell", 45, 2048)
    assert prepared.description.startswith("/sh echo -n hi")
    assert f"рабочий каталог: {tmp_path / 'home'}" in prepared.description
    assert "таймаут: 45 с" in prepared.description
    assert prepared.unit.startswith("assistantd-manual-") and f"--unit={prepared.unit}" in argv
    other, _ = runner(tmp_path, policy(shell_enabled=True)).shell_command("true")
    assert other.unit != prepared.unit


def test_unknown_script_name_is_an_error(tmp_path):
    prepared, error = runner(tmp_path, policy()).script_command("missing", [])
    assert prepared is None and "скрипт или job «missing» не найден" in error


def test_runner_reads_confirm_dry_run_and_timeout_from_policy():
    assert runner(Path("/tmp"), policy(confirm=True)).confirm_required() is True
    assert runner(Path("/tmp"), policy(confirm=False)).confirm_required() is False
    assert runner(Path("/tmp"), policy(dry_run=False)).dry_run() is False
    assert runner(Path("/tmp"), policy(dry_run=True)).dry_run() is True
    assert runner(Path("/tmp"), policy()).confirmation_timeout() == timedelta(minutes=10)
    assert parse_duration("10m") == timedelta(minutes=10)


# --- execution and formatting ----------------------------------------------


async def test_execute_command_captures_code_and_both_streams():
    outcome = await execute_command(["/bin/sh", "-c", "echo out; echo err >&2; exit 3"],
                                    timeout_seconds=5, max_output=1024)
    assert (outcome.exit_code, outcome.stdout, outcome.stderr) == (3, "out\n", "err\n")
    assert outcome.timed_out is False and outcome.ok is False and outcome.error is None


async def test_execute_command_keeps_the_tail_and_marks_truncation():
    outcome = await execute_command(["/bin/sh", "-c", "printf 0123456789; printf abcdef >&2"],
                                    timeout_seconds=5, max_output=4)
    assert outcome.stdout == "6789" and outcome.stderr == "cdef"
    assert outcome.truncated is True and outcome.ok is True


async def test_execute_command_times_out_and_kills_the_child():
    started = time.monotonic()
    outcome = await execute_command(["/bin/sh", "-c", "sleep 10"], timeout_seconds=1, max_output=1024,
                                    grace_seconds=0.1)
    assert outcome.timed_out is True and outcome.exit_code not in (0, None)
    assert time.monotonic() - started < 3


async def test_execute_command_notices_the_timeout_of_the_unit_itself():
    # systemd-run --wait returns the unit's exit code after RuntimeMaxSec: a failure that took the
    # whole timeout is a timeout, a quick failure is not
    outcome = await execute_command(["/bin/sh", "-c", "sleep 1.05; exit 2"], timeout_seconds=1, max_output=1024,
                                    grace_seconds=2.0)
    assert outcome.exit_code == 2 and outcome.timed_out is True
    quick = await execute_command(["/bin/sh", "-c", "exit 2"], timeout_seconds=5, max_output=1024)
    assert quick.exit_code == 2 and quick.timed_out is False


async def test_execute_command_reports_a_missing_program():
    outcome = await execute_command(["/nonexistent/assistantd-tool"], timeout_seconds=5, max_output=1024)
    assert outcome.exit_code is None and "не удалось запустить" in outcome.error
    assert outcome.ok is False


async def test_execute_command_bounds_the_drain_of_a_background_child():
    # setsid puts the child into another session: killing the shell's process group does not reach it,
    # so the pipe stays open and only the bounded drain lets the command finish
    started = time.monotonic()
    outcome = await execute_command(["/bin/sh", "-c", "setsid sleep 3 & sleep 0.2; echo hi"],
                                    timeout_seconds=1, max_output=1024, grace_seconds=0.1)
    assert time.monotonic() - started < 2.2
    assert outcome.exit_code == 0 and outcome.timed_out is False
    assert outcome.stdout == "hi\n" and outcome.truncated is True


async def test_execute_command_kills_a_plain_background_child_right_away():
    started = time.monotonic()
    outcome = await execute_command(["/bin/sh", "-c", "(sleep 5) & echo hi"], timeout_seconds=1,
                                    max_output=1024, grace_seconds=0.1)
    assert time.monotonic() - started < 0.8
    assert outcome.exit_code == 0 and outcome.stdout == "hi\n" and outcome.truncated is False


async def test_timeout_keeps_the_output_printed_before_it():
    outcome = await execute_command(["/bin/sh", "-c", "echo before; sleep 10"], timeout_seconds=1,
                                    max_output=1024, grace_seconds=0.1)
    assert outcome.timed_out is True and outcome.ok is False
    assert "before" in outcome.stdout


async def test_timeout_and_cancel_stop_the_named_unit(monkeypatch):
    stopped = []

    async def fake_stop(unit):
        stopped.append(unit)

    monkeypatch.setattr(manual_run, "_stop_unit", fake_stop)
    outcome = await execute_command(["/bin/sh", "-c", "sleep 5"], timeout_seconds=1, max_output=1024,
                                    grace_seconds=0.1, unit="assistantd-manual-timeout")
    assert outcome.timed_out is True and stopped == ["assistantd-manual-timeout"]

    stopped.clear()
    task = asyncio.create_task(execute_command(["/bin/sh", "-c", "sleep 5"], timeout_seconds=30,
                                               max_output=1024, unit="assistantd-manual-cancel"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped == ["assistantd-manual-cancel"]


async def test_execute_command_cancellation_kills_the_child():
    task = asyncio.create_task(execute_command(["/bin/sh", "-c", "sleep 10"], timeout_seconds=30, max_output=1024))
    await asyncio.sleep(0.05)
    started = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - started < 2


def outcome_prepared(kind, target, timeout=30, max_output=4096):
    from assistantd.manual_run import PreparedCommand
    return PreparedCommand(kind=kind, target=target, argv=(), timeout_seconds=timeout, max_output=max_output)


def test_a_timed_out_outcome_is_never_ok_even_with_a_zero_code():
    assert ManualOutcome(exit_code=0, timed_out=True).ok is False
    assert ManualOutcome(exit_code=0).ok is True


def test_format_outcome_success_and_failure_texts():
    script = outcome_prepared(KIND_SCRIPT, "backup", 30, 65536)
    ok = format_outcome(script, ManualOutcome(exit_code=0, stdout="готово\n"))
    assert ok == "✅ Скрипт «backup» выполнен (код 0)\n\nstdout:\nготово"
    shell = outcome_prepared(KIND_SHELL, "shell", 60, 4096)
    done = format_outcome(shell, ManualOutcome(exit_code=0, stdout="", stderr="warn\n"))
    assert done == "✅ Команда выполнена (код 0)\n\nstderr:\nwarn"
    failed = format_outcome(script, ManualOutcome(exit_code=2, stderr="boom\n"))
    assert failed.startswith("❌ Скрипт «backup» завершился с кодом 2") and "stderr:\nboom" in failed
    timed_out = format_outcome(shell, ManualOutcome(exit_code=None, timed_out=True))
    assert timed_out == "❌ Команда: таймаут (лимит 60 с)"
    launch = format_outcome(script, ManualOutcome(exit_code=None, error="systemd-run не найден"))
    assert launch == "❌ Скрипт «backup»: ошибка запуска — systemd-run не найден"
    cut = format_outcome(script, ManualOutcome(exit_code=0, stdout="x", truncated=True))
    assert "вывод обрезан (лимит 65536 байт на поток)" in cut


async def test_runner_returns_an_outcome_even_when_the_executor_raises(tmp_path):
    async def broken(*args, **kwargs):
        raise RuntimeError("boom")

    r = runner(tmp_path, policy(), execute=broken)
    prepared_cmd, _ = r.script_command("backup", [])
    outcome = await r.run(prepared_cmd)
    assert outcome.ok is False and "ошибка запуска: RuntimeError" in outcome.error


async def test_stop_units_stops_each_named_unit(monkeypatch):
    stopped = []

    async def fake_stop(unit):
        stopped.append(unit)

    monkeypatch.setattr(manual_run, "_stop_unit", fake_stop)
    await manual_run.stop_units(["assistantd-manual-one", "assistantd-manual-two"])
    assert stopped == ["assistantd-manual-one", "assistantd-manual-two"]
