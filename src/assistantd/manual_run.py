"""Manual control from Telegram (spec §10.2, levels 2-3): prepared systemd-run commands and bounded execution.

Every command runs as the user through `systemd-run --user` with `NoNewPrivileges=yes`,
`PrivateTmp=yes` and `RuntimeMaxSec`; there is no sudo. The argv is built here as a list (no
shell): a `/run` script goes through the sandbox properties of the script, a `/sh` command is
`/bin/sh -c <command>` in the user's home.
"""

import asyncio
import os
import shlex
import signal
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from .config.models import PolicyConfig, ScriptConfig
from .timeutil import parse_duration

SYSTEMD_RUN = "systemd-run"
SHELL = "/bin/sh"
TIMEOUT_GRACE = 5.0
MAX_RUN_ARGS = 32
MAX_ARG_LENGTH = 4096
KIND_SCRIPT = "manual_run"
KIND_JOB = "manual_job"
KIND_SHELL = "manual_shell"


@dataclass(frozen=True)
class ManualOutcome:
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    error: str | None = None
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return self.error is None and not self.timed_out and self.exit_code == 0


@dataclass(frozen=True)
class PreparedCommand:
    kind: str
    target: str                     # имя скрипта или "shell"
    argv: tuple[str, ...]
    timeout_seconds: int
    max_output: int
    args: tuple[str, ...] = ()
    command: str | None = None
    description: str = ""           # точная команда для сообщения подтверждения


def split_run_arguments(rest: str) -> tuple[str, tuple[str, ...]]:
    """`<имя> [аргументы…]` → имя и argv словами (как shlex, без запуска shell)."""
    try:
        words = shlex.split(rest, posix=True)
    except ValueError:
        raise ValueError("не удалось разобрать аргументы (проверьте кавычки)") from None
    if not words:
        raise ValueError("нужно имя: /run <имя> [аргументы…]")
    name, args = words[0], tuple(words[1:])
    if len(args) > MAX_RUN_ARGS:
        raise ValueError(f"слишком много аргументов (не больше {MAX_RUN_ARGS})")
    for arg in args:
        if len(arg) > MAX_ARG_LENGTH:
            raise ValueError(f"аргумент длиннее {MAX_ARG_LENGTH} символов")
    return name, args


def shell_properties(timeout_seconds: int) -> list[str]:
    return ["NoNewPrivileges=yes", "PrivateTmp=yes", f"RuntimeMaxSec={timeout_seconds}s"]


def script_properties(script: ScriptConfig, timeout_seconds: int) -> list[str]:
    properties = ["NoNewPrivileges=yes", "PrivateTmp=yes", f"RuntimeMaxSec={timeout_seconds}s", "ProtectSystem=strict"]
    sandbox = script.sandbox
    if sandbox.read_write_paths:
        properties.append("ReadWritePaths=" + " ".join(sandbox.read_write_paths))
    if sandbox.memory_max:
        properties.append(f"MemoryMax={sandbox.memory_max}")
    if sandbox.cpu_quota:
        properties.append(f"CPUQuota={sandbox.cpu_quota}")
    return properties


def systemd_run_argv(
    *, properties: Sequence[str], working_directory: Path | None, argv: Sequence[str],
) -> list[str]:
    command = [SYSTEMD_RUN, "--user", "--quiet", "--pipe", "--wait", "--collect"]
    for prop in properties:
        command += ["-p", prop]
    if working_directory is not None:
        command.append(f"--working-directory={working_directory}")
    command.append("--")
    command += list(argv)
    return command


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def _drain_tail(stream: asyncio.StreamReader, limit: int) -> tuple[str, bool]:
    """Read the stream to the end keeping only the last `limit` bytes."""
    buffer = bytearray()
    truncated = False
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        buffer.extend(chunk)
        if len(buffer) > limit:
            del buffer[: len(buffer) - limit]
            truncated = True
    return buffer.decode("utf-8", "replace"), truncated


async def execute_command(
    argv: Sequence[str], *, timeout_seconds: int, max_output: int, grace_seconds: float = TIMEOUT_GRACE,
) -> ManualOutcome:
    """Run one prepared command, bounded in time and output per stream."""
    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, start_new_session=True)
    except OSError as exc:
        program = argv[0] if argv else "команду"
        return ManualOutcome(exit_code=None, error=f"не удалось запустить {program}: {exc.strerror or type(exc).__name__}")
    out_task = asyncio.create_task(_drain_tail(proc.stdout, max_output))
    err_task = asyncio.create_task(_drain_tail(proc.stderr, max_output))
    timed_out = False
    try:
        try:
            await asyncio.wait_for(proc.wait(), timeout=timeout_seconds + grace_seconds)
        except TimeoutError:
            timed_out = True
            _kill_group(proc)
            await proc.wait()
    except asyncio.CancelledError:
        _kill_group(proc)
        await asyncio.gather(proc.wait(), return_exceptions=True)
        for task in (out_task, err_task):
            task.cancel()
        await asyncio.gather(out_task, err_task, return_exceptions=True)
        raise
    stdout, out_truncated = await out_task
    stderr, err_truncated = await err_task
    elapsed = time.monotonic() - started
    if not timed_out and proc.returncode not in (0, None) and elapsed >= timeout_seconds:
        # systemd-run returned after the whole RuntimeMaxSec: the unit was stopped by the timeout
        timed_out = True
    return ManualOutcome(
        exit_code=proc.returncode, stdout=stdout, stderr=stderr, timed_out=timed_out,
        truncated=out_truncated or err_truncated,
    )


def format_outcome(prepared: PreparedCommand, outcome: ManualOutcome) -> str:
    """What a person reads in the chat: the code (or timeout), then the tails of both streams."""
    subject = f"Скрипт «{prepared.target}»" if prepared.kind == KIND_SCRIPT else "Команда"
    if outcome.error is not None:
        head = f"❌ {subject}: ошибка запуска — {outcome.error}"
    elif outcome.timed_out:
        head = f"❌ {subject}: таймаут (лимит {prepared.timeout_seconds} с)"
    elif outcome.ok:
        head = f"✅ {subject} выполнен (код 0)" if prepared.kind == KIND_SCRIPT else "✅ Команда выполнена (код 0)"
    else:
        head = f"❌ {subject} завершился с кодом {outcome.exit_code}"
    parts = [head]
    if outcome.stdout.strip():
        parts.append(f"stdout:\n{outcome.stdout.rstrip()}")
    if outcome.stderr.strip():
        parts.append(f"stderr:\n{outcome.stderr.rstrip()}")
    if outcome.truncated:
        parts.append(f"… вывод обрезан (лимит {prepared.max_output} байт на поток)")
    return "\n\n".join(parts)


class ManualRunner:
    """Builds the systemd-run command of the current policy and runs it; no database, no audit."""

    def __init__(
        self,
        *,
        config_dir: Path,
        policy_provider: Callable[[], PolicyConfig],
        home: Path | None = None,
        execute: Callable[..., Awaitable[ManualOutcome]] = execute_command,
        grace_seconds: float = TIMEOUT_GRACE,
    ) -> None:
        self._config_dir = Path(config_dir)
        self._policy_provider = policy_provider
        self._home = Path.home() if home is None else Path(home)
        self._execute = execute
        self._grace_seconds = grace_seconds

    def _manual(self):
        telegram = self._policy_provider().telegram
        return None if telegram is None else telegram.manual

    def confirm_required(self) -> bool:
        manual = self._manual()
        return True if manual is None else manual.confirm

    def dry_run(self) -> bool:
        return bool(self._policy_provider().defaults.dry_run)

    def shell_enabled(self) -> bool:
        manual = self._manual()
        return False if manual is None else manual.shell.enabled

    def confirmation_timeout(self) -> timedelta:
        return parse_duration(self._policy_provider().defaults.confirmation_timeout)

    def script_command(self, name: str, args: Sequence[str]) -> tuple[PreparedCommand | None, str | None]:
        policy = self._policy_provider()
        script = policy.scripts.get(name)
        if script is None:
            return None, f"скрипт или job «{name}» не найден"
        path = (self._config_dir / script.path).resolve()
        timeout = int(parse_duration(script.timeout).total_seconds())
        argv = systemd_run_argv(
            properties=script_properties(script, timeout), working_directory=path.parent,
            argv=[str(path), *args])
        description = (
            f"/run {shlex.join([name, *args])}\nфайл: {path}\nтаймаут: {timeout} с")
        prepared = PreparedCommand(
            kind=KIND_SCRIPT, target=name, argv=tuple(argv), timeout_seconds=timeout,
            max_output=policy.defaults.step_max_output_bytes, args=tuple(args), description=description)
        return prepared, None

    def shell_command(self, command: str) -> tuple[PreparedCommand | None, str | None]:
        manual = self._manual()
        if manual is None or not manual.shell.enabled:
            return None, "/sh выключен в policy (telegram.manual.shell.enabled=false)"
        timeout = int(parse_duration(manual.shell.timeout).total_seconds())
        argv = systemd_run_argv(
            properties=shell_properties(timeout), working_directory=self._home,
            argv=[SHELL, "-c", command])
        description = f"/sh {command}\nрабочий каталог: {self._home}\nтаймаут: {timeout} с"
        prepared = PreparedCommand(
            kind=KIND_SHELL, target="shell", argv=tuple(argv), timeout_seconds=timeout,
            max_output=manual.shell.max_output, command=command, description=description)
        return prepared, None

    async def run(self, prepared: PreparedCommand) -> ManualOutcome:
        try:
            return await self._execute(
                list(prepared.argv), timeout_seconds=prepared.timeout_seconds,
                max_output=prepared.max_output, grace_seconds=self._grace_seconds)
        except Exception as exc:          # a bug must become an answer in the chat, not a lost update
            return ManualOutcome(exit_code=None, error=f"ошибка запуска: {type(exc).__name__}")
