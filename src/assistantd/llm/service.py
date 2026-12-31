"""LLM service (spec §13): tool calling over the control plane, confirmations, config proposals.

The model never gets a shell, `/run`, `/sh` or a file path: it can only call the typed tools
below. Every call — allowed, denied or failed — is audited with `actor = llm`. Mutating calls
create a Telegram inline confirmation (`pending_confirmations`, kind `llm_action`) and are
executed only after the button press re-validates them against the current policy; a proposed
configuration document is validated as a whole, shown as a diff, and written atomically (with a
reload) only after confirmation.
"""

from __future__ import annotations

import difflib
import hashlib
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import yaml

from ..audit import AuditLogger, redact_details, redact_text
from ..config.loader import (
    JOBS_FILE,
    MONITORS_FILE,
    POLICY_FILE,
    RULES_FILE,
    ConfigError,
    ConfigLoader,
)
from ..config.models import LlmConfig
from ..jobs.service import JobDisabledError, JobNotFoundError, JobOverlapError, JobService
from ..reminders import InvalidReminderStateError, ReminderNotFoundError, ReminderService
from ..store.confirmations import APPROVED, DENIED, ConfirmationRepo
from ..store.db import Database
from ..store.outbox import OutboxRepo
from ..store.runs import RunRepo
from ..timeutil import format_utc, parse_duration, parse_reminder_due, parse_utc, utc_now
from .provider import LlmError, LlmProvider, LlmUnavailableError, OllamaProvider

log = logging.getLogger(__name__)

__all__ = [
    "LLM_CONFIRM_KIND",
    "AskResult",
    "ConfigProposal",
    "LlmConfirmationUnavailable",
    "LlmError",
    "LlmService",
    "LlmUnavailableError",
    "TOOL_SCHEMAS",
]

LLM_CONFIRM_KIND = "llm_action"
CONFIRMATION_MESSAGE_LIMIT = 4096  # Telegram counts UTF-16 code units, not Python characters.
HISTORY_LIMIT = 20

CONFIG_TARGETS = {
    "policy": POLICY_FILE,
    "monitors": MONITORS_FILE,
    "rules": RULES_FILE,
    "jobs": JOBS_FILE,
}


def confirmation_message(summary: str) -> str:
    """The exact text sent with the inline buttons; also used to check its size."""
    return f"LLM запрашивает действие:\n{summary}\n\nПодтвердить?"


def _documents_hash(documents: dict[str, str]) -> str:
    canonical = json.dumps(documents, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class LlmConfirmationUnavailable(LlmError):
    """A mutating call needs a Telegram chat to confirm in, and none was given (fail-closed)."""


class _ToolError(Exception):
    """A tool call the model made is invalid or cannot be done; its text goes back to the model."""


@dataclass(frozen=True)
class AskResult:
    text: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    pending_confirmation_id: int | None = None
    declined: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ConfigProposal:
    confirmation_id: int
    filename: str
    diff: str
    document: dict[str, Any]


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required or [],
                "additionalProperties": False,
            },
        },
    }


_STR = {"type": "string"}
_INT = {"type": "integer"}

TOOL_SCHEMAS: list[dict[str, Any]] = [
    _tool("system_status", "Статус демона: версия, хеш конфигурации, счётчики напоминаний, числа jobs/правил/мониторов.", {}),
    _tool("reminders_list", "Активные напоминания (по умолчанию — все не завершённые списком pending/notified).",
          {"status": {"type": "string", "enum": ["pending", "notified", "done", "cancelled"]},
           "limit": _INT}),
    _tool("reminders_add", "Создать напоминание. Ровно одно из полей in (интервал от сейчас: 10m, 2h) или at (ISO 8601 момент).",
          {"text": _STR, "in": _STR, "at": _STR}, ["text"]),
    _tool("reminders_done", "Отметить напоминание выполненным.", {"id": _INT}, ["id"]),
    _tool("reminders_cancel", "Отменить напоминание.", {"id": _INT}, ["id"]),
    _tool("reminders_snooze", "Отложить напоминание на минуты.", {"id": _INT, "minutes": _INT}, ["id", "minutes"]),
    _tool("jobs_list", "Список заданий (jobs) с расписанием, следующим срабатыванием и последним запуском.", {}),
    _tool("jobs_run", "Запустить job вручную сейчас.", {"job_id": _STR}, ["job_id"]),
    _tool("runs_list", "Последние запуски правил и jobs.", {"limit": _INT, "def_type": {"type": "string", "enum": ["rule", "job"]},
                                                        "status": _STR}),
    _tool("rules_list", "Правила автоматизации и их состояние.", {}),
    _tool("monitors_list", "Мониторы и их текущее состояние.", {}),
    _tool("config_propose", "Предложить изменение одного конфигурационного файла (policy/monitors/rules/jobs). "
                            "Документ валидируется целиком и применяется только после подтверждения пользователя в Telegram.",
          {"target": {"type": "string", "enum": list(CONFIG_TARGETS)}, "document": {"type": "object"}}, ["target", "document"]),
]

READONLY_TOOLS = frozenset({"system_status", "reminders_list", "jobs_list", "runs_list", "rules_list", "monitors_list"})
MUTATING_TOOLS = frozenset({"reminders_add", "reminders_done", "reminders_cancel", "reminders_snooze",
                            "jobs_run", "config_propose"})
ALWAYS_CONFIRM_TOOLS = frozenset({"config_propose"})
_ALL_TOOLS = READONLY_TOOLS | MUTATING_TOOLS
_TOOL_ALIASES = {name.replace("_", "."): name for name in _ALL_TOOLS}


def _int_arg(args: dict[str, Any], key: str) -> int:
    value = args.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _ToolError(f"аргумент {key} должен быть целым числом")
    return value


def _check_keys(args: dict[str, Any], allowed: set[str]) -> None:
    extra = sorted(set(args) - allowed)
    if extra:
        raise _ToolError(f"неизвестные аргументы: {', '.join(extra)}")


class LlmService:
    """One conversation loop: model → validated tools → (confirmation) → model."""

    def __init__(
        self,
        *,
        db: Database,
        loader: ConfigLoader,
        audit: AuditLogger | None = None,
        reminders: ReminderService | None = None,
        jobs: JobService | None = None,
        runs: RunRepo | None = None,
        rules: Any | None = None,
        monitors: Any | None = None,
        confirmations: ConfirmationRepo | None = None,
        outbox: OutboxRepo | None = None,
        provider: LlmProvider | None = None,
        provider_factory: Callable[[LlmConfig], LlmProvider] | None = None,
        apply_document: Callable[[str, dict[str, Any]], Any] | None = None,
        on_confirmation_needed: Callable[[int, str, int | None], None] | None = None,
        on_outbox: Callable[[], None] = lambda: None,
        version: str = "",
        started_at: datetime | None = None,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._db = db
        self._loader = loader
        self._audit = audit
        self._reminders = reminders
        self._jobs = jobs
        self._runs = runs if runs is not None else RunRepo(db)
        self._rules = rules
        self._monitors = monitors
        self._confirmations = confirmations if confirmations is not None else ConfirmationRepo(db)
        self._outbox = outbox
        self._provider = provider
        self._provider_factory = provider_factory
        self._apply_document = apply_document
        self._on_confirmation_needed = on_confirmation_needed
        self._on_outbox = on_outbox
        self._version = version
        self._started_at = started_at
        self._now = now
        self._history: dict[str, list[dict[str, Any]]] = {}

    # --- status ---------------------------------------------------------------

    def is_enabled(self) -> bool:
        try:
            return bool(self._loader.snapshot.policy.llm.enabled)
        except Exception:
            return False

    def status_info(self) -> dict[str, Any]:
        try:
            llm = self._loader.snapshot.policy.llm
        except Exception:
            return {"enabled": False, "configured": False, "model": None, "base_url": None}
        return {
            "enabled": bool(llm.enabled),
            "configured": bool(llm.enabled),
            "model": llm.model,
            "base_url": llm.base_url,
            "timeout": llm.timeout,
            "think": llm.think,
            "num_ctx": llm.num_ctx,
            "num_predict": llm.num_predict,
            "confirm_mutating": self._confirm_required(),
        }

    def _confirm_required(self) -> bool:
        policy = self._loader.snapshot.policy
        return bool(policy.llm.confirm_mutating and policy.defaults.llm_confirm_mutating)

    def _provider_for(self, config: LlmConfig) -> LlmProvider:
        if self._provider_factory is not None:
            return self._provider_factory(config)
        if self._provider is not None:
            return self._provider
        return OllamaProvider(config.base_url, config.model, config.timeout, think=config.think,
                              num_ctx=config.num_ctx, num_predict=config.num_predict)

    # --- the conversation -------------------------------------------------------

    async def ask(
        self, text: str, *, origin: str = "telegram", actor_id: str = "user",
        chat_id: int | None = None, user_id: int | None = None,
    ) -> AskResult:
        """Run one user request through the model and its tools until a final text comes back."""
        snapshot = self._loader.snapshot
        policy = snapshot.policy
        if not policy.llm.enabled:
            raise LlmUnavailableError("LLM выключен в policy.yaml (llm.enabled: false)")
        if not text or not text.strip():
            raise LlmError("пустой запрос")
        provider = self._provider_for(policy.llm)
        confirm_required = self._confirm_required()
        max_calls = max(0, int(policy.llm.max_tool_calls_per_request))
        key = f"{origin}:{actor_id}:{chat_id}"
        now = self._now()
        system = (
            "Ты — помощник локального демона assistantd. Отвечай кратко по-русски. "
            "Действуй только через инструменты; shell, ручных команд и редактирования файлов у тебя нет. "
            f"Текущее время (UTC): {format_utc(now)}. Напоминания «через 10 минут» — это reminders_add с in=\"10m\"."
        )
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        messages.extend(self._history.get(key, []))
        messages.append({"role": "user", "content": text.strip()})

        tool_calls_log: list[dict[str, Any]] = []
        declined: list[str] = []
        pending_id: int | None = None
        executed = 0
        final = ""

        while True:
            # At most one synthesis turn after the tool budget is exhausted. A model
            # that keeps requesting tools even without schemas cannot prolong the loop.
            final_turn = executed >= max_calls
            response = provider.chat(messages, None if final_turn else TOOL_SCHEMAS)
            if inspect.isawaitable(response):
                response = await response
            if not isinstance(response, dict):
                raise LlmError("модель вернула неожиданный ответ")
            message = response.get("message") if isinstance(response.get("message"), dict) else response
            raw_calls = message.get("tool_calls") or response.get("tool_calls") or []
            calls = [self._normalize_call(item) for item in raw_calls if isinstance(item, dict)]
            if not calls:
                final = str(message.get("content") or "").strip()
                break
            messages.append({
                "role": "assistant",
                "content": message.get("content") or "",
                "tool_calls": raw_calls,
            })
            stop = False
            for name, args in calls:
                tool_calls_log.append({"name": name, "arguments": redact_details(args)})
                if executed >= max_calls:
                    declined.append(name)
                    self._audit_tool(name, args, actor_id, "denied", "tool_call_limit")
                    result: dict[str, Any] = {"error": "превышен лимит вызовов инструментов на один запрос"}
                else:
                    executed += 1
                    result, pending, summary, was_declined = self._handle_tool(
                        name, args, origin=origin, actor_id=actor_id, chat_id=chat_id,
                        user_id=user_id, confirm_required=confirm_required, now=now)
                    if was_declined:
                        declined.append(name)
                    if pending is not None:
                        pending_id = pending
                        note = str(message.get("content") or "").strip()
                        final = ((note + "\n") if note else "") + (
                            f"⏳ Нужно подтверждение в Telegram: {summary} "
                            f"(подтверждение №{pending_id}). Пока оно не нажато, действие не выполнено.")
                        stop = True
                messages.append({"role": "tool", "name": name,
                                 "content": json.dumps(result, ensure_ascii=False)})
                if stop:
                    break
            if stop:
                break
            if final_turn:
                final = "Достигнут лимит вызовов инструментов на один запрос."
                break

        if not final:
            final = "Готово." if tool_calls_log else "Не понял запрос — уточните, пожалуйста."
        final = final[:4096]
        history = self._history.setdefault(key, [])
        history.append({"role": "user", "content": text.strip()})
        history.append({"role": "assistant", "content": final})
        del history[:-HISTORY_LIMIT]
        return AskResult(text=final, tool_calls=tool_calls_log,
                         pending_confirmation_id=pending_id, declined=declined)

    @staticmethod
    def _normalize_call(raw: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        function = raw.get("function") if isinstance(raw.get("function"), dict) else raw
        name = str(function.get("name") or raw.get("name") or "unknown")
        name = _TOOL_ALIASES.get(name, name)
        arguments = function.get("arguments", raw.get("arguments", {}))
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except ValueError:
                arguments = {}
        if not isinstance(arguments, dict):
            arguments = {}
        return name, arguments

    # --- tool handling -----------------------------------------------------------

    def _handle_tool(
        self, name: str, args: dict[str, Any], *, origin: str, actor_id: str,
        chat_id: int | None, user_id: int | None, confirm_required: bool, now: datetime,
    ) -> tuple[dict[str, Any], int | None, str | None, bool]:
        """Returns (result for the model, pending confirmation id, summary, declined)."""
        if name not in _ALL_TOOLS:
            self._audit_tool(name, args, actor_id, "denied", "unknown_tool")
            return {"error": f"инструмент «{name}» недоступен"}, None, None, True
        try:
            normalized = self._validate(name, args, now)
        except _ToolError as exc:
            self._audit_tool(name, args, actor_id, "error", str(exc))
            return {"error": str(exc)}, None, None, False

        if name in READONLY_TOOLS:
            try:
                result = self._execute_readonly(name, normalized)
            except Exception as exc:                       # a broken view must not kill the daemon
                log.exception("llm: read tool %s failed", name)
                message = redact_text(f"{type(exc).__name__}: {exc}")[:300]
                self._audit_tool(name, normalized, actor_id, "error", message)
                return {"error": "инструмент не сработал"}, None, None, False
            self._audit_tool(name, normalized, actor_id, "ok")
            return result, None, None, False

        needs_confirm = name in ALWAYS_CONFIRM_TOOLS or confirm_required
        if needs_confirm:
            if chat_id is None:
                self._audit_tool(name, normalized, actor_id, "denied", "confirmation_unavailable")
                return {"error": "изменяющее действие требует подтверждения в Telegram, "
                                 "но чат не указан: вызов отклонён"}, None, None, True
            confirmation_id, summary = self._request_confirmation(
                name, normalized, origin=origin, actor_id=actor_id, chat_id=chat_id, user_id=user_id, now=now)
            return {"pending_confirmation": confirmation_id,
                    "message": "действие ожидает подтверждения пользователя в Telegram"}, confirmation_id, summary, False

        try:
            result = self._execute_mutating(name, normalized, actor_id=actor_id, confirmation_id=None)
        except _ToolError as exc:
            self._audit_tool(name, normalized, actor_id, "error", str(exc))
            return {"error": str(exc)}, None, None, False
        self._audit_tool(name, normalized, actor_id, "ok")
        return result, None, None, False

    def _validate(self, name: str, args: dict[str, Any], now: datetime) -> dict[str, Any]:
        if name == "system_status" or name == "jobs_list" or name == "rules_list" or name == "monitors_list":
            _check_keys(args, set())
            return {}
        if name == "reminders_list":
            _check_keys(args, {"status", "limit"})
            status = args.get("status")
            if status is not None and status not in ("pending", "notified", "done", "cancelled"):
                raise _ToolError("status должен быть одним из pending/notified/done/cancelled")
            limit = args.get("limit", 20)
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
                raise _ToolError("limit должен быть от 1 до 50")
            return {"status": status, "limit": limit}
        if name == "reminders_add":
            _check_keys(args, {"text", "in", "in_", "at", "due_at"})
            text = args.get("text")
            if not isinstance(text, str) or not text.strip():
                raise _ToolError("нужен непустой text напоминания")
            if len(text.strip()) > 4096:
                raise _ToolError("текст напоминания слишком длинный")
            when_in = args.get("in") if args.get("in") is not None else args.get("in_")
            at = args.get("at")
            due_at = args.get("due_at")          # the normalized form a stored confirmation carries
            given = sum(value is not None for value in (when_in, at, due_at))
            if given != 1:
                raise _ToolError("нужно ровно одно из полей in (интервал), at или due_at (момент)")
            if due_at is not None:
                try:
                    due = parse_utc(due_at)
                except Exception:
                    raise _ToolError("due_at должен быть ISO 8601 с часовым поясом") from None
            else:
                try:
                    due = parse_reminder_due(at=at, in_=when_in, now=now)
                except ValueError as exc:
                    raise _ToolError(redact_text(str(exc))) from None
            return {"text": text.strip(), "due_at": format_utc(due)}
        if name in ("reminders_done", "reminders_cancel"):
            _check_keys(args, {"id"})
            reminder_id = _int_arg(args, "id")
            if reminder_id <= 0:
                raise _ToolError("id должен быть положительным")
            return {"id": reminder_id}
        if name == "reminders_snooze":
            _check_keys(args, {"id", "minutes"})
            reminder_id = _int_arg(args, "id")
            minutes = _int_arg(args, "minutes")
            if reminder_id <= 0:
                raise _ToolError("id должен быть положительным")
            if not 1 <= minutes <= 10080:
                raise _ToolError("minutes должен быть от 1 до 10080")
            return {"id": reminder_id, "minutes": minutes}
        if name == "jobs_run":
            _check_keys(args, {"job_id"})
            job_id = args.get("job_id")
            if not isinstance(job_id, str) or not job_id or len(job_id) > 64:
                raise _ToolError("нужен job_id")
            return {"job_id": job_id}
        if name == "runs_list":
            _check_keys(args, {"limit", "def_type", "status"})
            limit = args.get("limit", 20)
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
                raise _ToolError("limit должен быть от 1 до 50")
            def_type = args.get("def_type")
            if def_type is not None and def_type not in ("rule", "job"):
                raise _ToolError("def_type должен быть rule или job")
            status = args.get("status")
            if status is not None and not isinstance(status, str):
                raise _ToolError("status должен быть строкой")
            return {"limit": limit, "def_type": def_type, "status": status}
        if name == "config_propose":
            # Stored preview metadata is recomputed, never trusted from the model.
            _check_keys(args, {"target", "document", "filename", "diff", "base_hash"})
            return self._validated_proposal(args.get("target"), args.get("document"))
        raise _ToolError(f"инструмент «{name}» недоступен")

    def _validated_proposal(self, target: Any, document: Any) -> dict[str, Any]:
        if not isinstance(target, str):
            raise _ToolError("нужен target: policy, monitors, rules или jobs")
        key = target[:-5] if target.endswith(".yaml") else target
        filename = CONFIG_TARGETS.get(key)
        if filename is None:
            raise _ToolError("target должен быть одним из policy/monitors/rules/jobs")
        normalized = self._coerce_document(document)
        try:
            current = self._config_documents()
            self._loader.build_candidate({filename: normalized})
        except ConfigError as exc:
            raise _ToolError("; ".join(exc.errors)[:500]) from None
        args = {"target": key, "filename": filename, "document": normalized,
                "diff": self._diff(filename, current[filename], normalized),
                "base_hash": _documents_hash(current)}
        # Refuse the proposal rather than silently truncating a diff that the user
        # needs to inspect in its entirety before approving a write.
        message = confirmation_message(self._summary("config_propose", args))
        if len(message.encode("utf-16-le")) // 2 > CONFIRMATION_MESSAGE_LIMIT:
            raise _ToolError("diff слишком велик для полного показа в Telegram; "
                             "предложите меньшее изменение конфигурации")
        return args

    def _config_documents(self) -> dict[str, str]:
        return {filename: self._loader.document_text(filename) for filename in CONFIG_TARGETS.values()}

    @staticmethod
    def _coerce_document(document: Any) -> dict[str, Any]:
        if isinstance(document, str):
            try:
                document = yaml.safe_load(document)
            except yaml.YAMLError:
                raise _ToolError("document не является корректным YAML") from None
        if not isinstance(document, dict):
            raise _ToolError("document должен быть объектом YAML-документа")
        return document

    @staticmethod
    def _diff(filename: str, current: str, document: dict[str, Any]) -> str:
        proposed = yaml.safe_dump(document, allow_unicode=True, sort_keys=False, default_flow_style=False)
        lines = difflib.unified_diff(
            current.splitlines(keepends=True), proposed.splitlines(keepends=True),
            fromfile=f"{filename} (текущий)", tofile=f"{filename} (предложение)")
        return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                       for line in lines).rstrip("\n")

    # --- execution ---------------------------------------------------------------

    def _execute_readonly(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        snapshot = self._loader.snapshot
        if name == "system_status":
            return {
                "version": self._version or "unknown",
                "config_hash": snapshot.config_hash,
                "started_at": None if self._started_at is None else format_utc(self._started_at),
                "reminders": self._reminders.count_by_status() if self._reminders is not None else {},
                "jobs": len(snapshot.jobs),
                "rules": len(snapshot.rules),
                "monitors": len(snapshot.monitors),
            }
        if name == "reminders_list":
            if self._reminders is None:
                raise _ToolError("напоминания недоступны")
            rows = self._reminders.list(args["status"])[: args["limit"]]
            return {"reminders": [
                {"id": item.id, "text": item.text, "due_at": format_utc(item.due_at),
                 "status": item.status, "created_by": item.created_by} for item in rows]}
        if name == "jobs_list":
            if self._jobs is not None:
                return {"jobs": self._jobs.views()}
            return {"jobs": [job.model_dump(mode="json") for job in snapshot.jobs]}
        if name == "runs_list":
            runs = self._runs.list(limit=args["limit"], def_type=args["def_type"])
            shown = [run.to_dict() for run in runs]
            if args["status"] is not None:
                shown = [item for item in shown if item.get("status") == args["status"]]
            return {"runs": shown}
        if name == "rules_list":
            if self._rules is not None and hasattr(self._rules, "list_rules"):
                return {"rules": self._rules.list_rules()}
            return {"rules": [{"id": rule.id, "enabled": rule.enabled} for rule in snapshot.rules]}
        if name == "monitors_list":
            if self._monitors is not None and hasattr(self._monitors, "views"):
                return {"monitors": self._monitors.views()}
            return {"monitors": [{"id": item.id} for item in snapshot.monitors]}
        raise _ToolError(f"инструмент «{name}» недоступен")

    def _execute_mutating(
        self, name: str, args: dict[str, Any], *, actor_id: str, confirmation_id: int | None,
    ) -> dict[str, Any]:
        if name == "reminders_add":
            if self._reminders is None:
                raise _ToolError("напоминания недоступны")
            due = parse_utc(args["due_at"])
            reminder = self._reminders.create(text=args["text"], due_at=due, created_by="llm")
            return {"id": reminder.id, "text": reminder.text, "due_at": format_utc(reminder.due_at),
                    "status": reminder.status}
        if name in ("reminders_done", "reminders_cancel", "reminders_snooze"):
            if self._reminders is None:
                raise _ToolError("напоминания недоступны")
            try:
                if name == "reminders_done":
                    reminder = self._reminders.done(args["id"], actor_id="llm")
                elif name == "reminders_cancel":
                    reminder = self._reminders.cancel(args["id"], actor_id="llm")
                else:
                    reminder = self._reminders.snooze(args["id"], args["minutes"], actor_id="llm")
            except ReminderNotFoundError:
                raise _ToolError(f"напоминание {args['id']} не найдено") from None
            except InvalidReminderStateError:
                raise _ToolError(f"напоминание {args['id']} уже завершено") from None
            except ValueError as exc:
                raise _ToolError(redact_text(str(exc))) from None
            return {"id": reminder.id, "status": reminder.status, "due_at": format_utc(reminder.due_at)}
        if name == "jobs_run":
            telegram = self._loader.snapshot.policy.telegram
            if telegram is not None and telegram.manual.otp.enabled:
                raise _ToolError("запуск через LLM отключён: используйте /run с кодом доступа")
            if self._jobs is None:
                raise _ToolError("jobs не подключены")
            try:
                run_id = self._jobs.run_manually(
                    args["job_id"], actor="llm", actor_id=actor_id, confirmation_id=confirmation_id)
            except JobNotFoundError as exc:
                raise _ToolError(str(exc)) from None
            except (JobDisabledError, JobOverlapError) as exc:
                raise _ToolError(str(exc)) from None
            return {"job_id": args["job_id"], "run_id": run_id}
        raise _ToolError(f"инструмент «{name}» недоступен")

    # --- confirmations -------------------------------------------------------------

    def _summary(self, name: str, args: dict[str, Any]) -> str:
        if name == "reminders_add":
            return f"создать напоминание «{args['text']}» на {args['due_at']}"
        if name == "reminders_done":
            return f"отметить напоминание #{args['id']} выполненным"
        if name == "reminders_cancel":
            return f"отменить напоминание #{args['id']}"
        if name == "reminders_snooze":
            return f"отложить напоминание #{args['id']} на {args['minutes']} мин"
        if name == "jobs_run":
            return f"запустить job «{args['job_id']}»"
        if name == "config_propose":
            diff = args.get("diff") or ""
            return f"изменить {args['filename']}:\n{diff}" if diff else f"изменить {args['filename']}"
        return name

    def _request_confirmation(
        self, name: str, args: dict[str, Any], *, origin: str, actor_id: str,
        chat_id: int, user_id: int | None, now: datetime,
    ) -> tuple[int, str]:
        policy = self._loader.snapshot.policy
        expires = now + parse_duration(policy.defaults.confirmation_timeout)
        stored_user = user_id if user_id is not None else chat_id
        summary = self._summary(name, args)
        payload: dict[str, Any] = {
            "tool": name,
            "arguments": args,
            "origin": origin,
            "actor_id": actor_id,
            "chat_id": chat_id,
            "user_id": stored_user,
            "summary": summary,
        }
        confirmation_id = self._confirmations.create(
            kind=LLM_CONFIRM_KIND,
            def_type="llm",
            def_id=args.get("filename") if name == "config_propose" else name,
            payload=payload,
            channel="telegram",
            user_id=int(stored_user),
            created_at=now,
            expires_at=expires,
        )
        self._audit_tool(name, args, actor_id, "confirmation_requested", f"confirmation {confirmation_id}")
        if self._on_confirmation_needed is not None:
            try:
                self._on_confirmation_needed(confirmation_id, summary, chat_id)
            except Exception:
                log.exception("llm: the confirmation message could not be queued")
        return confirmation_id, summary

    def confirm_decision(
        self, confirmation_id: int, decision: str, *, user_id: int, chat_id: int, now: datetime | None = None,
    ) -> tuple[str, bool, Callable[[], Awaitable[None]] | None]:
        """Apply a Telegram button press; returns (reply, wake executor, post-commit task)."""
        moment = self._now() if now is None else now
        confirmation = self._confirmations.get(confirmation_id)
        if confirmation is None or confirmation.kind != LLM_CONFIRM_KIND:
            return "Ошибка: подтверждение не найдено.", False, None
        payload = confirmation.payload if isinstance(confirmation.payload, dict) else {}
        tool = str(payload.get("tool") or "unknown")
        actor_id = str(payload.get("actor_id") or "user")

        def deny(detail: str, reply: str) -> tuple[str, bool, None]:
            if self._confirmations.claim(confirmation_id, DENIED, now=moment):
                self._audit_tool(tool, payload.get("arguments") or {}, actor_id, "denied", detail)
            return reply, False, None

        if payload.get("user_id") is not None and int(payload["user_id"]) != user_id:
            self._audit_tool(tool, payload.get("arguments") or {}, actor_id, "denied", "not_requester")
            return "Ошибка: это подтверждение создано другим пользователем.", False, None
        if payload.get("chat_id") is not None and payload["chat_id"] != chat_id:
            self._audit_tool(tool, payload.get("arguments") or {}, actor_id, "denied", "chat_mismatch")
            return "Ошибка: это подтверждение создано в другом чате.", False, None
        if confirmation.status != "pending":
            if confirmation.status == APPROVED and confirmation.resolved_at is None:
                return "Ошибка: подтверждение уже выполняется.", False, None
            if confirmation.status == "expired":
                return "Ошибка: подтверждение истекло.", False, None
            return "Ошибка: подтверждение уже обработано.", False, None
        if moment >= confirmation.expires_at:
            if self._confirmations.mark_expired(confirmation_id, now=moment):
                self._audit_tool(tool, payload.get("arguments") or {}, actor_id, "expired", "expired")
            return "Ошибка: подтверждение истекло.", False, None
        if decision == "deny":
            return deny("denied_by_user", "❌ Отменено.")
        if decision != "approve":
            return "Ошибка: не понял кнопку.", False, None

        stored_args = payload.get("arguments") or {}
        try:
            normalized = self._validate(tool, stored_args, moment)
        except _ToolError as exc:
            return deny(redact_text(str(exc))[:200], f"Ошибка: {exc}.")
        if tool == "config_propose" and (
            stored_args.get("base_hash") != normalized["base_hash"]
            or stored_args.get("diff") != normalized["diff"]
        ):
            # Legacy confirmations without a fingerprint also fail closed.
            return deny("config_changed", "Ошибка: конфигурация изменилась или подтверждение устарело. "
                        "Создайте новое предложение.")
        if not self._confirmations.claim(confirmation_id, APPROVED, now=moment):
            return "Ошибка: подтверждение уже обработано или истекло.", False, None

        if tool == "config_propose":
            return ("▶️ Применяю изменение конфигурации…", True,
                    self._config_apply_post(confirmation_id, tool, normalized, actor_id, chat_id, moment))

        try:
            result = self._execute_mutating(tool, normalized, actor_id=str(user_id),
                                            confirmation_id=confirmation_id)
        except _ToolError as exc:
            self._confirmations.reject_approved(confirmation_id, now=self._now())
            self._audit_tool(tool, normalized, actor_id, "error", redact_text(str(exc))[:200])
            return f"Ошибка: {exc}.", False, None
        except Exception as exc:
            log.exception("llm: confirmed tool %s failed", tool)
            self._confirmations.reject_approved(confirmation_id, now=self._now())
            self._audit_tool(tool, normalized, actor_id, "error", f"{type(exc).__name__}")
            return "Ошибка: действие не выполнено.", False, None

        self._audit_tool(tool, normalized, actor_id, "ok", f"confirmation {confirmation_id}")
        if tool == "jobs_run":
            # The executor finishes the confirmation when the run finishes (params carry its id).
            post = self._job_summary_post(result["run_id"], normalized["job_id"], chat_id)
            return f"▶️ Job «{normalized['job_id']}» запущен (run {result['run_id']}).", True, post
        self._confirmations.finish(confirmation_id, now=self._now())
        return f"✅ Выполнено: {self._result_text(tool, result)}", True, None

    @staticmethod
    def _result_text(tool: str, result: dict[str, Any]) -> str:
        if tool == "reminders_add":
            return f"напоминание #{result.get('id')} создано на {result.get('due_at')}"
        if tool == "jobs_run":
            return f"job запущен (run {result.get('run_id')})"
        if "id" in result:
            return f"напоминание #{result['id']}: {result.get('status')}"
        return "готово"

    def _config_apply_post(
        self, confirmation_id: int, tool: str, args: dict[str, Any], actor_id: str, chat_id: int, moment: datetime,
    ) -> Callable[[], Awaitable[None]]:
        async def post() -> None:
            error: str | None = None
            try:
                if self._apply_document is None:
                    raise LlmError("применение конфигурации недоступно в этом демоне")
                # The post-commit task can start after another request has changed
                # the configuration. Check again immediately before the synchronous write.
                if _documents_hash(self._config_documents()) != args["base_hash"]:
                    raise ConfigError(["конфигурация изменилась; создайте новое предложение"])
                self._apply_document(args["filename"], args["document"])
            except ConfigError as exc:
                error = "; ".join(exc.errors)
            except Exception as exc:
                log.exception("llm: applying %s failed", args["filename"])
                error = redact_text(f"{type(exc).__name__}: {exc}")[:300]
            now = self._now()
            with self._db.transaction():
                if error is not None:
                    self._confirmations.reject_approved(confirmation_id, now=now)
                    self._audit_tool(tool, args, actor_id, "error", error[:200])
                    text = f"❌ Изменение {args['filename']} не применено: {error}"
                else:
                    self._confirmations.finish(confirmation_id, now=now)
                    self._audit_tool(tool, args, actor_id, "ok", f"confirmation {confirmation_id}")
                    text = f"✅ {args['filename']} обновлён, конфигурация перезагружена."
                self._notify_chat(chat_id, text, now)
            self._on_outbox()

        _ = moment
        return post

    def _job_summary_post(
        self, run_id: str, job_id: str, chat_id: int,
    ) -> Callable[[], Awaitable[None]]:
        async def post() -> None:
            if self._jobs is None:
                return
            try:
                timeout = self._jobs.run_timeout_seconds(job_id)
            except Exception:
                timeout = 600.0
            run = await self._jobs.wait_run(run_id, timeout=timeout)
            if run is None:
                text = f"❌ Job «{job_id}»: запуск {run_id} не найден."
            elif run.status == "succeeded":
                text = f"✅ Job «{job_id}» выполнен (run {run_id})."
            elif run.status in ("queued", "running"):
                text = f"⏳ Job «{job_id}» всё ещё выполняется (run {run_id})."
            else:
                text = f"❌ Job «{job_id}» завершился: {run.status}" + (
                    f" ({run.error})" if run.error else "") + f" (run {run_id})."
            with self._db.transaction():
                self._notify_chat(chat_id, text, self._now())
            self._on_outbox()

        return post

    def _notify_chat(self, chat_id: int | None, text: str, now: datetime) -> None:
        if self._outbox is not None and chat_id is not None:
            self._outbox.enqueue(channel="telegram", payload={"text": text[:4096], "chat_id": chat_id}, now=now)

    # --- expiry / startup recovery ---------------------------------------------------

    def expire_overdue(self, now: datetime) -> int:
        expired = 0
        for confirmation in self._confirmations.overdue_pending(now=now, kinds=(LLM_CONFIRM_KIND,)):
            if self._confirmations.mark_expired(confirmation.id, now=now):
                payload = confirmation.payload if isinstance(confirmation.payload, dict) else {}
                self._audit_tool(str(payload.get("tool") or "unknown"),
                                 payload.get("arguments") or {}, str(payload.get("actor_id") or "user"),
                                 "expired", "expired")
                expired += 1
        return expired

    def recover(self, now: datetime) -> dict[str, int]:
        """Startup reconciliation: overdue pending expire; approved-but-unfinished are interrupted."""
        expired = self.expire_overdue(now)
        interrupted = 0
        for confirmation in self._confirmations.unfinished_approved(kinds=(LLM_CONFIRM_KIND,)):
            if not self._confirmations.mark_interrupted(confirmation.id, now=now):
                continue
            payload = confirmation.payload if isinstance(confirmation.payload, dict) else {}
            self._audit_tool(str(payload.get("tool") or "unknown"), payload.get("arguments") or {},
                             str(payload.get("actor_id") or "user"), "expired", "interrupted")
            chat_id = payload.get("chat_id")
            if isinstance(chat_id, int):
                self._notify_chat(chat_id,
                                  f"⌛ Подтверждение #{confirmation.id}: исполнение прервано рестартом, "
                                  "результат неизвестен.", now)
            interrupted += 1
        return {"expired": expired, "interrupted": interrupted}

    # --- direct config proposals (control API) -----------------------------------------

    async def propose_config(
        self, target: str, document: Any, *, origin: str = "cli", actor_id: str = "user",
        chat_id: int | None = None, user_id: int | None = None,
    ) -> ConfigProposal:
        """Validate a proposed document and ask Telegram to confirm it; nothing is written yet."""
        if not self.is_enabled():
            raise LlmUnavailableError("LLM выключен в policy.yaml (llm.enabled: false)")
        now = self._now()
        try:
            args = self._validated_proposal(target, document)
        except _ToolError as exc:
            raise LlmError(str(exc)) from None
        if chat_id is None:
            raise LlmConfirmationUnavailable(
                "предложение изменения конфигурации требует подтверждения в Telegram: "
                "укажите chat_id или предложите его из Telegram")
        confirmation_id, _summary = self._request_confirmation(
            "config_propose", args, origin=origin, actor_id=actor_id, chat_id=chat_id, user_id=user_id, now=now)
        return ConfigProposal(confirmation_id=confirmation_id, filename=args["filename"],
                              diff=args["diff"], document=args["document"])

    # --- audit ---------------------------------------------------------------------------

    def _audit_tool(
        self, name: str, args: dict[str, Any], actor_id: str, result: str, detail: str | None = None,
    ) -> None:
        if self._audit is None:
            return
        target = self._target_for(name, args)
        self._audit.write(
            actor="llm", actor_id=str(actor_id), action=f"llm.tool.{name}", target=target,
            args=redact_details(args or {}), result=result,
            detail=None if detail is None else redact_text(str(detail))[:300])

    @staticmethod
    def _target_for(name: str, args: dict[str, Any]) -> str:
        if name.startswith("reminders_") and "id" in args:
            return str(args["id"])
        if name == "jobs_run":
            return str(args.get("job_id") or name)
        if name == "config_propose":
            return str(args.get("filename") or name)
        return name
