"""Telegram commands and buttons (spec §10.2): one update, one transaction, the answer through the outbox."""

from ..store.otp import OtpRepo

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from ..audit import AuditLogger, redact_text
from ..manual_run import (
    KIND_JOB,
    KIND_SCRIPT,
    KIND_SHELL,
    ManualRunner,
    PreparedCommand,
    format_outcome,
    split_run_arguments,
)
from ..jobs.service import JobDisabledError, JobNotFoundError, JobOverlapError, JobService
from ..llm.service import LlmError, LlmService, LlmUnavailableError
from ..reminders import InvalidReminderStateError, ReminderNotFoundError, Reminder, ReminderService
from ..rules.engine import RuleEngine
from ..store.confirmations import APPROVED, DENIED, EXPIRED, Confirmation, ConfirmationRepo
from ..store.db import Database
from ..store.outbox import OutboxRepo
from ..store.processed import ProcessedRepo
from ..timeutil import parse_reminder_due, utc_now

log = logging.getLogger(__name__)

CHANNEL = "telegram"
MAX_LISTED = 30                          # one Telegram message holds about that many lines
MAX_MANUAL_PENDING = 8                   # ожидающих подтверждений на пользователя (spec §5.2)
MAX_MANUAL_RUNNING = 4                   # одновременно исполняемых ручных команд (spec §5.2)
MANUAL_KINDS = (KIND_SCRIPT, KIND_JOB, KIND_SHELL)

USAGE = (
    "Команды:\n"
    "/status — состояние демона\n"
    "/reminders — активные напоминания\n"
    "/monitors — состояние мониторов\n"
    "/rules [list|enable|disable <id>] — правила и их состояние\n"
    "/runs [n] — последние запуски правил\n"
    "/remind in <интервал> <текст> — напомнить через интервал (30m, 2h, 1d)\n"
    "/remind at <дата и время> <текст> — напомнить в момент (2026-12-20T09:00)\n"
    "/cancel <№> — отменить напоминание\n"
    "/run <имя> [аргументы…] — запустить allowlist-скрипт (или job)\n"
    "/sh <команда> — выполнить shell-команду (если включена в policy)\n"
    "/help — эта подсказка"
)
NO_REMINDERS = "Активных напоминаний нет."
NO_MONITORS = "Мониторы не настроены."
NO_RULES = "Правила не настроены."
NO_RUNS = "Запусков пока нет."
UNKNOWN_BUTTON = "Ошибка: не понял кнопку."
NO_MANUAL = "Ошибка: ручное управление не настроено."
BUTTON_RUN = "✅ Выполнить"
BUTTON_CANCEL = "❌ Отмена"


@dataclass(frozen=True)
class ParsedCommand:
    kind: Literal[
        "status", "reminders", "monitors", "rules", "runs", "remind_in", "remind_at", "cancel", "help",
        "run", "sh", "unknown",
    ]
    text: str = ""
    duration: str | None = None
    at: str | None = None
    reminder_id: int | None = None


@dataclass(frozen=True)
class _Reaction:
    """Что ответить в чат и что сделать после коммита: кнопки и запуск ручной команды."""

    reply: str = ""
    changed: bool = False
    keyboard: list[list[dict[str, str]]] | None = None
    post: Callable[[], Awaitable[None]] | None = None

    @classmethod
    def of(cls, pair: tuple[str, bool]) -> "_Reaction":
        return cls(reply=pair[0], changed=pair[1])


_HEAD = re.compile(r"(\S+)(?:\s+(.*))?", re.DOTALL)
_REMIND = re.compile(r"(in|at)\s+(\S+)\s+(.+)", re.IGNORECASE | re.DOTALL)
_PLAIN = ("status", "reminders", "monitors", "help")
_MANUAL = ("run", "sh")


def parse_command(text: str) -> ParsedCommand:
    """The shape of a command. Whether its arguments make sense is for the handler to say."""
    head = _HEAD.fullmatch(text.strip())
    if head is None:                                   # nothing but white space
        return ParsedCommand("unknown")
    word, rest = head[1], head[2] or ""
    if not word.startswith("/"):
        return ParsedCommand("unknown")
    command = word[1:].partition("@")[0].lower()      # /status@some_bot is /status
    if command == "rules":
        return ParsedCommand("rules", text=rest.strip())
    if command == "runs":
        return ParsedCommand("runs", text=rest.strip())
    if not rest and command in _PLAIN:
        return ParsedCommand(command)
    if not rest and command in _MANUAL:
        return ParsedCommand(command, text="")        # the handler says what is missing
    if command == "cancel" and rest.isdecimal():
        return ParsedCommand("cancel", reminder_id=int(rest))
    remind = _REMIND.fullmatch(rest) if command == "remind" else None
    if remind:
        how, when, reminder_text = remind[1].lower(), remind[2], remind[3]
        return ParsedCommand(f"remind_{how}", text=reminder_text,
                             duration=when if how == "in" else None, at=when if how == "at" else None)
    if command in _MANUAL:
        return ParsedCommand(command, text=rest.strip())
    return ParsedCommand("unknown")


def _when(value: datetime) -> str:
    """For the person at the other end: the time of this machine, not UTC."""
    return value.astimezone().strftime("%Y-%m-%d %H:%M")


def _action_for(kind: str) -> str:
    return {KIND_SCRIPT: "manual.run_script", KIND_JOB: "manual.run_job", KIND_SHELL: "manual.shell"}.get(
        kind, "manual.run_script")


def _audit_safe(value: str) -> str:
    """Секретоподобные подстроки (bot-токен, Bearer/Basic, key=value, длинные токены) в аудит не попадают."""
    return redact_text(value)


def _confirmation_args(confirmation: Confirmation) -> dict[str, Any]:
    """Аргументы подтверждения для аудита: команда/аргументы/имя — с редакцией секретов."""
    if confirmation.kind == KIND_SHELL:
        return {"command": _audit_safe(str(confirmation.payload.get("command", "")))}
    if confirmation.kind == KIND_JOB:
        return {"job": _audit_safe(confirmation.def_id)}
    raw_args = confirmation.payload.get("args", [])
    args = [_audit_safe(str(item)) for item in raw_args] if isinstance(raw_args, list) else []
    return {"script": _audit_safe(confirmation.def_id), "args": args}


def expire_overdue_confirmations(
    *, confirmations: ConfirmationRepo, audit: AuditLogger, now: datetime,
) -> int:
    """pending → expired for every overdue manual row, with an audit row; joins the caller's transaction."""
    expired = 0
    for confirmation in confirmations.overdue_pending(now=now):
        if confirmations.mark_expired(confirmation.id, now=now):
            audit.write(
                actor="user", actor_id=str(confirmation.user_id), action=_action_for(confirmation.kind),
                target=_audit_safe(confirmation.def_id), args=_confirmation_args(confirmation),
                result="expired", detail="expired")
            expired += 1
    return expired


def stale_manual_units(confirmations: ConfirmationRepo) -> list[str]:
    """Unit names recorded in the unfinished approvals: to stop them before marking interrupted."""
    units: list[str] = []
    for confirmation in confirmations.unfinished_approved():
        unit = confirmation.payload.get("unit")
        if isinstance(unit, str) and unit:
            units.append(unit)
    return units


def interrupt_unfinished_confirmations(
    *, confirmations: ConfirmationRepo, audit: AuditLogger, outbox: OutboxRepo, now: datetime,
    notify: bool = True,
) -> int:
    """Approved rows with `resolved_at IS NULL` become expired (interrupted) with audit and a message.

    Called on startup and when a handler is shut down (daemon stop or a Telegram restart on reload):
    the command is never run again (fail-safe). When the Telegram channel is known to be gone
    (`notify=False`) the chat message is not queued at all: only the audit row is written.
    """
    interrupted = 0
    for confirmation in confirmations.unfinished_approved():
        if confirmations.mark_interrupted(confirmation.id, now=now):
            audit.write(
                actor="user", actor_id=str(confirmation.user_id), action=_action_for(confirmation.kind),
                target=_audit_safe(confirmation.def_id), args=_confirmation_args(confirmation),
                result="expired", detail="interrupted")
            chat_id = confirmation.payload.get("chat_id")
            if notify and isinstance(chat_id, int):
                outbox.enqueue(
                    channel=CHANNEL, payload={
                        "text": f"⌛ Подтверждение #{confirmation.id} ({_audit_safe(confirmation.def_id)}): "
                                "исполнение прервано рестартом, результат неизвестен.",
                        "chat_id": chat_id}, now=now)
            interrupted += 1
    return interrupted


def recover_confirmations(
    *, confirmations: ConfirmationRepo, audit: AuditLogger, outbox: OutboxRepo, now: datetime,
) -> dict[str, int]:
    """Startup reconciliation of confirmations (spec §12.1), inside the caller's transaction.

    Overdue pending rows expire. Approved rows with `resolved_at IS NULL` were claimed but their
    execution never finished: they expire too, with an audit row and a message to the chat, and the
    command is never run again (fail-safe, exactly-once).
    """
    expired = expire_overdue_confirmations(confirmations=confirmations, audit=audit, now=now)
    interrupted = interrupt_unfinished_confirmations(
        confirmations=confirmations, audit=audit, outbox=outbox, now=now)
    return {"expired": expired, "interrupted": interrupted}


class TelegramCommandHandler:
    """Answers the updates of the allowed users; every answer leaves through the outbox.

    An update is handled at most once: `processed_messages` and whatever the update did share
    one transaction, so a crash between the two can neither repeat the work nor forget it.
    """

    def __init__(
        self,
        *,
        db: Database,
        reminders: ReminderService,
        outbox: OutboxRepo,
        processed: ProcessedRepo,
        allowed_user_ids: set[int],
        status_provider: Callable[[], str],
        now: Callable[[], datetime] = utc_now,
        on_change: Callable[[], None] = lambda: None,
        on_outbox: Callable[[], None] = lambda: None,
        confirmations: ConfirmationRepo | None = None,
        manual: ManualRunner | None = None,
        audit: AuditLogger | None = None,
        monitors_provider: Callable[[], list[dict[str, Any]]] | None = None,
        rules: RuleEngine | None = None,
        jobs: JobService | None = None,
        llm: LlmService | None = None,
    ) -> None:
        if manual is not None and (confirmations is None or audit is None):
            raise ValueError("manual control needs confirmations and audit")
        self.allowed_user_ids = set(allowed_user_ids)   # the caller's set is not ours to share
        self._db = db
        self._reminders = reminders
        self._outbox = outbox
        self._processed = processed
        self._status_provider = status_provider
        self._now = now
        self._on_change = on_change
        self._on_outbox = on_outbox
        self._confirmations = confirmations
        self._manual = manual
        self._audit = audit
        self._monitors_provider = monitors_provider
        self._rules = rules
        self._jobs = jobs
        self._llm = llm
        self._tasks: set[asyncio.Task[None]] = set()

    async def handle_update(
        self,
        *,
        update_id: int,
        user_id: int,
        chat_id: int,
        chat_type: str,
        text: str | None = None,
        callback_data: str | None = None,
    ) -> bool:
        """Handle the update; False when it was ignored or had been handled before."""
        if chat_type != "private" or user_id not in self.allowed_user_ids:
            log.debug("telegram: update %s in a %s chat from user %s is ignored", update_id, chat_type, user_id)
            return False
        post: Callable[[], Awaitable[None]] | None = None
        reaction = _Reaction()
        with self._db.transaction():
            now = self._now()
            if not self._processed.mark_once(CHANNEL, str(update_id), now):
                return False
            self._expire_overdue(now)
            reaction = self._react(text, callback_data, now, user_id, chat_id)
            if reaction.reply:
                payload: dict[str, Any] = {"text": reaction.reply, "chat_id": chat_id}
                if reaction.keyboard is not None:
                    payload["inline_keyboard"] = reaction.keyboard
                self._outbox.enqueue(channel=CHANNEL, payload=payload, now=now)
            post = reaction.post
        if reaction.changed:
            self._on_change()
        if reaction.reply:
            self._on_outbox()
        if post is not None:
            self._spawn(post)
        return True

    async def wait_background(self) -> None:
        """Wait until the running manual commands have finished."""
        while self._tasks:
            tasks = list(self._tasks)
            await asyncio.gather(*tasks, return_exceptions=True)
            self._tasks.difference_update(tasks)

    async def shutdown(self, *, notify: bool = True) -> None:
        """Cut off the manual commands that are still running (the daemon is stopping or restarting).

        Their confirmations would otherwise stay `approved` with NULL `resolved_at` forever: they are
        marked interrupted (expired) with an audit row and a message (when `notify` is true; a channel
        that is being turned off has nowhere to send it).
        """
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.difference_update(tasks)
        if self._manual_ready():
            with self._db.transaction():
                interrupted = interrupt_unfinished_confirmations(
                    confirmations=self._confirmations, audit=self._audit, outbox=self._outbox,
                    now=self._now(), notify=notify)
            if interrupted and notify:
                self._on_outbox()

    def _spawn(self, post: Callable[[], Awaitable[None]]) -> None:
        task = asyncio.create_task(post())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _react(
        self, text: str | None, callback_data: str | None, now: datetime, user_id: int, chat_id: int,
    ) -> _Reaction:
        """What to answer, and whether a reminder was changed."""
        if callback_data:
            return self._press(callback_data, now, user_id, chat_id)
        command = parse_command(text or "")
        if command.kind == "status":
            return _Reaction(self._status_provider(), False)
        if command.kind == "reminders":
            return _Reaction(self._listing(), False)
        if command.kind == "monitors":
            return _Reaction(self._monitors_listing(), False)
        if command.kind == "rules":
            return _Reaction(self._rules_command(command.text, user_id), False)
        if command.kind == "runs":
            return _Reaction(self._runs_listing(command.text), False)
        if command.kind in ("remind_in", "remind_at"):
            return _Reaction.of(self._create(command, now))
        if command.kind == "cancel":
            return _Reaction.of(self._finish(command.reminder_id, lambda rid: self._reminders.cancel(rid, actor_id=CHANNEL),
                                             "отменено"))
        if command.kind == "run":
            return self._manual_with_otp("run", command.text, now, user_id, chat_id)
        if command.kind == "sh":
            return self._manual_with_otp("sh", command.text, now, user_id, chat_id)
        if command.kind == "unknown":
            free_text = (text or "").strip()
            if free_text and not free_text.startswith("/"):
                return self._llm_reaction(free_text, user_id, chat_id)
        return _Reaction(USAGE, False)                  # /help, and everything that is not a command

    def _llm_reaction(self, free_text: str, user_id: int, chat_id: int) -> _Reaction:
        """Free text goes to the LLM (stage 5) when it is switched on; slash commands never do."""
        if self._llm is None or not self._llm.is_enabled():
            return _Reaction(USAGE, False)
        return _Reaction("", False, post=self._llm_post(free_text, user_id, chat_id))

    def _llm_post(self, free_text: str, user_id: int, chat_id: int) -> Callable[[], Awaitable[None]]:
        async def run() -> None:
            assert self._llm is not None
            try:
                result = await self._llm.ask(
                    free_text, origin="telegram", actor_id=str(user_id), chat_id=chat_id, user_id=user_id)
                reply = result.text
                if result.pending_confirmation_id is not None:
                    reply += "\n\nПодтвердите действие кнопкой в сообщении выше."
            except LlmUnavailableError as exc:
                reply = f"Ошибка: {exc}." if not str(exc).endswith(".") else f"Ошибка: {exc}"
            except LlmError:
                reply = "Ошибка: LLM временно недоступен, попробуйте позже."
            except Exception:
                log.exception("telegram: свободный текст не обработан LLM")
                reply = "Ошибка: не удалось обработать запрос."
            with self._db.transaction():
                self._outbox.enqueue(channel=CHANNEL, payload={"text": reply[:4096], "chat_id": chat_id},
                                     now=self._now())
            self._on_outbox()

        return run

    def _create(self, command: ParsedCommand, now: datetime) -> tuple[str, bool]:
        try:
            due = parse_reminder_due(at=command.at, in_=command.duration, now=now)
        except ValueError:
            if command.kind == "remind_in":
                return f"Ошибка: «{command.duration}» — не похоже на интервал. Пример: 30m, 2h, 1d.", False
            return f"Ошибка: «{command.at}» — не похоже на дату и время. Пример: 2026-12-20T09:00.", False
        try:
            reminder = self._reminders.create(text=command.text, due_at=due, created_by=CHANNEL)
        except ValueError as exc:
            return f"Ошибка: напоминание не создано ({exc}).", False
        return f"✅ Напоминание #{reminder.id} создано на {_when(reminder.due_at)}", True

    def _finish(self, reminder_id: int, action: Callable[[int], Reminder], what: str) -> tuple[str, bool]:
        try:
            reminder = action(reminder_id)
        except ReminderNotFoundError:
            return f"Ошибка: напоминание #{reminder_id} не найдено.", False
        except InvalidReminderStateError:
            return f"Ошибка: напоминание #{reminder_id} уже завершено.", False
        except ValueError as exc:                       # a number of minutes the service refuses
            return f"Ошибка: напоминание #{reminder_id} не {what} ({exc}).", False
        return f"✅ Напоминание #{reminder.id} {what}.", True

    def _press(self, callback_data: str, now: datetime, user_id: int, chat_id: int) -> _Reaction:
        parts = callback_data.split(":")
        try:
            if len(parts) == 3 and parts[:2] == ["reminder", "done"]:
                return _Reaction.of(self._finish(int(parts[2]), lambda rid: self._reminders.done(rid, actor_id=CHANNEL),
                                                 "выполнено"))
            if len(parts) == 4 and parts[:2] == ["reminder", "snooze"]:
                minutes = int(parts[3])
                return _Reaction.of(self._finish(int(parts[2]), lambda rid: self._reminders.snooze(rid, minutes, actor_id=CHANNEL),
                                                 f"отложено на {minutes} мин"))
        except ValueError:                              # an id or a number of minutes that is not one
            pass
        if len(parts) == 3 and parts[0] == "confirm" and parts[2] in ("approve", "deny"):
            try:
                confirmation_id = int(parts[1])
            except ValueError:
                return _Reaction(UNKNOWN_BUTTON, False)
            if self._rules is None:
                return _Reaction(UNKNOWN_BUTTON, False)
            reply, wake = self._rules.confirm_decision(
                confirmation_id, "approve" if parts[2] == "approve" else "deny", user_id=user_id, now=now)
            return _Reaction(reply, wake)
        if len(parts) == 3 and parts[0] == "llm" and parts[1] in ("approve", "deny"):
            try:
                confirmation_id = int(parts[2])
            except ValueError:
                return _Reaction(UNKNOWN_BUTTON, False)
            if self._llm is None:
                return _Reaction(UNKNOWN_BUTTON, False)
            reply, wake, post = self._llm.confirm_decision(
                confirmation_id, parts[1], user_id=user_id, chat_id=chat_id, now=now)
            return _Reaction(reply, wake, post=post)
        if len(parts) == 3 and parts[0] == "manual" and parts[1] in ("approve", "deny"):
            try:
                confirmation_id = int(parts[2])
            except ValueError:
                return _Reaction(UNKNOWN_BUTTON, False)
            return self._manual_press(parts[1], confirmation_id, now, user_id, chat_id)
        return _Reaction(UNKNOWN_BUTTON, False)

    # --- manual control (spec §10.2, levels 2-3) -----------------------------

    def otp_enabled(self) -> bool:
        return self._manual_ready() and self._manual.otp_enabled()

    def _manual_ready(self) -> bool:
        return self._manual is not None and self._confirmations is not None and self._audit is not None

    def _audit_manual(
        self, action: str, user_id: int, target: str, result: str, *, detail: str | None = None,
        args: dict[str, Any] | None = None,
    ) -> None:
        if self._audit is not None:
            self._audit.write(
                actor="user", actor_id=str(user_id), action=action, target=_audit_safe(target),
                args=args or {}, result=result,
                detail=None if detail is None else _audit_safe(detail))

    def _manual_with_otp(self, kind: str, rest: str, now: datetime, user_id: int, chat_id: int) -> _Reaction:
        code = None
        if self._manual_ready() and self._manual.otp_enabled():
            pieces = rest.strip().split(maxsplit=1)
            if len(pieces) != 2:
                return _Reaction("Ошибка: укажите код и команду.", False)
            code, rest = pieces
        method = self._manual_run if kind == "run" else self._manual_shell
        return method(rest, now, user_id, chat_id, code=code)

    def _manual_run(self, rest: str, now: datetime, user_id: int, chat_id: int, *, code: str | None = None) -> _Reaction:
        if not self._manual_ready():
            return _Reaction(NO_MANUAL, False)
        try:
            name, args = split_run_arguments(rest)
        except ValueError as exc:
            self._audit_manual("manual.run_script", user_id, "run", "error", detail=str(exc),
                               args={"text": _audit_safe(rest[:200])})
            return _Reaction(f"Ошибка: {exc}.", False)
        audit_args = {"script": _audit_safe(name), "args": [_audit_safe(arg) for arg in args]}
        if self._manual.dry_run():
            self._audit_manual("manual.run_script", user_id, name, "denied", detail="dry_run", args=audit_args)
            return _Reaction("Ошибка: включён dry_run — ручные команды не исполняются.", False)
        prepared, error = self._manual.script_command(name, args)
        if prepared is None:
            # Скрипт с таким именем не найден: ищем job (этап 4), скрипты имеют приоритет.
            if self._jobs is not None and self._jobs.get_job(name) is not None:
                return self._manual_job(name, args, now, user_id, chat_id, code=code)
            self._audit_manual("manual.run_script", user_id, name, "error", detail=error or "unknown",
                               args=audit_args)
            return _Reaction(f"Ошибка: {error}.", False)
        return self._request_manual(
            prepared, now, user_id, chat_id, action="manual.run_script", audit_args=audit_args,
            kind=KIND_SCRIPT, def_id=name,
            payload={"script": name, "args": list(args), "chat_id": chat_id, "unit": prepared.unit}, code=code)

    def _manual_job(self, name: str, args: tuple[str, ...], now: datetime, user_id: int, chat_id: int, *, code: str | None = None) -> _Reaction:
        """`/run <job>`: executor, not systemd-run; confirmation per telegram.manual.confirm (spec §5.5, §10.2)."""
        assert self._jobs is not None and self._manual is not None
        job_audit_args = {"job": _audit_safe(name)}
        if args:
            self._audit_manual("manual.run_job", user_id, name, "error", detail="job takes no arguments",
                               args={**job_audit_args, "args": [_audit_safe(arg) for arg in args]})
            return _Reaction("Ошибка: job не принимает аргументы.", False)
        if self._manual.dry_run():
            self._audit_manual("manual.run_job", user_id, name, "denied", detail="dry_run", args=job_audit_args)
            return _Reaction("Ошибка: включён dry_run — ручные команды не исполняются.", False)
        job = self._jobs.get_job(name)
        if job is not None and not job.enabled:
            self._audit_manual("manual.run_job", user_id, name, "denied", detail="disabled", args=job_audit_args)
            return _Reaction(f"Ошибка: job «{name}» отключён в конфигурации.", False)
        if self._manual.otp_enabled():
            if code is None or not OtpRepo(self._db).consume(code, user_id=user_id, now=now):
                self._audit_manual("otp.denied", user_id, "manual", "denied")
                return _Reaction("Ошибка: код недействителен или исчерпан.", False)
        if self._manual.otp_enabled() or not self._manual.confirm_required():
            try:
                run_id = self._jobs.run_manually(name, actor="user", actor_id=str(user_id))
            except JobOverlapError as exc:
                self._audit_manual("manual.run_job", user_id, name, "denied", detail="busy", args=job_audit_args)
                return _Reaction(f"Ошибка: {exc}.", False)
            except (JobNotFoundError, JobDisabledError) as exc:
                self._audit_manual("manual.run_job", user_id, name, "denied", detail="unavailable",
                                   args=job_audit_args)
                return _Reaction(f"Ошибка: {exc}.", False)
            self._audit_manual("manual.run_job", user_id, name, "requested", detail=f"run {run_id}",
                               args=job_audit_args)
            return _Reaction(f"⏳ Job «{name}» запущен (run {run_id}).", True,
                             post=self._job_summary_post(run_id, name, chat_id))
        if self._confirmations is None:
            return _Reaction(NO_MANUAL, False)
        if self._confirmations.count_pending_for_user(user_id) >= MAX_MANUAL_PENDING:
            self._audit_manual("manual.run_job", user_id, name, "denied", detail="too_many_pending",
                               args=job_audit_args)
            return _Reaction(f"Ошибка: слишком много ожидающих подтверждений (не больше {MAX_MANUAL_PENDING}).", False)
        expires_at = now + self._manual.confirmation_timeout()
        confirmation_id = self._confirmations.create(
            kind=KIND_JOB, def_type="manual", def_id=name,
            payload={"job": name, "chat_id": chat_id}, channel=CHANNEL,
            user_id=user_id, created_at=now, expires_at=expires_at)
        self._audit_manual("manual.run_job", user_id, name, "requested",
                           detail=f"confirmation {confirmation_id}", args=job_audit_args)
        keyboard = [[{"text": BUTTON_RUN, "callback_data": f"manual:approve:{confirmation_id}"},
                     {"text": BUTTON_CANCEL, "callback_data": f"manual:deny:{confirmation_id}"}]]
        return _Reaction(f"Подтвердите запуск job:\n/run {name}\n\nЗапустить?", False, keyboard=keyboard)

    def _job_summary_post(self, run_id: str, job_id: str, chat_id: int) -> Callable[[], Awaitable[None]]:
        """Wait out a manual job run in the executor and report its status summary to the chat."""
        async def run() -> None:
            if self._jobs is None:
                return
            try:
                timeout = self._jobs.run_timeout_seconds(job_id)
            except Exception:
                timeout = 600.0
            finished = await self._jobs.wait_run(run_id, timeout=timeout)
            if finished is None:
                text = f"❌ Job «{job_id}»: запуск {run_id} не найден."
            elif finished.status == "succeeded":
                text = f"✅ Job «{job_id}» выполнен (run {run_id})."
            elif finished.status in ("queued", "running"):
                text = f"⏳ Job «{job_id}» всё ещё выполняется (run {run_id})."
            else:
                text = f"❌ Job «{job_id}» завершился: {finished.status}" + (
                    f" ({finished.error})" if finished.error else "") + f" (run {run_id})."
            with self._db.transaction():
                self._outbox.enqueue(channel=CHANNEL, payload={"text": text, "chat_id": chat_id},
                                     now=self._now())
            self._on_outbox()

        return run

    def _manual_shell(self, rest: str, now: datetime, user_id: int, chat_id: int, *, code: str | None = None) -> _Reaction:
        if not self._manual_ready():
            return _Reaction(NO_MANUAL, False)
        command = rest.strip()
        if not command:
            self._audit_manual("manual.shell", user_id, "shell", "error", detail="empty command")
            return _Reaction("Ошибка: нужна команда: /sh <команда>.", False)
        audit_args = {"command": _audit_safe(command)}
        if self._manual.dry_run():
            self._audit_manual("manual.shell", user_id, "shell", "denied", detail="dry_run", args=audit_args)
            return _Reaction("Ошибка: включён dry_run — ручные команды не исполняются.", False)
        prepared, error = self._manual.shell_command(command)
        if prepared is None:
            self._audit_manual("manual.shell", user_id, "shell", "denied", detail="disabled", args=audit_args)
            return _Reaction(f"Ошибка: {error}.", False)
        return self._request_manual(
            prepared, now, user_id, chat_id, action="manual.shell", audit_args=audit_args,
            kind=KIND_SHELL, def_id="shell",
            payload={"command": command, "chat_id": chat_id, "unit": prepared.unit}, code=code)

    def _request_manual(
        self, prepared: PreparedCommand, now: datetime, user_id: int, chat_id: int, *,
        action: str, audit_args: dict[str, Any], kind: str, def_id: str, payload: dict[str, Any],
        code: str | None = None,
    ) -> _Reaction:
        if self._manual.otp_enabled():
            if len(self._tasks) >= MAX_MANUAL_RUNNING:
                return _Reaction("Ошибка: слишком много выполняющихся команд.", False)
            if code is None or not OtpRepo(self._db).consume(code, user_id=user_id, now=now):
                self._audit_manual("otp.denied", user_id, "manual", "denied")
                return _Reaction("Ошибка: код недействителен или исчерпан.", False)
        if self._manual.otp_enabled() or not self._manual.confirm_required():
            if len(self._tasks) >= MAX_MANUAL_RUNNING:
                self._audit_manual(action, user_id, prepared.target, "denied", detail="busy", args=audit_args)
                return _Reaction(f"Ошибка: уже выполняется {MAX_MANUAL_RUNNING} ручные команды, подождите.", False)
            self._audit_manual(action, user_id, prepared.target, "requested", detail="immediate",
                               args=audit_args)
            post = self._execution(prepared, user_id, chat_id, confirmation_id=None, action=action,
                                   audit_args=audit_args)
            return _Reaction("⏳ Запускаю…", False, post=post)
        if self._confirmations.count_pending_for_user(user_id) >= MAX_MANUAL_PENDING:
            self._audit_manual(action, user_id, prepared.target, "denied", detail="too_many_pending",
                               args=audit_args)
            return _Reaction(
                f"Ошибка: слишком много ожидающих подтверждений (не больше {MAX_MANUAL_PENDING}).", False)
        expires_at = now + self._manual.confirmation_timeout()
        confirmation_id = self._confirmations.create(
            kind=kind, def_type="manual", def_id=def_id, payload=payload, channel=CHANNEL,
            user_id=user_id, created_at=now, expires_at=expires_at)
        self._audit_manual(action, user_id, prepared.target, "requested",
                           detail=f"confirmation {confirmation_id}", args=audit_args)
        text = f"Подтвердите выполнение:\n{prepared.description}\n\nЗапустить?"
        keyboard = [[{"text": BUTTON_RUN, "callback_data": f"manual:approve:{confirmation_id}"},
                     {"text": BUTTON_CANCEL, "callback_data": f"manual:deny:{confirmation_id}"}]]
        return _Reaction(text, False, keyboard=keyboard)

    def _prepare_from_confirmation(self, confirmation: Confirmation) -> tuple[PreparedCommand | None, str | None]:
        if self._manual is None:
            return None, "ручное управление не настроено"
        raw_unit = confirmation.payload.get("unit")
        unit = raw_unit if isinstance(raw_unit, str) and raw_unit else None
        if confirmation.kind == KIND_SHELL:
            command = confirmation.payload.get("command")
            if not isinstance(command, str):
                return None, "повреждённое подтверждение"
            return self._manual.shell_command(command, unit=unit)
        if confirmation.kind == KIND_SCRIPT:
            raw_args = confirmation.payload.get("args", [])
            if not isinstance(raw_args, list):
                return None, "повреждённое подтверждение"
            return self._manual.script_command(confirmation.def_id, tuple(str(a) for a in raw_args), unit=unit)
        return None, "неизвестный вид команды"

    def _manual_press(
        self, word: str, confirmation_id: int, now: datetime, user_id: int, chat_id: int,
    ) -> _Reaction:
        if not self._manual_ready():
            return _Reaction(NO_MANUAL, False)
        if word == "approve" and self._manual.otp_enabled():
            return _Reaction("Ошибка: требуется новая команда с кодом доступа.", False)
        confirmation = self._confirmations.get(confirmation_id)
        if confirmation is None:
            return _Reaction(f"Ошибка: подтверждение #{confirmation_id} не найдено.", False)
        if confirmation.kind not in MANUAL_KINDS:
            return _Reaction(UNKNOWN_BUTTON, False)
        action = _action_for(confirmation.kind)
        audit_args = _confirmation_args(confirmation)
        if user_id != confirmation.user_id:
            self._audit_manual(action, user_id, confirmation.def_id, "denied", detail="not_requester",
                               args=audit_args)
            return _Reaction("Ошибка: это подтверждение создано другим пользователем.", False)
        if confirmation.payload.get("chat_id") != chat_id:
            self._audit_manual(action, user_id, confirmation.def_id, "denied", detail="chat_mismatch",
                               args=audit_args)
            return _Reaction("Ошибка: это подтверждение создано в другом чате.", False)
        if confirmation.status != "pending":
            if confirmation.status == APPROVED and confirmation.resolved_at is None:
                return _Reaction("Ошибка: подтверждение уже выполняется.", False)
            if confirmation.status == EXPIRED:
                return _Reaction("Ошибка: подтверждение истекло.", False)
            return _Reaction("Ошибка: подтверждение уже обработано.", False)
        if now >= confirmation.expires_at:
            if self._confirmations.mark_expired(confirmation_id, now=now):
                self._audit_manual(action, user_id, confirmation.def_id, "expired", detail="expired",
                                   args=audit_args)
            return _Reaction("Ошибка: подтверждение истекло.", False)
        if word == "deny":
            if self._confirmations.claim(confirmation_id, DENIED, now=now):
                self._audit_manual(action, user_id, confirmation.def_id, "denied", detail="denied_by_user",
                                   args=audit_args)
                return _Reaction("❌ Отменено.", False)
            return _Reaction("Ошибка: подтверждение уже обработано.", False)
        # approve: policy сверяется заново — с момента запроса reload мог всё поменять
        if self._manual.dry_run():
            if self._confirmations.claim(confirmation_id, DENIED, now=now):
                self._audit_manual(action, user_id, confirmation.def_id, "denied", detail="dry_run",
                                   args=audit_args)
            return _Reaction("Ошибка: включён dry_run — ручные команды не исполняются.", False)
        if confirmation.kind == KIND_JOB:
            # Job идёт через executor (§5.5): claim → run в очереди → подтверждение закроет executor.
            if self._jobs is None or not self._confirmations.claim(confirmation_id, APPROVED, now=now):
                return _Reaction("Ошибка: подтверждение уже обработано или истекло.", False)
            try:
                run_id = self._jobs.run_manually(
                    confirmation.def_id, actor="user", actor_id=str(user_id),
                    confirmation_id=confirmation_id)
            except (JobNotFoundError, JobDisabledError, JobOverlapError) as exc:
                self._confirmations.reject_approved(confirmation_id, now=now)
                self._audit_manual(action, user_id, confirmation.def_id, "denied",
                                   detail=_audit_safe(str(exc))[:200], args=audit_args)
                return _Reaction(f"Ошибка: {exc}.", False)
            self._audit_manual(action, user_id, confirmation.def_id, "requested",
                               detail=f"run {run_id}", args=audit_args)
            return _Reaction(f"▶️ Job «{confirmation.def_id}» запущен (run {run_id}).", True,
                             post=self._job_summary_post(run_id, confirmation.def_id, chat_id))
        prepared, error = self._prepare_from_confirmation(confirmation)
        if prepared is None:
            if self._confirmations.claim(confirmation_id, DENIED, now=now):
                self._audit_manual(action, user_id, confirmation.def_id, "denied",
                                   detail=error or "not allowed", args=audit_args)
            return _Reaction(f"Ошибка: {error}.", False)
        if len(self._tasks) >= MAX_MANUAL_RUNNING:
            self._audit_manual(action, user_id, confirmation.def_id, "denied", detail="busy", args=audit_args)
            return _Reaction(f"Ошибка: уже выполняется {MAX_MANUAL_RUNNING} ручные команды, подождите.", False)
        if not self._confirmations.claim(confirmation_id, APPROVED, now=now):
            return _Reaction("Ошибка: подтверждение уже обработано или истекло.", False)
        post = self._execution(prepared, user_id, chat_id, confirmation_id=confirmation_id, action=action,
                               audit_args=audit_args)
        return _Reaction("▶️ Запускаю…", False, post=post)

    def _execution(
        self, prepared: PreparedCommand, user_id: int, chat_id: int, *,
        confirmation_id: int | None, action: str, audit_args: dict[str, Any],
    ) -> Callable[[], Awaitable[None]]:
        async def run() -> None:
            try:
                await self._execute(prepared, user_id, chat_id, confirmation_id=confirmation_id,
                                    action=action, audit_args=audit_args)
            except Exception:
                log.exception("telegram: ручная команда %s не завершилась", prepared.target)

        return run

    async def _execute(
        self, prepared: PreparedCommand, user_id: int, chat_id: int, *,
        confirmation_id: int | None, action: str, audit_args: dict[str, Any],
    ) -> None:
        if not self._manual_ready():
            return
        # policy перепроверяется прямо перед запуском (reload мог выключить shell/dry_run/убрать скрипт)
        error: str | None = None
        detail: str | None = None
        fresh: PreparedCommand | None = None
        if self._manual.dry_run():
            error = "включён dry_run — ручные команды не исполняются"
            detail = "dry_run"
        elif user_id not in self.allowed_user_ids:
            error = "пользователь больше не в allowlist"
            detail = "not_allowed"
        elif prepared.kind == KIND_SHELL:
            fresh, error = self._manual.shell_command(prepared.command or "", unit=prepared.unit)
        elif prepared.kind == KIND_SCRIPT:
            fresh, error = self._manual.script_command(prepared.target, prepared.args, unit=prepared.unit)
        else:
            error = "неизвестный вид команды"
        if fresh is None:
            with self._db.transaction():
                now = self._now()
                self._audit_manual(action, user_id, prepared.target, "denied",
                                   detail=detail or error or "not allowed", args=audit_args)
                if confirmation_id is not None:
                    self._confirmations.reject_approved(confirmation_id, now=now)
                self._outbox.enqueue(
                    channel=CHANNEL, payload={"text": f"❌ Не выполнено: {error}.", "chat_id": chat_id}, now=now)
            self._on_outbox()
            return
        outcome = await self._manual.run(fresh)
        text = format_outcome(fresh, outcome)
        result = "ok" if outcome.ok else "error"
        detail = (f"error={outcome.error}" if outcome.error is not None
                  else f"exit={outcome.exit_code} timeout={outcome.timed_out}")
        with self._db.transaction():
            now = self._now()
            self._audit_manual(action, user_id, prepared.target, result, detail=detail, args=audit_args)
            if confirmation_id is not None:
                self._confirmations.finish(confirmation_id, now=now)
            self._outbox.enqueue(channel=CHANNEL, payload={"text": text, "chat_id": chat_id}, now=now)
        self._on_outbox()

    def _expire_overdue(self, now: datetime) -> None:
        if self._confirmations is not None and self._audit is not None:
            expire_overdue_confirmations(confirmations=self._confirmations, audit=self._audit, now=now)
        if self._rules is not None:
            self._rules.expire_confirmations(now)
        if self._llm is not None:
            self._llm.expire_overdue(now)

    def _listing(self) -> str:
        active = [reminder for status in ("pending", "notified") for reminder in self._reminders.list(status)]
        if not active:
            return NO_REMINDERS
        active.sort(key=lambda reminder: (reminder.due_at, reminder.id))
        lines = [f"#{reminder.id} {_when(reminder.due_at)} {' '.join(reminder.text.split())}"
                 for reminder in active[:MAX_LISTED]]
        if len(active) > MAX_LISTED:
            lines.append(f"… и ещё {len(active) - MAX_LISTED}")
        return "\n".join(lines)

    def _monitors_listing(self) -> str:
        monitors = self._monitors_provider() if self._monitors_provider is not None else []
        if not monitors:
            return NO_MONITORS
        lines: list[str] = []
        for item in monitors[:MAX_LISTED]:
            line = f"{item.get('id', '?')}: {item.get('status', 'unknown')}"
            value = item.get("value")
            if value is not None:
                line += f" ({value})"
            error = item.get("last_error")
            if error:
                line += f" — {' '.join(str(error).split())}"
            lines.append(line)
        if len(monitors) > MAX_LISTED:
            lines.append(f"… и ещё {len(monitors) - MAX_LISTED}")
        return "\n".join(lines)

    def _rules_command(self, rest: str, user_id: int) -> str:
        if self._rules is None:
            return NO_RULES
        parts = rest.split()
        if not parts or parts == ["list"]:
            return self._rules_listing()
        if len(parts) == 2 and parts[0] in ("enable", "disable"):
            rule_id = parts[1]
            if parts[0] == "enable":
                view = self._rules.rule_view(rule_id)
                if view is not None and not view.get("enabled", True):
                    return f"Ошибка: правило «{rule_id}» отключено в конфигурации (rules.yaml)."
                ok = self._rules.enable_rule(rule_id, actor="user", actor_id=str(user_id))
                return f"✅ Правило «{rule_id}» включено." if ok else f"Ошибка: правило «{rule_id}» не найдено."
            ok = self._rules.disable_rule(rule_id, actor="user", actor_id=str(user_id))
            return f"⏸ Правило «{rule_id}» отключено." if ok else f"Ошибка: правило «{rule_id}» не найдено."
        return "Ошибка: /rules [list|enable|disable <id>]."

    def _rules_listing(self) -> str:
        if self._rules is None:
            return NO_RULES
        rules = self._rules.list_rules()
        if not rules:
            return NO_RULES
        lines: list[str] = []
        for item in rules[:MAX_LISTED]:
            if not item.get("enabled", True):
                status = "disabled(config)"
            elif item.get("disabled"):
                status = "disabled"
                if item.get("disabled_reason"):
                    status += f"({item['disabled_reason']})"
            else:
                status = "enabled"
            lines.append(f"{item['id']}: {status}, mode={item.get('mode')}, "
                         f"failures={item.get('consecutive_failures', 0)}")
        if len(rules) > MAX_LISTED:
            lines.append(f"… и ещё {len(rules) - MAX_LISTED}")
        return "\n".join(lines)

    def _runs_listing(self, rest: str) -> str:
        if self._rules is None:
            return NO_RUNS
        limit = 10
        text = rest.strip()
        if text:
            try:
                limit = int(text)
            except ValueError:
                return "Ошибка: /runs [n], где n — число от 1 до 30."
            if not 1 <= limit <= MAX_LISTED:
                return f"Ошибка: n должно быть от 1 до {MAX_LISTED}."
        runs = self._rules.list_runs(limit=limit)
        if not runs:
            return NO_RUNS
        lines: list[str] = []
        for run in runs:
            line = f"{run['id'][:8]} [{run['status']}] {run['def_type']}:{run['def_id']}"
            if run.get("error"):
                line += f" — {' '.join(str(run['error']).split())}"
            lines.append(line)
        return "\n".join(lines)
