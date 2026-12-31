"""Manual control from Telegram (spec §10.2, levels 2-3): prepared systemd-run commands and bounded execution.

Every command runs as the user through `systemd-run --user` with `NoNewPrivileges=yes`,
`PrivateTmp=yes` and `RuntimeMaxSec`; there is no sudo. The argv is built here as a list (no
shell): a `/run` script goes through the sandbox properties of the script, a `/sh` command is
`/bin/sh -c <command>` in the user's home.
"""

import asyncio
import os
import secrets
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
DRAIN_GRACE = 1.0
UNIT_PREFIX = "assistantd-manual-"
STOP_TIMEOUT = 3.0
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
    unit: str | None = None         # имя transient-юнита (--unit=...), чтобы остановить его при отмене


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
    unit: str | None = None,
) -> list[str]:
    command = [SYSTEMD_RUN, "--user", "--quiet", "--pipe", "--wait", "--collect"]
    if unit is not None:
        command.append(f"--unit={unit}")
    for prop in properties:
        command += ["-p", prop]
    if working_directory is not None:
        command.append(f"--working-directory={working_directory}")
    command.append("--")
    command += list(argv)
    return command


def _new_unit() -> str:
    return f"{UNIT_PREFIX}{os.getpid()}-{secrets.token_hex(4)}"


def _kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


async def _stop_unit(unit: str) -> None:
    """Stop the transient unit of this command: killing the systemd-run client is not enough."""
    target = unit if unit.endswith(".service") else f"{unit}.service"
    for args in (["systemctl", "--user", "kill", "--signal=SIGKILL", target],
                 ["systemctl", "--user", "stop", target]):
        try:
            tool = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL)
        except OSError:
            return
        try:
            await asyncio.wait_for(tool.wait(), timeout=STOP_TIMEOUT)
        except TimeoutError:
            tool.kill()
            await tool.wait()


async def stop_units(units: Sequence[str]) -> None:
    """Stop transient units left behind by a crashed daemon (startup recovery)."""
    for unit in units:
        await _stop_unit(unit)


async def _wait_main_exit(proc: asyncio.subprocess.Process, timeout: float) -> None:
    """Wait for the main PID, not for EOF from pipes inherited by descendants.

    On Python 3.12 Process.wait() can stay pending until all pipe transports
    close, even after the subprocess has exited. The returncode is updated
    by asyncio's child watcher independently of the pipes.
    """
    async with asyncio.timeout(timeout):
        while proc.returncode is None:
            await asyncio.sleep(0.01)


async def _terminate(proc: asyncio.subprocess.Process, pgid: int, unit: str | None) -> None:
    if unit is not None:
        await _stop_unit(unit)       # the unit lives in the user manager, not in our process group
    _kill_group(pgid)
    try:
        await _wait_main_exit(proc, STOP_TIMEOUT)
    except TimeoutError:
        pass


class _TailReader:
    """Reads one stream to the end keeping only the last `limit` bytes; readable after a cancel."""

    def __init__(self, stream: asyncio.StreamReader, limit: int) -> None:
        self._stream = stream
        self._limit = limit
        self._buffer = bytearray()
        self.truncated = False

    async def run(self) -> None:
        while True:
            chunk = await self._stream.read(4096)
            if not chunk:
                break
            self._buffer.extend(chunk)
            if len(self._buffer) > self._limit:
                del self._buffer[: len(self._buffer) - self._limit]
                self.truncated = True

    def result(self) -> tuple[str, bool]:
        return self._buffer.decode("utf-8", "replace"), self.truncated


async def execute_command(
    argv: Sequence[str], *, timeout_seconds: int, max_output: int, grace_seconds: float = TIMEOUT_GRACE,
    unit: str | None = None,
) -> ManualOutcome:
    """Run one prepared command, bounded in time (the whole life) and output per stream."""
    started = time.monotonic()
    loop = asyncio.get_running_loop()
    try:
        # Keep the transport returned by the event loop so it can be closed
        # explicitly on cancellation or when a stray child holds a pipe open.
        transport, protocol = await loop.subprocess_exec(
            lambda: asyncio.subprocess.SubprocessStreamProtocol(limit=65536, loop=loop),
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, start_new_session=True)
        proc = asyncio.subprocess.Process(transport, protocol, loop)
    except OSError as exc:
        program = argv[0] if argv else "команду"
        return ManualOutcome(exit_code=None, error=f"не удалось запустить {program}: {exc.strerror or type(exc).__name__}")
    pgid = proc.pid                 # start_new_session=True: the child leads its own process group
    out_reader, err_reader = _TailReader(proc.stdout, max_output), _TailReader(proc.stderr, max_output)
    out_task, err_task = asyncio.create_task(out_reader.run()), asyncio.create_task(err_reader.run())
    timed_out = False
    try:
        try:
            await _wait_main_exit(proc, timeout_seconds + grace_seconds)
        except TimeoutError:
            timed_out = True
            await _terminate(proc, pgid, unit)
        else:
            _kill_group(pgid)       # the main process is over; its background children go with it
        # a stray child may still hold a pipe, so the drain is bounded too
        drain_timed_out = False
        try:
            await asyncio.wait_for(asyncio.gather(out_task, err_task), timeout=DRAIN_GRACE)
        except TimeoutError:
            drain_timed_out = True
            for task in (out_task, err_task):
                task.cancel()
            await asyncio.gather(out_task, err_task, return_exceptions=True)
        stdout, out_truncated = out_reader.result()
        stderr, err_truncated = err_reader.result()
    except asyncio.CancelledError:
        await _terminate(proc, pgid, unit)
        for task in (out_task, err_task):
            task.cancel()
        await asyncio.gather(out_task, err_task, return_exceptions=True)
        raise
    finally:
        # Closing now also disconnects pipes from descendants that escaped
        # the process group, rather than relying on finalization after loop close.
        transport.close()
    elapsed = time.monotonic() - started
    if not timed_out and proc.returncode is not None and proc.returncode > 0 and elapsed >= timeout_seconds:
        # systemd-run returned after the whole RuntimeMaxSec: the unit was stopped by the timeout
        timed_out = True
    return ManualOutcome(
        exit_code=proc.returncode, stdout=stdout, stderr=stderr, timed_out=timed_out,
        truncated=out_truncated or err_truncated or drain_timed_out,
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

    def otp_enabled(self) -> bool:
        manual = self._manual()
        return manual is not None and manual.otp.enabled

    def dry_run(self) -> bool:
        return bool(self._policy_provider().defaults.dry_run)

    def shell_enabled(self) -> bool:
        manual = self._manual()
        return False if manual is None else manual.shell.enabled

    def confirmation_timeout(self) -> timedelta:
        return parse_duration(self._policy_provider().defaults.confirmation_timeout)

    def script_command(
        self, name: str, args: Sequence[str], *, unit: str | None = None,
    ) -> tuple[PreparedCommand | None, str | None]:
        policy = self._policy_provider()
        script = policy.scripts.get(name)
        if script is None:
            return None, f"скрипт или job «{name}» не найден"
        path = (self._config_dir / script.path).resolve()
        timeout = int(parse_duration(script.timeout).total_seconds())
        unit = _new_unit() if unit is None else unit       # the confirmation keeps one unit for its whole life
        argv = systemd_run_argv(
            properties=script_properties(script, timeout), working_directory=path.parent,
            argv=[str(path), *args], unit=unit)
        description = (
            f"/run {shlex.join([name, *args])}\nфайл: {path}\nтаймаут: {timeout} с")
        prepared = PreparedCommand(
            kind=KIND_SCRIPT, target=name, argv=tuple(argv), timeout_seconds=timeout,
            max_output=policy.defaults.step_max_output_bytes, args=tuple(args), description=description,
            unit=unit)
        return prepared, None

    def shell_command(
        self, command: str, *, unit: str | None = None,
    ) -> tuple[PreparedCommand | None, str | None]:
        manual = self._manual()
        if manual is None or not manual.shell.enabled:
            return None, "/sh выключен в policy (telegram.manual.shell.enabled=false)"
        timeout = int(parse_duration(manual.shell.timeout).total_seconds())
        unit = _new_unit() if unit is None else unit       # the confirmation keeps one unit for its whole life
        argv = systemd_run_argv(
            properties=shell_properties(timeout), working_directory=self._home,
            argv=[SHELL, "-c", command], unit=unit)
        description = f"/sh {command}\nрабочий каталог: {self._home}\nтаймаут: {timeout} с"
        prepared = PreparedCommand(
            kind=KIND_SHELL, target="shell", argv=tuple(argv), timeout_seconds=timeout,
            max_output=manual.shell.max_output, command=command, description=description, unit=unit)
        return prepared, None

    async def run(self, prepared: PreparedCommand) -> ManualOutcome:
        try:
            return await self._execute(
                list(prepared.argv), timeout_seconds=prepared.timeout_seconds,
                max_output=prepared.max_output, grace_seconds=self._grace_seconds, unit=prepared.unit)
        except Exception as exc:          # a bug must become an answer in the chat, not a lost update
            return ManualOutcome(exit_code=None, error=f"ошибка запуска: {type(exc).__name__}")
