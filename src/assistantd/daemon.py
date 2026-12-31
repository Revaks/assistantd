"""The daemon (spec §4.2, §12): it wires every part together, starts them in order and ends them cleanly."""

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import shutil
import signal
import stat
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__
from .api import Api
from .audit import AuditLogger, redact_text
from .bus import EventBus
from .channels.base import OutboxTransport
from .channels.desktop import DesktopChannel
from .channels.http_server import CURRENT_SERVER, HttpRpcServer
from .channels.telegram import TelegramChannel
from .channels.telegram_commands import (
    TelegramCommandHandler,
    expire_overdue_confirmations,
    recover_confirmations,
    stale_manual_units,
)
from .channels.unix_server import UnixRpcServer
from .config.loader import CONFIG_FILES, ConfigError, ConfigLoader, ConfigSnapshot
from .diagnostics import Check, check as _check, check_config, check_execution_tools, private_path_problem, recent_errors, safe_detail
from .executor.service import RunExecutor
from .housekeeping import Housekeeping
from .jobs.service import JobService
from .llm.provider import LlmProvider
from .llm.service import LlmService, confirmation_message
from .logging_setup import configure_logging
from .monitors import checks as monitor_checks
from .monitors.service import MonitorService
from .outbox_sender import OutboxSender
from .paths import DataPaths
from .reminders import ReminderService
from .rpc import RpcDispatcher
from .otp_rpc import register_otp
from .rules.engine import RuleEngine
from .scheduler import Scheduler
from .manual_run import ManualRunner, stop_units
from .store.confirmations import ConfirmationRepo
from .store.db import Database
from .store.definitions import DefinitionStateRepo
from .store.meta import MetaRepo
from .store.outbox import OutboxRepo
from .store.processed import ProcessedRepo
from .store.reminders import ReminderRepo
from .store.runs import RunRepo
from .systemd_notify import sd_notify
from .timeutil import format_utc, utc_now

log = logging.getLogger(__name__)

WATCHDOG_INTERVAL = 20.0           # spec §4.2: WATCHDOG=1 every 20 s, WatchdogSec=60 in the unit
HOUSEKEEPING_INTERVAL = 86400.0    # spec §4.3: once a day
SHUTDOWN_GRACE = 10.0              # spec §4.2: a step in flight gets this long, then it is cut off
SHUTDOWN_CANCEL_WAIT = 1.0         # once cancelled, a worker gets this long to go away
LOCK_FILE = "daemon.lock"           # one daemon per data directory
FIRST_STARTED_KEY = "first_started_at"
CLEAN_SHUTDOWN_KEY = "last_shutdown_clean"

def _error_text(exc: BaseException) -> str:
    return redact_text(f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__)


def _script_ok(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.stat().st_mode) and os.access(path, os.X_OK)
    except OSError:
        return False


def _ensure_private_directory(directory: Path) -> None:
    """The daemon's own directory: a real directory of this user, made 0700; a symlink is refused.

    chmod follows a symlink, so a link here would let something else decide where the daemon
    writes and whose directory it tightens: the link is named and refused.
    """
    try:
        found = directory.lstat()
    except FileNotFoundError:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        found = directory.lstat()
    if stat.S_ISLNK(found.st_mode):
        raise RuntimeError(f"{directory} is a symbolic link")
    if not stat.S_ISDIR(found.st_mode):
        raise RuntimeError(f"{directory} is not a directory")
    if found.st_uid != os.geteuid():
        raise RuntimeError(f"{directory} belongs to another user")
    os.chmod(directory, 0o700)


class Daemon:
    def __init__(
        self,
        paths: DataPaths,
        *,
        outbox_transports: Mapping[str, OutboxTransport] | None = None,
        notify: Callable[[str], None] | None = None,
        manual_runner: ManualRunner | None = None,
        rule_execute: Callable[..., Awaitable[Any]] | None = None,
        llm_provider: LlmProvider | None = None,
    ) -> None:
        self._paths = paths
        self._injected = dict(outbox_transports or {})
        self._notify = notify if notify is not None else sd_notify
        self._manual_runner = manual_runner          # tests inject one with a fake executor
        self._rule_execute = rule_execute            # tests inject a fake run_script/systemctl executor
        self._llm_provider = llm_provider            # tests inject a fake Ollama

        self._loader: ConfigLoader | None = None
        self._snapshot: ConfigSnapshot | None = None
        self._db: Database | None = None
        self._meta: MetaRepo | None = None
        self._audit: AuditLogger | None = None
        self._processed_repo: ProcessedRepo | None = None
        self._outbox_repo: OutboxRepo | None = None
        self._reminders: ReminderService | None = None
        self._monitors: MonitorService | None = None
        self._rules: RuleEngine | None = None
        self._jobs: JobService | None = None
        self._llm: LlmService | None = None
        self._faults: dict[str, bool] = {"desktop": False, "telegram": False}   # panel scenario switches
        self._executor: RunExecutor | None = None
        self._bus: EventBus | None = None
        self._outbox_sender: OutboxSender | None = None
        self._scheduler: Scheduler | None = None
        self._desktop: DesktopChannel | None = None
        self._telegram: TelegramChannel | None = None
        self._telegram_handler: TelegramCommandHandler | None = None
        self._dispatcher: RpcDispatcher | None = None
        self._api: Api | None = None
        self._unix_server: UnixRpcServer | None = None
        self._http_server: HttpRpcServer | None = None
        self._transports: dict[str, OutboxTransport] | None = None
        self._scheduler_task: asyncio.Task[None] | None = None
        self._outbox_task: asyncio.Task[None] | None = None
        self._housekeeping_task: asyncio.Task[None] | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self._fatal_worker_error: str | None = None
        self._stop_event = asyncio.Event()
        self._stop_task: asyncio.Task[None] | None = None
        self._start_done = asyncio.Event()
        self._starting = False
        self._started = False
        self._lock_fd: int | None = None
        self._reload_lock = asyncio.Lock()
        self._http_start_lock = asyncio.Lock()
        self._deferred_restarts: set[asyncio.Task[None]] = set()
        self._retiring_http: set[HttpRpcServer] = set()   # asked to stop, maybe still finishing
        self._desktop_enabled = False
        self._telegram_enabled = False
        self._telegram_token: str | None = None
        self._started_at: datetime | None = None

    @property
    def snapshot(self) -> ConfigSnapshot:
        """The configuration the daemon works with now; refused before `start()`."""
        if self._snapshot is None:
            raise RuntimeError("the daemon has not started")
        return self._snapshot

    # --- start ---------------------------------------------------------------

    async def start(self) -> None:
        """Prepare the directories, reconcile what an earlier run left, and start serving."""
        if self._started or self._starting:
            raise RuntimeError("the daemon is already running")
        if os.geteuid() == 0:
            raise RuntimeError("assistantd must not run as root: run it as your user (spec §1.2)")
        self._starting = True
        try:
            try:
                self._paths.config_dir.mkdir(parents=True, exist_ok=True)
                _ensure_private_directory(self._paths.data_dir)
                _ensure_private_directory(self._paths.runtime_dir)
                self._take_lock()
                loader = ConfigLoader(self._paths.config_dir)
                snapshot = loader.load_initial()             # a ConfigError propagates: the daemon does not start
                self._loader = loader
                self._snapshot = snapshot
                now = utc_now()
                self._started_at = now
                self._open_database()
                was_unclean = self._take_startup_marker(now)
                self._apply_snapshot_flags(snapshot)
                self._build_service()
                self._build_channels()                       # built before the reconciliation: its alerts know them
                await self._reconcile(now, was_unclean)
                self._build_api_and_servers()
                await self._launch()
            except BaseException:
                await self._cleanup_failed_start()
                raise
            self._started = True
        finally:
            self._starting = False
            self._start_done.set()

    def _take_lock(self) -> None:
        """One daemon per data directory: the lock is held for the whole life of the process."""
        lock_path = self._paths.data_dir / LOCK_FILE
        try:
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except OSError as exc:
            raise RuntimeError(f"{lock_path} could not be opened for locking "
                               f"({exc.strerror or type(exc).__name__})") from None
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("another assistantd is already running") from None
            os.fchmod(fd, 0o600)
        except BaseException:
            os.close(fd)                                 # never leave the descriptor behind half-taken
            raise
        self._lock_fd = fd

    def _release_lock(self) -> None:
        fd, self._lock_fd = self._lock_fd, None
        if fd is not None:
            try:
                os.close(fd)                             # closing the descriptor drops the lock
            except OSError:
                pass

    def _open_database(self) -> None:
        db = Database(self._paths.db_path)
        db.open()                                        # the migrations are applied by open() itself
        self._db = db
        self._meta = MetaRepo(db)
        self._audit = AuditLogger(db)

    def _take_startup_marker(self, now: datetime) -> bool:
        first_started = self._meta.get(FIRST_STARTED_KEY)
        was_unclean = self._meta.get(CLEAN_SHUTDOWN_KEY) == "0" and first_started is not None
        if first_started is None:
            self._meta.set(FIRST_STARTED_KEY, format_utc(now))
        self._meta.set(CLEAN_SHUTDOWN_KEY, "0")
        return was_unclean

    def _apply_snapshot_flags(self, snapshot: ConfigSnapshot) -> None:
        policy = snapshot.policy
        self._desktop_enabled = policy.desktop.enabled
        self._telegram_token = snapshot.telegram_token
        self._telegram_enabled = policy.telegram is not None and snapshot.telegram_token is not None

    def _build_service(self) -> None:
        self._processed_repo = ProcessedRepo(self._db)
        self._outbox_repo = OutboxRepo(self._db)
        self._reminders = ReminderService(
            db=self._db, repo=ReminderRepo(self._db), outbox=self._outbox_repo,
            desktop_enabled=lambda: self._desktop_enabled,
            telegram_enabled=lambda: self._telegram_on(),
            audit=self._audit, on_change=self._wake_scheduler, on_outbox=self._wake_outbox)
        self._bus = EventBus()
        self._monitors = MonitorService(
            db=self._db, snapshot=self._snapshot, outbox=self._outbox_repo, audit=self._audit, meta=self._meta,
            desktop_enabled=lambda: self._desktop_enabled,
            telegram_enabled=lambda: self._telegram_on(),
            on_outbox=self._wake_outbox, bus=self._bus)
        runs, definitions = RunRepo(self._db), DefinitionStateRepo(self._db)
        self._executor = RunExecutor(
            db=self._db, snapshot_provider=lambda: self._snapshot, outbox=self._outbox_repo,
            audit=self._audit, config_dir=self._paths.config_dir, runs=runs, definitions=definitions,
            desktop_enabled=lambda: self._desktop_enabled, telegram_enabled=lambda: self._telegram_on(),
            on_outbox=self._wake_outbox, execute=self._rule_execute)
        self._rules = RuleEngine(
            db=self._db, snapshot=self._snapshot, outbox=self._outbox_repo, audit=self._audit,
            confirmations=ConfirmationRepo(self._db), runs=runs, definitions=definitions,
            desktop_enabled=lambda: self._desktop_enabled, telegram_enabled=lambda: self._telegram_on(),
            on_outbox=self._wake_outbox, on_run=self._wake_executor)
        self._bus.subscribe(self._rules.handle_event)
        self._jobs = JobService(
            db=self._db, snapshot=self._snapshot, audit=self._audit, runs=runs, definitions=definitions,
            on_run=self._wake_executor)
        self._llm = LlmService(
            db=self._db, loader=self._loader, audit=self._audit, reminders=self._reminders,
            jobs=self._jobs, runs=runs, rules=self._rules, monitors=self._monitors,
            confirmations=ConfirmationRepo(self._db), outbox=self._outbox_repo,
            provider=self._llm_provider, apply_document=self._apply_document_adopt,
            on_confirmation_needed=self._llm_confirmation_needed, on_outbox=self._wake_outbox,
            version=__version__, started_at=self._started_at)

    async def _reconcile(self, now: datetime, was_unclean: bool) -> None:
        interrupted = self._interrupt_unfinished(now)
        if interrupted:
            self._alert(f"assistantd: прервано запусков: {interrupted}")
        self._monitors.prepare(now)                          # spec §12.1 item 4: restore debounce candidates, due now
        self._jobs.prepare(now)                              # restore job schedules, then apply misfire policies
        await self._jobs.fire_due(now, at_start=True)
        await self._reminders.fire_due(now, at_start=True)   # anything overdue while off is missed (spec §12.1)
        if was_unclean:
            self._alert("assistantd: перезапуск после сбоя")
        confirmations = ConfirmationRepo(self._db)
        stale_units = stale_manual_units(confirmations)
        if stale_units:
            # stop the units FIRST: if the daemon dies here the rows are still approved, so the next
            # start retries the stop (the spec §12.1 order: stop the unit, then mark expired)
            await stop_units(stale_units)
        with self._db.transaction():
            recovered = recover_confirmations(
                confirmations=confirmations, audit=self._audit,
                outbox=self._outbox_repo, now=now)
        rules_expired = self._rules.expire_confirmations(now)
        rules_interrupted = self._rules.interrupt_confirmations(now)
        llm_recovered = {"expired": 0, "interrupted": 0}
        if self._llm is not None:
            with self._db.transaction():
                llm_recovered = self._llm.recover(now)
        if (recovered["expired"] or recovered["interrupted"] or rules_expired or rules_interrupted
                or llm_recovered["expired"] or llm_recovered["interrupted"]):
            self._wake_outbox()

    def _interrupt_unfinished(self, now: datetime) -> int:
        """Mark the runs an earlier life left unfinished; return how many there were."""
        return RunRepo(self._db).interrupt_unfinished(now)

    def _build_channels(self) -> None:
        self._desktop = DesktopChannel(enabled=self._desktop_enabled)
        transports: dict[str, OutboxTransport] = {"desktop": self._desktop}
        self._transports = transports
        if self._telegram_enabled:
            self._make_telegram()
        transports.update(self._injected)                # what the caller gave replaces the transport of that channel
        self._outbox_sender = OutboxSender(db=self._db, repo=self._outbox_repo, transports=transports,
                                           audit=self._audit,
                                           fault_checker=lambda channel: self._faults.get(channel, False),
                                           channel_paused=lambda channel: channel == "telegram" and not self._telegram_on())

    def _make_telegram(self) -> None:
        policy = self._snapshot.policy.telegram
        runner = self._manual_runner or ManualRunner(
            config_dir=self._paths.config_dir, policy_provider=lambda: self._snapshot.policy)
        handler = TelegramCommandHandler(
            db=self._db, reminders=self._reminders, outbox=self._outbox_repo, processed=self._processed_repo,
            allowed_user_ids=set(policy.allowed_user_ids),
            status_provider=lambda: self._api.status_summary(),
            on_change=self._wake_change, on_outbox=self._wake_outbox,
            confirmations=ConfirmationRepo(self._db), manual=runner, audit=self._audit,
            monitors_provider=lambda: self._monitors.views(), rules=self._rules,
            jobs=self._jobs, llm=self._llm)
        channel = TelegramChannel(token=self._telegram_token, allowed_user_ids=set(policy.allowed_user_ids),
                                  handler=handler, meta=self._meta)
        self._telegram_handler, self._telegram = handler, channel
        self._transports["telegram"] = channel

    def _build_api_and_servers(self) -> None:
        dispatcher = RpcDispatcher()
        api = Api(version=__version__, started_at=self._started_at, loader=self._loader, db=self._db,
                  reminders=self._reminders, outbox=self._outbox_repo, audit=self._audit,
                  status_extra=self._channels_status, reload_config=self.reload_config,
                  doctor_checks=self.run_doctor, monitors=self._monitors, rules=self._rules,
                  jobs=self._jobs, llm=self._llm, apply_policy=self.apply_policy_document,
                  on_outbox=self._wake_outbox, paths_provider=self._paths_info,
                  faults_provider=lambda: dict(self._faults), set_fault=self._set_fault,
                  housekeeping_run=self._housekeeping_now)
        api.register(dispatcher)
        self._dispatcher, self._api = dispatcher, api
        unix_dispatcher = RpcDispatcher()
        api.register(unix_dispatcher)
        register_otp(unix_dispatcher, self._db)
        self._unix_server = UnixRpcServer(self._paths.socket_path, unix_dispatcher)
        self._http_server = self._make_http_server() if self._snapshot.policy.network.http.enabled else None

    def _make_http_server(self) -> HttpRpcServer:
        http = self._snapshot.policy.network.http
        return HttpRpcServer(host=http.bind, port=http.port, dispatcher=self._dispatcher,
                             token=self._snapshot.api_token, allowed_cidrs=list(http.allowed_cidrs), audit=self._audit)

    def _telegram_on(self) -> bool:
        """Configured and really there: a channel whose start failed stays off until the Telegram
        settings change in a reload or the daemon restarts."""
        return self._telegram_enabled and self._telegram is not None

    def _channels_status(self) -> dict[str, Any]:
        return {
            "channels": {"desktop": self._desktop_enabled, "telegram": self._telegram_on()},
            "outbox_dead": self._outbox_repo.count_dead(),
            "outbox_sent": self._outbox_repo.count_sent(),
            "faults": dict(self._faults),
        }

    async def _launch(self) -> None:
        self._run_housekeeping()                         # once right after reconciliation, then daily
        await self._unix_server.start()
        if self._http_server is not None:
            await self._http_server.start()
        self._scheduler = Scheduler(
            [handler for handler in (self._reminders, self._monitors, self._jobs) if handler is not None],
            now=utc_now)
        self._scheduler_task = asyncio.create_task(self._scheduler.run())
        self._outbox_task = asyncio.create_task(self._outbox_sender.run())
        self._executor.start()
        if self._telegram is not None:
            await self._telegram.start()
        self._housekeeping_task = asyncio.create_task(self._housekeeping_loop())
        self._watchdog_task = asyncio.create_task(self._watchdog())
        self._notify("READY=1")

    def _wake_scheduler(self) -> None:
        if self._scheduler is not None:
            self._scheduler.wake()

    def _wake_outbox(self) -> None:
        if self._outbox_sender is not None:
            self._outbox_sender.wake()

    def _wake_executor(self) -> None:
        if self._executor is not None:
            self._executor.wake()

    def _wake_change(self) -> None:
        self._wake_scheduler()
        self._wake_executor()

    # --- notices -------------------------------------------------------------

    def _alert(self, text: str, *, severity: str = "warning", dedup_key: str | None = None) -> None:
        """Queue a notice for every enabled channel.

        The dedup key is completed with the channel: the outbox keeps one row per key, so one key
        for both channels would let only the first of them through.
        """
        with self._db.transaction():
            if self._desktop_enabled:
                self._outbox_repo.enqueue(
                    channel="desktop", payload={"text": text, "severity": severity},
                    dedup_key=None if dedup_key is None else f"{dedup_key}:desktop", now=utc_now())
            if self._telegram_on():
                self._outbox_repo.enqueue(
                    channel="telegram", payload={"text": text},
                    dedup_key=None if dedup_key is None else f"{dedup_key}:telegram", now=utc_now())
        self._wake_outbox()

    def _config_error_alert(self, exc: ConfigError) -> None:
        digest = hashlib.sha256(str(exc).encode("utf-8")).hexdigest()[:16]
        hour = format_utc(utc_now())[:13]                # the hour of the day, as 2026-12-23T10
        self._alert(f"assistantd: ошибка конфигурации: {exc}", severity="critical",
                    dedup_key=f"config-error:{digest}:{hour}")

    # --- run and stop --------------------------------------------------------

    async def run(self) -> None:
        """Start and serve until stop, or fail closed if a core worker dies."""
        await self.start()
        stop_wait = asyncio.create_task(self._stop_event.wait())
        try:
            tasks = self._core_tasks()
            done, _ = await asyncio.wait([stop_wait, *tasks.values()], return_when=asyncio.FIRST_COMPLETED)
            if not self._stop_event.is_set():
                self._worker_failed([name for name, task in tasks.items() if task in done])
        finally:
            stop_wait.cancel()
            await self.stop()
        if self._fatal_worker_error is not None:
            raise RuntimeError(self._fatal_worker_error)

    def _core_tasks(self) -> dict[str, asyncio.Task[None]]:
        tasks = {name: task for name, task in (
            ("scheduler", self._scheduler_task), ("outbox", self._outbox_task),
            ("housekeeping", self._housekeeping_task), ("watchdog", self._watchdog_task))
                 if task is not None}
        if self._executor is not None:
            tasks.update({f"executor-{i}": task for i, task in enumerate(self._executor.running_tasks(), 1)})
        return tasks

    def _worker_failed(self, names: list[str]) -> None:
        for name, task in self._core_tasks().items():
            if name in names and task.done() and not task.cancelled():
                task.exception()  # retrieve without logging exception text (may contain credentials)
        self._fatal_worker_error = "core worker stopped unexpectedly: " + ", ".join(names)
        log.critical("assistantd: %s", self._fatal_worker_error)
        self._stop_event.set()

    async def stop(self) -> None:
        """Stop the daemon: no new commands, the workers ended, the clean marker stored, the database closed.

        Safe to call twice, before `start()` and from a task that is cancelled itself: the work
        runs in a task of its own that keeps going whatever happens to the caller. A stop that
        arrives while `start()` is still running waits for it and stops the daemon right after.
        """
        if not self._started and not self._starting:
            return                                       # never started: nothing here is ours
        self._stop_event.set()
        if self._starting:
            await self._start_done.wait()                # start() will finish (or fail); then the shutdown goes on
        if self._stop_task is None and self._started:
            self._stop_task = asyncio.ensure_future(self._shutdown())
        if self._stop_task is not None:
            await asyncio.shield(self._stop_task)

    async def _shutdown(self) -> None:
        self._notify("STOPPING=1")
        await self._let_reload_finish()
        await self._settle_deferred_restarts()
        await self._stop_servers()
        if self._scheduler is not None:
            self._scheduler.stop()
        if self._outbox_sender is not None:
            self._outbox_sender.stop()
        started = asyncio.get_running_loop().time()
        workers = [task for task in (self._scheduler_task, self._outbox_task) if task is not None]
        if workers:
            _done, pending = await asyncio.wait(workers, timeout=SHUTDOWN_GRACE)
            for task in pending:                         # a step in flight got its grace; the rest is cut off
                task.cancel()
            _done, stubborn = await asyncio.wait(workers, timeout=SHUTDOWN_CANCEL_WAIT)
            for _task in stubborn:
                log.error("assistantd: a worker did not stop after its cancellation; going on without it")
            for task in workers:
                if task.done() and not task.cancelled():
                    task.exception()                     # taken, so asyncio does not warn about it later
        if self._monitors is not None:                   # monitor checks run outside the scheduler loop
            remaining = max(0.0, SHUTDOWN_GRACE - (asyncio.get_running_loop().time() - started))
            await self._monitors.stop(remaining)
        if self._executor is not None:
            remaining = max(0.0, SHUTDOWN_GRACE - (asyncio.get_running_loop().time() - started))
            await self._executor.stop(remaining)
        periodic = [task for task in (self._housekeeping_task, self._watchdog_task) if task is not None]
        for task in periodic:
            task.cancel()
        if periodic:
            await asyncio.wait(periodic, timeout=SHUTDOWN_CANCEL_WAIT)
        if self._telegram is not None:
            try:
                await self._telegram.stop()
            except Exception:
                log.exception("assistantd: the Telegram channel did not stop cleanly")
        if self._telegram_handler is not None:
            try:
                await self._telegram_handler.shutdown()
            except Exception:
                log.exception("assistantd: the Telegram handler did not stop cleanly")
        try:
            if self._db is not None:
                try:
                    if self._meta is not None:
                        self._meta.set(CLEAN_SHUTDOWN_KEY, "0" if self._fatal_worker_error else "1")
                except Exception:
                    log.exception("assistantd: the clean shutdown marker could not be stored")
                finally:
                    self._db.close()
        finally:
            self._release_lock()

    async def _let_reload_finish(self) -> None:
        """A reload that is under way ends before its servers are stopped and the database closed."""
        try:
            await asyncio.wait_for(self._reload_lock.acquire(), timeout=SHUTDOWN_GRACE)
        except TimeoutError:
            log.error("assistantd: a configuration reload did not finish within the shutdown grace")
            return
        self._reload_lock.release()

    async def _settle_deferred_restarts(self) -> None:
        """A deferred HTTP restart stops its old server; the stop event is set, so it starts no new one."""
        tasks = [task for task in self._deferred_restarts if not task.done()]
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=SHUTDOWN_GRACE)
            for task in pending:
                task.cancel()
            await asyncio.wait(tasks, timeout=SHUTDOWN_CANCEL_WAIT)
        self._deferred_restarts.clear()

    async def _stop_servers(self) -> None:
        for what, server in (("the control server", self._unix_server), ("the HTTP server", self._http_server)):
            if server is None:
                continue
            try:
                await server.stop()
            except Exception:
                log.exception("assistantd: %s did not stop cleanly", what)
        for server in list(self._retiring_http):         # a stop cut short by a cancelled caller ends here
            try:
                await server.stop()
            except Exception:
                log.exception("assistantd: the HTTP server did not stop cleanly")
            else:
                self._retiring_http.discard(server)

    async def _cleanup_failed_start(self) -> None:
        tasks = [task for task in (self._scheduler_task, self._outbox_task, self._housekeeping_task,
                                   self._watchdog_task) if task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._scheduler is not None:
            self._scheduler.stop()
        if self._outbox_sender is not None:
            self._outbox_sender.stop()
        if self._monitors is not None:
            await self._monitors.stop()
        if self._executor is not None:
            await self._executor.stop()
        if self._telegram is not None:
            try:
                await self._telegram.stop()
            except Exception:
                log.exception("assistantd: the Telegram channel did not stop cleanly")
        await self._stop_servers()
        try:
            if self._db is not None:
                self._db.close()
        finally:
            self._release_lock()
            self._snapshot, self._loader = None, None    # as before start(): nothing is left to be asked of

    # --- reload --------------------------------------------------------------

    async def reload_config(self) -> ConfigSnapshot:
        """Validate the files again and put the new configuration to work; the old one stays on error."""
        if not self._started or self._stop_event.is_set():
            raise RuntimeError("the daemon is not running")
        async with self._reload_lock:                    # one reload at a time: two would race for the servers
            if self._stop_event.is_set():                # a stop may have begun while this reload waited
                raise RuntimeError("the daemon is not running")
            return await self._reload_locked()

    async def _reload_locked(self) -> ConfigSnapshot:
        old = self._snapshot
        try:
            snapshot = self._loader.reload()
        except ConfigError as exc:
            log.error("assistantd: configuration is invalid: %s", "; ".join(exc.errors))
            self._config_error_alert(exc)
            raise
        await self._adopt_and_restart(old, snapshot)
        return snapshot

    async def apply_policy_document(self, document: dict) -> ConfigSnapshot:
        """Validate a new policy document, write it atomically and adopt it (the panel editor)."""
        if not self._started or self._stop_event.is_set():
            raise RuntimeError("the daemon is not running")
        async with self._reload_lock:
            if self._stop_event.is_set():
                raise RuntimeError("the daemon is not running")
            old = self._snapshot
            snapshot = self._loader.apply_policy_document(document)
            await self._adopt_and_restart(old, snapshot)
            return snapshot

    def _apply_document_adopt(self, filename: str, document: dict) -> ConfigSnapshot:
        """Synchronous apply used by an approved LLM config proposal (runs after the press commits)."""
        old = self._snapshot
        snapshot = self._loader.apply_document(filename, document)
        with self._db.transaction():
            self._adopt_snapshot(snapshot)
        self._defer(self._after_adopt_restarts(old, snapshot))
        return snapshot

    async def _adopt_and_restart(self, old: ConfigSnapshot, snapshot: ConfigSnapshot) -> None:
        self._adopt_snapshot(snapshot)
        await self._after_adopt_restarts(old, snapshot)

    def _adopt_snapshot(self, snapshot: ConfigSnapshot) -> None:
        """Put a validated snapshot to work in every service (no awaits: safe in a transaction)."""
        old_desktop_enabled = self._desktop_enabled
        self._snapshot = snapshot
        if self._monitors is not None:
            self._monitors.reload(snapshot, utc_now())
        if self._rules is not None:
            self._rules.reload(snapshot)
        if self._jobs is not None:
            self._jobs.reload(snapshot, utc_now())
        self._wake_scheduler()
        self._apply_snapshot_flags(snapshot)
        allowed = set(snapshot.policy.telegram.allowed_user_ids) if snapshot.policy.telegram is not None else set()
        if self._telegram_handler is not None:
            self._telegram_handler.allowed_user_ids = set(allowed)
        if self._telegram is not None:
            self._telegram.allowed_user_ids = set(allowed)
        if old_desktop_enabled != self._desktop_enabled:
            self._remake_desktop_transport()

    async def _after_adopt_restarts(self, old: ConfigSnapshot, snapshot: ConfigSnapshot) -> None:
        if old.policy.network.http != snapshot.policy.network.http or old.api_token != snapshot.api_token:
            await self._restart_http(snapshot)
        if self._telegram_changed(old, snapshot):
            try:
                await self._restart_telegram(snapshot)
            finally:
                self._wake_outbox()  # a paused Telegram queue may now have a transport

    def _telegram_changed(self, old: ConfigSnapshot, new: ConfigSnapshot) -> bool:
        old_enabled = old.policy.telegram is not None and old.telegram_token is not None
        return (old_enabled, old.telegram_token) != (self._telegram_enabled, self._telegram_token)

    def _remake_desktop_transport(self) -> None:
        self._desktop = DesktopChannel(enabled=self._desktop_enabled)
        if self._transports is not None:
            self._transports["desktop"] = self._desktop
            self._transports.update(self._injected)

    async def _restart_http(self, snapshot: ConfigSnapshot) -> None:
        old = self._http_server
        if old is not None and CURRENT_SERVER.get() is old:
            # The reload came through this very server: awaiting its stop here would wait for this
            # very request. The restart runs as a task of its own once the answer is on its way.
            self._defer(self._deferred_http_restart(old))
            return
        if old is not None:
            await self._stop_http(old)
        if snapshot.policy.network.http.enabled:
            await self._start_http_server()

    async def _deferred_http_restart(self, old: HttpRpcServer) -> None:
        await self._stop_http(old)
        if self._stop_event.is_set() or not self._snapshot.policy.network.http.enabled:
            return
        if self._http_server is None:                    # a later reload may have started one already
            await self._start_http_server()

    async def _stop_http(self, server: HttpRpcServer) -> None:
        """Stop the server while it stays known to the daemon until its stop has really finished:
        a stop cut short by a cancelled caller is awaited again in `_stop_servers`."""
        self._retiring_http.add(server)
        try:
            await server.stop()
        except Exception:
            log.exception("assistantd: the HTTP server did not stop cleanly")
        else:
            self._retiring_http.discard(server)          # really stopped: nothing is left to wait for
        finally:
            if self._http_server is server:
                self._http_server = None

    def _defer(self, coroutine: Any) -> None:
        task = asyncio.ensure_future(coroutine)
        self._deferred_restarts.add(task)
        task.add_done_callback(self._deferred_restarts.discard)

    async def _start_http_server(self) -> None:
        async with self._http_start_lock:                # one start at a time: a deferred restart and a reload
            if self._http_server is not None or self._stop_event.is_set():
                return
            server = self._make_http_server()
            try:
                await server.start()
            except Exception as exc:
                log.exception("assistantd: the HTTP server could not be started")
                self._alert(f"assistantd: HTTP-сервер не запущен ({type(exc).__name__})", severity="critical")
                return
            if self._stop_event.is_set():                # the stop began while the server was coming up
                self._retiring_http.add(server)
                try:
                    await server.stop()
                except Exception:
                    log.exception("assistantd: the HTTP server did not stop cleanly")
                else:
                    self._retiring_http.discard(server)
                return
            self._http_server = server

    async def _restart_telegram(self, snapshot: ConfigSnapshot) -> None:
        old, old_handler, self._telegram, self._telegram_handler = self._telegram, self._telegram_handler, None, None
        self._transports.pop("telegram", None)
        self._transports.update(self._injected)
        made = False
        if self._telegram_enabled:
            try:
                self._make_telegram()                    # the new transport is in place before the old handler's shutdown
                self._transports.update(self._injected)
                made = True
            except Exception as exc:
                log.exception("assistantd: the Telegram channel could not be created")
                self._alert(f"assistantd: канал Telegram не запущен ({type(exc).__name__})", severity="critical")
        if old is not None:
            # stop polling first: an update delivered while the old handler shuts down would start a task
            # that nothing can cancel afterwards; the new transport is already in place for shutdown notices
            try:
                await old.stop()
            except Exception:
                log.exception("assistantd: the Telegram channel did not stop cleanly")
        if old_handler is not None:
            try:
                await old_handler.shutdown(notify=made)
            except Exception:
                log.exception("assistantd: the Telegram handler did not stop cleanly")
        if not made:
            self._telegram, self._telegram_handler = None, None
            self._transports.pop("telegram", None)
            self._transports.update(self._injected)
            return
        try:
            await self._telegram.start()
        except Exception as exc:
            log.exception("assistantd: the Telegram channel could not be started")
            self._telegram, self._telegram_handler = None, None
            self._transports.pop("telegram", None)
            self._transports.update(self._injected)
            self._alert(f"assistantd: канал Telegram не запущен ({type(exc).__name__})", severity="critical")

    # --- LLM confirmation delivery and panel helpers -----------------------------

    def _llm_confirmation_needed(self, confirmation_id: int, summary: str, chat_id: int | None) -> None:
        """Queue the Telegram inline buttons an LLM confirmation needs (fail-closed when unavailable)."""
        if chat_id is None or not self._telegram_on():
            return
        keyboard = [[{"text": "✅ Выполнить", "callback_data": f"llm:approve:{confirmation_id}"},
                     {"text": "❌ Отмена", "callback_data": f"llm:deny:{confirmation_id}"}]]
        with self._db.transaction():
            self._outbox_repo.enqueue(
                channel="telegram",
                payload={"text": confirmation_message(summary),
                         "chat_id": chat_id, "inline_keyboard": keyboard},
                now=utc_now())
        self._wake_outbox()

    def _set_fault(self, channel: str, enabled: bool) -> dict[str, bool]:
        self._faults[channel] = enabled
        return dict(self._faults)

    def _housekeeping_now(self) -> dict[str, int]:
        return Housekeeping(db=self._db, outbox=self._outbox_repo, processed=self._processed_repo,
                            retention=self._snapshot.policy.retention).run_once(utc_now())

    def _paths_info(self) -> dict[str, Any]:
        paths = self._paths
        token_file = "secrets/api_token"
        if self._snapshot is not None:
            token_file = self._snapshot.policy.network.http.token_file
        return {
            "config_dir": str(paths.config_dir),
            "data_dir": str(paths.data_dir),
            "runtime_dir": str(paths.runtime_dir),
            "db_path": str(paths.db_path),
            "database": str(paths.db_path),
            "db": str(paths.db_path),
            "socket_path": str(paths.socket_path),
            "socket": str(paths.socket_path),
            "telegram_token_path": str(paths.telegram_token_path),
            "api_token_path": str(paths.config_dir / token_file),
            "secrets_dir": str(paths.config_dir / "secrets"),
            "config_files": {name: str(paths.config_dir / name) for name in CONFIG_FILES},
        }

    # --- housekeeping and the watchdog ---------------------------------------

    def _run_housekeeping(self) -> None:
        try:
            Housekeeping(db=self._db, outbox=self._outbox_repo, processed=self._processed_repo,
                         retention=self._snapshot.policy.retention).run_once(utc_now())
        except Exception:
            log.exception("assistantd: housekeeping failed")

    async def _housekeeping_loop(self) -> None:
        while True:
            await asyncio.sleep(HOUSEKEEPING_INTERVAL)
            self._run_housekeeping()

    async def _watchdog(self) -> None:
        while True:
            await asyncio.sleep(WATCHDOG_INTERVAL)
            if self._stop_event.is_set():
                return
            stopped = [name for name, task in self._core_tasks().items() if task.done()]
            if stopped:
                # Do not advertise a live service that no longer schedules or delivers work.
                self._worker_failed(stopped)
                return
            self._notify("WATCHDOG=1")
            self._expire_manual_confirmations()

    def _expire_manual_confirmations(self) -> None:
        try:
            now = utc_now()
            with self._db.transaction():
                expire_overdue_confirmations(
                    confirmations=ConfirmationRepo(self._db), audit=self._audit, now=now)
            if self._rules is not None:
                self._rules.expire_confirmations(now)
            if self._llm is not None:
                self._llm.expire_overdue(now)
        except Exception:
            log.exception("assistantd: the overdue confirmations could not be expired")

    # --- doctor --------------------------------------------------------------

    async def run_doctor(self) -> list[Check]:
        """Check every part of the daemon; the list is meant for a person and never holds a secret."""
        if not self._started or self._stop_event.is_set():
            raise RuntimeError("the daemon is not running")
        snapshot = self._snapshot
        checks = [
            check_config(self._loader, snapshot),
            self._check_database(),
            self._check_scripts(snapshot),
            self._check_api_token(snapshot),
            self._check_http(snapshot),
            await self._check_telegram(),
            self._check_desktop(),
            self._check_outbox(),
            await self._check_socket(),
            self._check_workers(),
            recent_errors(self._db, snapshot),
        ]
        execution = check_execution_tools(snapshot)
        if execution is not None:
            checks.append(execution)
        checks.extend(await self._check_monitor_dependencies(snapshot))
        return checks

    def _check_database(self) -> Check:
        problem = private_path_problem(self._paths.data_dir, mode=0o700, kind="directory")
        problem = problem or private_path_problem(self._paths.db_path, mode=0o600, kind="file")
        if problem:
            return _check("database", False, problem)
        try:
            self._db.conn.execute("SELECT 1").fetchone()
        except Exception as exc:
            return _check("database", False, f"query failed ({type(exc).__name__})")
        return _check("database", True, "ok")

    async def _check_socket(self) -> Check:
        problem = private_path_problem(self._paths.runtime_dir, mode=0o700, kind="directory")
        problem = problem or private_path_problem(self._paths.socket_path, mode=0o600, kind="socket")
        if problem:
            return _check("socket", False, problem)
        if self._unix_server is None or not self._unix_server.listening:
            return _check("socket", False, "not listening")
        try:
            async with asyncio.timeout(2):
                _, writer = await asyncio.open_unix_connection(str(self._paths.socket_path))
                writer.close()
                await writer.wait_closed()
        except (OSError, TimeoutError) as exc:
            return _check("socket", False, f"connection failed ({type(exc).__name__})")
        return _check("socket", True, "listening, owner-only (0600)")

    def _check_workers(self) -> Check:
        tasks = self._core_tasks()
        stopped = [name for name, task in tasks.items() if task.done()]
        return _check("workers", bool(tasks) and not stopped,
                      "stopped: " + ", ".join(stopped) if stopped else f"{len(tasks)} running")

    def _check_scripts(self, snapshot: ConfigSnapshot) -> Check:
        scripts = snapshot.policy.scripts
        if not scripts:
            return _check("scripts", True, "none configured")
        bad = sorted(name for name, script in scripts.items()
                     if not _script_ok(snapshot.config_dir / script.path))
        if bad:
            return _check("scripts", False, "not executable: " + ", ".join(bad))
        return _check("scripts", True, f"{len(scripts)} executable")

    def _check_api_token(self, snapshot: ConfigSnapshot) -> Check:
        if not snapshot.policy.network.http.enabled:
            return _check("api_token", True, "disabled")
        path = snapshot.config_dir / snapshot.policy.network.http.token_file
        try:
            info = path.stat()
        except OSError:
            return _check("api_token", False, "file does not exist")
        if not stat.S_ISREG(info.st_mode):
            return _check("api_token", False, "not a regular file")
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o077:
            return _check("api_token", False, f"mode {mode:04o}, expected 0600")
        if info.st_uid != os.geteuid():
            return _check("api_token", False, "file has wrong owner")
        try:
            token = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return _check("api_token", False, "not readable as UTF-8 text")
        if len(token.encode("utf-8")) < 32:
            return _check("api_token", False, "token is shorter than 32 bytes")
        return _check("api_token", True, "configured")

    def _check_http(self, snapshot: ConfigSnapshot) -> Check:
        http = snapshot.policy.network.http
        if not http.enabled:
            return _check("http_server", True, "disabled")
        return _check("http_server", self._http_server is not None and self._http_server.listening,
                      f"{http.bind}:{http.port}")

    async def _check_telegram(self) -> Check:
        if not self._telegram_enabled:
            return (_check("telegram", False, "token missing") if self._snapshot.policy.telegram is not None
                    else _check("telegram", True, "disabled"))
        if self._telegram is None:
            return _check("telegram", False, "not running")
        try:
            username = await asyncio.wait_for(self._telegram.check(), timeout=5.0)
        except TimeoutError:
            return _check("telegram", False, "getMe timed out")
        except Exception as exc:
            return _check("telegram", False, safe_detail(str(exc), self._snapshot))
        return _check("telegram", True, username)

    def _check_desktop(self) -> Check:
        if not self._desktop_enabled:
            return _check("desktop", True, "disabled")
        found = shutil.which("notify-send")
        return _check("desktop", found is not None, found or "not found")

    def _check_outbox(self) -> Check:
        pending, dead = self._outbox_repo.count_pending(), self._outbox_repo.count_dead()
        return _check("outbox", dead == 0, f"pending={pending} dead={dead}")

    async def _check_monitor_dependencies(self, snapshot: ConfigSnapshot) -> list[Check]:
        types = {monitor.type for monitor in snapshot.monitors}
        checks: list[Check] = []
        if "journal_errors" in types:
            checks.append(await self._check_journal(snapshot))
        if types & {"temperature", "battery"}:
            checks.append(await self._check_sensors(snapshot))
        if "ping_check" in types:
            checks.append(await self._check_ping())
        if "tailscale_status" in types:
            checks.append(await self._check_tailscale(snapshot))
        if "ups_nut" in types:
            checks.append(await self._check_ups_nut(snapshot))
        return checks

    async def _check_journal(self, snapshot: ConfigSnapshot) -> Check:
        scopes = list(dict.fromkeys(
            monitor.params.scope for monitor in snapshot.monitors if monitor.type == "journal_errors"))
        problems: list[str] = []
        readable: list[str] = []
        for scope in scopes:
            argv = ["journalctl", "--user" if scope == "user" else "--system",
                    "--no-pager", "--output=json", "-n", "1"]
            try:
                result = await monitor_checks.run_command(argv, 5.0)
            except Exception as exc:
                problems.append(f"{scope}: {_error_text(exc)}")
                continue
            stderr = result.stderr.strip()
            if result.returncode != 0:
                detail = stderr or result.stdout.strip() or f"exit {result.returncode}"
                problems.append(f"{scope}: {redact_text(detail)}")
            elif stderr:
                problems.append(f"{scope}: {redact_text(stderr)}")
            else:
                readable.append(f"{scope} journal readable")
        if problems:
            return _check("journal", False, "; ".join(problems + readable))
        return _check("journal", True, "; ".join(readable))

    async def _check_sensors(self, snapshot: ConfigSnapshot) -> Check:
        types = {monitor.type for monitor in snapshot.monitors}
        problems: list[str] = []
        good: list[str] = []
        if "temperature" in types:
            try:
                sensors = await asyncio.to_thread(monitor_checks.psutil.sensors_temperatures)
            except Exception as exc:
                problems.append(f"temperature: {type(exc).__name__}")
            else:
                if sensors:
                    good.append("temperature sensors ok")
                else:
                    problems.append("temperature sensors unavailable")
        if "battery" in types:
            try:
                battery = await asyncio.to_thread(monitor_checks.psutil.sensors_battery)
            except Exception as exc:
                problems.append(f"battery: {type(exc).__name__}")
            else:
                if battery is not None:
                    try:
                        good.append(f"battery {float(battery.percent):.0f}%")
                    except (TypeError, ValueError, AttributeError):
                        problems.append("battery percent unavailable")
                else:
                    problems.append("battery not found")
        return _check("sensors", not problems, "; ".join(problems or good))

    async def _check_ping(self) -> Check:
        try:
            result = await monitor_checks.run_command(
                ["ping", "-n", "-c", "1", "-W", "1", "--", "127.0.0.1"], 5.0)
        except Exception as exc:
            return _check("ping", False, _error_text(exc))
        if result.returncode in (0, 1):
            return _check("ping", True, "ping works")
        detail = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
        return _check("ping", False, redact_text(detail))

    async def _check_tailscale(self, snapshot: ConfigSnapshot) -> Check:
        binary = snapshot.policy.network.tailscale.bin
        try:
            result = await monitor_checks.run_command([binary, "status", "--json"], 5.0)
        except Exception as exc:
            return _check("tailscale", False, _error_text(exc))
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
            return _check("tailscale", False, redact_text(detail))
        try:
            payload = json.loads(result.stdout or "null")
        except ValueError:
            return _check("tailscale", False, "invalid JSON")
        if not isinstance(payload, dict):
            return _check("tailscale", False, "invalid JSON")
        state = str(payload.get("BackendState") or "unknown")
        return _check("tailscale", state == "Running", f"state={state}")

    async def _check_ups_nut(self, snapshot: ConfigSnapshot) -> Check:
        binary = shutil.which("upsc")
        if binary is None:
            return _check("ups_nut", False, "upsc not found in PATH (нужен пакет NUT)")
        targets = list(dict.fromkeys(
            monitor_checks.upsc_target(monitor) for monitor in snapshot.monitors if monitor.type == "ups_nut"))
        problems: list[str] = []
        good: list[str] = []
        for target in targets:
            try:
                result = await monitor_checks.run_command([binary, target], 5.0)
            except Exception as exc:
                problems.append(f"{target}: {_error_text(exc)}")
                continue
            if result.returncode != 0:
                detail = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
                problems.append(f"{target}: {redact_text(detail)}")
            elif not monitor_checks.parse_upsc_output(result.stdout).get("ups.status"):
                problems.append(f"{target}: no ups.status in upsc output")
            else:
                good.append(f"{target} ok")
        if problems:
            return _check("ups_nut", False, "; ".join(problems + good))
        return _check("ups_nut", True, "; ".join(good))


async def run_daemon(paths: DataPaths) -> int:
    """Run the daemon until a stop signal; 0 after a clean stop, 1 when the configuration is invalid."""
    configure_logging()
    daemon = Daemon(paths)
    loop = asyncio.get_running_loop()
    background: set[asyncio.Task[None]] = set()

    async def reload_on_sighup() -> None:
        try:
            await daemon.reload_config()
        except ConfigError as exc:
            log.error("assistantd: configuration was not reloaded: %s", "; ".join(exc.errors))
        except RuntimeError as exc:
            log.info("assistantd: reload on SIGHUP was skipped: %s", exc)

    def spawn(coroutine: Any) -> None:
        task = asyncio.ensure_future(coroutine)
        background.add(task)
        task.add_done_callback(background.discard)

    handlers = ((signal.SIGTERM, lambda: spawn(daemon.stop())),
                (signal.SIGINT, lambda: spawn(daemon.stop())),
                (signal.SIGHUP, lambda: spawn(reload_on_sighup())))
    for signum, handler in handlers:
        try:
            loop.add_signal_handler(signum, handler)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        await daemon.run()
    except ConfigError as exc:
        log.error("assistantd: invalid configuration: %s", "; ".join(exc.errors))
        return 1
    except RuntimeError as exc:
        log.error("assistantd: cannot start: %s", exc)      # root, a second instance, a symlinked path
        return 1
    finally:
        for signum, _handler in handlers:
            try:
                loop.remove_signal_handler(signum)
            except (NotImplementedError, RuntimeError):
                pass
    return 0
