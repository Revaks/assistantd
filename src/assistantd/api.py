"""RPC API methods (spec §10.1): reminders, monitors, rules, runs, audit, status, reload, doctor.

Every method maps what the services raise onto the codes of `rpc`: a caller learns what
went wrong with its request, and never anything about the inside of the daemon.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .audit import AuditLogger, redact_text
from .config.loader import ConfigError, ConfigLoader, ConfigSnapshot
from .config.models import PolicyConfig
from .jobs.service import JobDisabledError, JobNotFoundError, JobOverlapError, JobService
from .llm.service import LlmConfirmationUnavailable, LlmError, LlmUnavailableError
from .monitors.service import MonitorService
from .rules.engine import RuleEngine
from .reminders import InvalidReminderStateError, Reminder, ReminderNotFoundError, ReminderService
from .rpc import APP_ERR_CONFIG, APP_ERR_INVALID_STATE, APP_ERR_NOT_FOUND, JSONRPC_INVALID_PARAMS, RpcDispatcher, RpcError
from .store.db import Database
from .store.outbox import OutboxMessage, OutboxRepo
from .timeutil import format_utc, parse_reminder_due, utc_now


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class _AddParams(_Params):
    text: str
    at: str | None = None
    in_: str | None = Field(default=None, alias="in")

    @model_validator(mode="after")
    def _one_way_to_say_when(self) -> "_AddParams":
        if (self.at is None) == (self.in_ is None):
            raise ValueError("exactly one of 'at' or 'in' is needed")
        return self


class _ListParams(_Params):
    status: Literal["pending", "notified", "done", "cancelled"] | None = None


class _IdParams(_Params):
    id: int = Field(strict=True, gt=0)


class _MonitorIdParams(_Params):
    id: str = Field(min_length=1)


class _RuleIdParams(_Params):
    id: str = Field(min_length=1)


class _RunsListParams(_Params):
    limit: int = Field(default=50, strict=True, ge=1, le=500)
    def_type: Literal["rule", "job"] | None = None
    def_id: str | None = Field(default=None, min_length=1)


class _RunGetParams(_Params):
    id: str = Field(min_length=1)


class _AuditTailParams(_Params):
    limit: int = Field(default=50, strict=True, ge=1, le=500)


class _SnoozeParams(_IdParams):
    # The range (1..10080) is the repository's to name: one rule, one message with the bounds.
    minutes: int = Field(strict=True)


class _OutboxListParams(_Params):
    status: Literal["pending", "sent", "dead", "all"] | None = None
    limit: int = Field(default=50, strict=True, ge=1, le=500)


class _OutboxIdParams(_Params):
    id: int = Field(strict=True, gt=0)


class _AuditListParams(_Params):
    limit: int = Field(default=50, strict=True, ge=1, le=500)
    action: str | None = Field(default=None, max_length=128)
    actor: str | None = Field(default=None, max_length=64)
    search: str | None = Field(default=None, max_length=200)
    reminder_id: int | None = Field(default=None, strict=True, gt=0)


class _ConfigApplyParams(_Params):
    policy: dict[str, Any]


class _FaultParams(_Params):
    channel: Literal["desktop", "telegram"]
    enabled: bool


class _SimulateParams(_Params):
    kind: Literal["missed_reminders", "clock_jump"]
    count: int = Field(default=2, strict=True, ge=1, le=5)
    seconds: int = Field(default=660, strict=True, ge=0, le=86400)


class _AlertParams(_Params):
    text: str = Field(min_length=1, max_length=4096)
    severity: Literal["info", "warning", "critical"] = "info"


class _LlmAskParams(_Params):
    text: str = Field(min_length=1, max_length=4000)
    chat_id: int | None = Field(default=None, strict=True)


class _LlmProposeParams(_Params):
    target: Literal["policy", "monitors", "rules", "jobs"]
    document: dict[str, Any] | str
    chat_id: int | None = Field(default=None, strict=True)


def _shown_outbox(message: OutboxMessage) -> dict[str, Any]:
    return {
        "id": message.id,
        "channel": message.channel,
        "payload": message.payload,
        "dedup_key": message.dedup_key,
        "status": message.status,
        "attempts": message.attempts,
        "next_attempt_at": format_utc(message.next_attempt_at),
        "last_error": message.last_error,
        "created_at": format_utc(message.created_at),
        "sent_at": None if message.sent_at is None else format_utc(message.sent_at),
    }


def _shown(reminder: Reminder) -> dict[str, Any]:
    return {
        "id": reminder.id,
        "text": reminder.text,
        "due_at": format_utc(reminder.due_at),
        "status": reminder.status,
        "created_by": reminder.created_by,
        "misfire": reminder.misfire,
        "snooze_count": reminder.snooze_count,
    }


def _count(db: Database, sql: str) -> int:
    return db.conn.execute(sql).fetchone()[0]


def _uptime(seconds: int) -> str:
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days} д {hours} ч"
    if hours:
        return f"{hours} ч {minutes} мин"
    if minutes:
        return f"{minutes} мин {seconds} с"
    return f"{seconds} с"


class Api:
    def __init__(
        self,
        *,
        version: str,
        started_at: datetime,
        loader: ConfigLoader,
        db: Database,
        reminders: ReminderService,
        outbox: OutboxRepo,
        audit: AuditLogger,
        status_extra: Callable[[], dict[str, Any]] = lambda: {},
        reload_config: Callable[[], Awaitable[ConfigSnapshot]] | None = None,
        doctor_checks: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
        monitors: MonitorService | None = None,
        rules: RuleEngine | None = None,
        jobs: JobService | None = None,
        llm: Any | None = None,
        apply_policy: Callable[[dict[str, Any]], Awaitable[ConfigSnapshot]] | None = None,
        on_outbox: Callable[[], None] = lambda: None,
        paths_provider: Callable[[], dict[str, Any]] = dict,
        faults_provider: Callable[[], dict[str, bool]] = dict,
        set_fault: Callable[[str, bool], dict[str, bool]] | None = None,
        housekeeping_run: Callable[[], dict[str, int]] | None = None,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._version = version
        self._started_at = started_at
        self._loader = loader
        self._db = db
        self._reminders = reminders
        self._outbox = outbox
        self._audit = audit
        self._status_extra = status_extra
        self._reload_config = reload_config
        self._doctor_checks = doctor_checks
        self._monitors = monitors
        self._rules = rules
        self._jobs = jobs
        self._llm = llm
        self._apply_policy = apply_policy
        self._on_outbox = on_outbox
        self._paths_provider = paths_provider
        self._faults_provider = faults_provider
        self._set_fault = set_fault
        self._housekeeping_run = housekeeping_run
        self._dispatcher: RpcDispatcher | None = None
        self._now = now

    def register(self, dispatcher: RpcDispatcher) -> None:
        self._dispatcher = dispatcher
        for method, handler in (
            ("system.status", self._status),
            ("reminders.add", self._add),
            ("reminders.list", lambda p: self._list(_ListParams.model_validate(p))),
            ("reminders.done", lambda p: self._change("done", p)),
            ("reminders.snooze", lambda p: self._change("snooze", p)),
            ("reminders.cancel", lambda p: self._change("cancel", p)),
            ("monitors.list", self._monitors_list),
            ("monitors.get", self._monitors_get),
            ("rules.list", self._rules_list),
            ("rules.enable", lambda p: self._rule_toggle("enable", p)),
            ("rules.disable", lambda p: self._rule_toggle("disable", p)),
            ("runs.list", self._runs_list),
            ("runs.get", self._runs_get),
            ("jobs.list", self._jobs_list),
            ("jobs.get", self._jobs_get),
            ("jobs.run", self._jobs_run),
            ("outbox.list", self._outbox_list),
            ("outbox.retry", self._outbox_retry),
            ("audit.tail", self._audit_tail),
            ("audit.list", self._audit_list),
            ("config.get", self._config_get),
            ("config.apply", self._config_apply),
            ("config.reload", self._reload),
            ("doctor", self._doctor),
            ("housekeeping.run", self._housekeeping),
            ("system.fault", self._system_fault),
            ("system.simulate", self._system_simulate),
            ("system.alert", self._system_alert),
            ("system.methods", self._system_methods),
            ("system.paths", self._system_paths),
            ("system.api_token", self._system_api_token),
            ("llm.status", self._llm_status),
            ("llm.ask", self._llm_ask),
            ("llm.propose_config", self._llm_propose_config),
        ):
            dispatcher.register(method, handler)

    def _status(self, params: dict) -> dict[str, Any]:
        _Params.model_validate(params)                  # every method refuses what it does not understand
        return self.status()

    def status(self) -> dict[str, Any]:
        """What the daemon knows about itself right now; `status_extra` adds the channels."""
        reminders = self._reminders.count_by_status()
        return {
            "version": self._version,
            "uptime_seconds": int((self._now() - self._started_at).total_seconds()),
            "config_hash": self._loader.snapshot.config_hash,
            "counts": {
                "pending_reminders": reminders["pending"],
                "notified_reminders": reminders["notified"],
                "outbox_pending": self._outbox.count_pending(),
                "queued_runs": _count(self._db, "SELECT COUNT(*) FROM runs WHERE status = 'queued'"),
                "active_alerts": _count(
                    self._db, "SELECT COUNT(*) FROM monitor_state WHERE status IN ('warn', 'crit', 'unknown')"),
            },
            **self._status_extra(),
        }

    def status_summary(self) -> str:
        """The same for a person: what `/status` answers in Telegram."""
        status = self.status()
        counts = status["counts"]
        channels = ", ".join(
            f"{name} {'✓' if enabled else '✗'}" for name, enabled in status.get("channels", {}).items())
        lines = [
            f"assistantd {status['version']}, работает {_uptime(status['uptime_seconds'])}",
            f"Напоминания: {counts['pending_reminders']} предстоящих, {counts['notified_reminders']} ждут реакции",
            f"На отправку: {counts['outbox_pending']}; в очереди запусков: {counts['queued_runs']}; "
            f"активных алертов: {counts['active_alerts']}",
        ]
        if channels:
            lines.append(f"Каналы: {channels}")
        return "\n".join(lines)

    def _add(self, params: dict) -> dict[str, Any]:
        p = _AddParams.model_validate(params)
        try:
            due = parse_reminder_due(at=p.at, in_=p.in_, now=self._now())
        except ValueError as exc:
            raise RpcError(JSONRPC_INVALID_PARAMS, f"{'in' if p.in_ is not None else 'at'}: {exc}") from None
        try:
            reminder = self._reminders.create(text=p.text, due_at=due, created_by="user")
        except ValueError as exc:
            raise RpcError(JSONRPC_INVALID_PARAMS, f"text: {exc}") from None
        return _shown(reminder)

    def _list(self, p: _ListParams) -> list[dict[str, Any]]:
        return [_shown(reminder) for reminder in self._reminders.list(p.status)]

    def _change(self, action: str, params: dict) -> dict[str, Any]:
        """Finish a reminder, snooze it or cancel it; `action` is one of the three names above."""
        p = (_SnoozeParams if action == "snooze" else _IdParams).model_validate(params)
        change = getattr(self._reminders, action)
        try:
            if action == "snooze":
                change(p.id, p.minutes, actor_id="user")
            else:
                change(p.id, actor_id="user")
        except ReminderNotFoundError as exc:
            raise RpcError(APP_ERR_NOT_FOUND, str(exc)) from None
        except InvalidReminderStateError as exc:
            raise RpcError(APP_ERR_INVALID_STATE, str(exc)) from None
        except ValueError as exc:
            raise RpcError(JSONRPC_INVALID_PARAMS, str(exc)) from None
        return {"ok": True}

    def _monitors_list(self, params: dict) -> list[dict[str, Any]]:
        _Params.model_validate(params)
        return [] if self._monitors is None else self._monitors.views()

    def _monitors_get(self, params: dict) -> dict[str, Any]:
        p = _MonitorIdParams.model_validate(params)
        view = None if self._monitors is None else self._monitors.get_view(p.id)
        if view is None:
            raise RpcError(APP_ERR_NOT_FOUND, f"monitor {p.id} does not exist")
        return view

    def _rules_list(self, params: dict) -> list[dict[str, Any]]:
        _Params.model_validate(params)
        return [] if self._rules is None else self._rules.list_rules()

    def _rule_toggle(self, action: str, params: dict) -> dict[str, Any]:
        p = _RuleIdParams.model_validate(params)
        if self._rules is None:
            raise RpcError(APP_ERR_NOT_FOUND, f"rule {p.id} does not exist")
        if action == "enable":
            view = self._rules.rule_view(p.id)
            if view is not None and not view.get("enabled", True):
                raise RpcError(APP_ERR_INVALID_STATE, f"rule {p.id} is disabled in configuration")
        change = self._rules.enable_rule if action == "enable" else self._rules.disable_rule
        if not change(p.id, actor="user", actor_id="user"):
            raise RpcError(APP_ERR_NOT_FOUND, f"rule {p.id} does not exist")
        return {"ok": True}

    def _runs_list(self, params: dict) -> list[dict[str, Any]]:
        p = _RunsListParams.model_validate(params)
        if self._rules is None:
            return []
        return self._rules.list_runs(limit=p.limit, def_type=p.def_type, def_id=p.def_id)

    def _runs_get(self, params: dict) -> dict[str, Any]:
        p = _RunGetParams.model_validate(params)
        run = None if self._rules is None else self._rules.get_run(p.id)
        if run is None:
            raise RpcError(APP_ERR_NOT_FOUND, f"run {p.id} does not exist")
        return run

    def _audit_tail(self, params: dict) -> list[dict[str, Any]]:
        p = _AuditTailParams.model_validate(params)
        return self._audit.tail(p.limit)

    async def _reload(self, params: dict) -> dict[str, Any]:
        """Reload the configuration the way the daemon wants it done, and leave a row about it."""
        _Params.model_validate(params)
        try:
            snapshot = (await self._reload_config() if self._reload_config is not None
                        else self._loader.reload())
        except ConfigError as exc:
            self._audit.write(actor="user", action="config.reload", result="error", detail="; ".join(exc.errors))
            raise RpcError(APP_ERR_CONFIG, "; ".join(exc.errors)) from None
        self._audit.write(actor="user", action="config.reload", result="ok", detail=snapshot.config_hash)
        return {"reloaded": True, "config_hash": snapshot.config_hash}

    async def _doctor(self, params: dict) -> dict[str, Any]:
        _Params.model_validate(params)
        checks = await self._doctor_checks() if self._doctor_checks is not None else []
        return {"checks": checks}

    # --- jobs (stage 4) --------------------------------------------------------

    def _jobs_list(self, params: dict) -> list[dict[str, Any]]:
        _Params.model_validate(params)
        return [] if self._jobs is None else self._jobs.views()

    def _jobs_get(self, params: dict) -> dict[str, Any]:
        p = _RuleIdParams.model_validate(params)
        view = None if self._jobs is None else self._jobs.get_view(p.id)
        if view is None:
            raise RpcError(APP_ERR_NOT_FOUND, f"job {p.id} does not exist")
        return view

    def _jobs_run(self, params: dict) -> dict[str, Any]:
        p = _RuleIdParams.model_validate(params)
        if self._jobs is None:
            raise RpcError(APP_ERR_NOT_FOUND, f"job {p.id} does not exist")
        try:
            run_id = self._jobs.run_manually(p.id, actor="user", actor_id="user")
        except JobNotFoundError as exc:
            raise RpcError(APP_ERR_NOT_FOUND, str(exc)) from None
        except (JobDisabledError, JobOverlapError) as exc:
            raise RpcError(APP_ERR_INVALID_STATE, str(exc)) from None
        return {"ok": True, "job_id": p.id, "run_id": run_id}

    # --- outbox and audit (the panel's «Исходящие» / «Журнал») ------------------

    def _outbox_list(self, params: dict) -> list[dict[str, Any]]:
        p = _OutboxListParams.model_validate(params)
        status = None if p.status in (None, "all") else p.status
        return [_shown_outbox(message) for message in self._outbox.list(status=status, limit=p.limit)]

    def _outbox_retry(self, params: dict) -> dict[str, Any]:
        p = _OutboxIdParams.model_validate(params)
        with self._db.transaction():
            message = self._outbox.retry(p.id, now=self._now())
            if message is None:
                if self._outbox.get(p.id) is None:
                    raise RpcError(APP_ERR_NOT_FOUND, f"outbox message {p.id} does not exist")
                raise RpcError(APP_ERR_INVALID_STATE, "сообщение уже доставлено")
            self._audit.write(actor="user", actor_id="user", action="outbox.retry_manual",
                              target=str(p.id), result="ok", detail=f"status={message.status}")
        self._on_outbox()
        return _shown_outbox(message)

    def _audit_list(self, params: dict) -> list[dict[str, Any]]:
        p = _AuditListParams.model_validate(params)
        rows = self._audit.list(limit=p.limit, action=p.action, actor=p.actor, search=p.search)
        if p.reminder_id is not None:
            rows = [row for row in rows
                    if row["action"].startswith("reminders.") and row["target"] == str(p.reminder_id)]
        return rows

    # --- configuration for the panel editor -------------------------------------

    def _config_get(self, params: dict) -> dict[str, Any]:
        _Params.model_validate(params)
        snapshot = self._loader.snapshot
        return {
            "policy": snapshot.policy.model_dump(mode="json"),
            "hash": snapshot.config_hash,
            "config_hash": snapshot.config_hash,
            "error": None,
            "defaults": PolicyConfig().model_dump(mode="json"),
        }

    async def _config_apply(self, params: dict) -> dict[str, Any]:
        p = _ConfigApplyParams.model_validate(params)
        try:
            if self._apply_policy is not None:
                snapshot = await self._apply_policy(p.policy)
            else:
                snapshot = self._loader.apply_policy_document(p.policy)
        except ConfigError as exc:
            self._audit.write(actor="user", actor_id="user", action="config.apply", result="error",
                              detail="; ".join(exc.errors))
            raise RpcError(APP_ERR_CONFIG, "; ".join(exc.errors)) from None
        self._audit.write(actor="user", actor_id="user", action="config.apply", result="ok",
                          detail=snapshot.config_hash)
        return {
            "ok": True,
            "reloaded": True,
            "hash": snapshot.config_hash,
            "config_hash": snapshot.config_hash,
            "policy": snapshot.policy.model_dump(mode="json"),
        }

    # --- panel system methods -----------------------------------------------------

    def _housekeeping(self, params: dict) -> dict[str, int]:
        _Params.model_validate(params)
        if self._housekeeping_run is None:
            raise RpcError(APP_ERR_CONFIG, "housekeeping is not available in this daemon")
        result = self._housekeeping_run()
        self._audit.write(actor="user", actor_id="user", action="housekeeping.run", result="ok", args=result)
        return result

    def _system_fault(self, params: dict) -> dict[str, Any]:
        p = _FaultParams.model_validate(params)
        if self._set_fault is None:
            raise RpcError(APP_ERR_CONFIG, "fault injection is not available in this daemon")
        faults = self._set_fault(p.channel, p.enabled)
        self._audit.write(actor="user", actor_id="user", action="system.fault", target=p.channel,
                          result="ok", detail=f"enabled={p.enabled}")
        return {"channel": p.channel, "enabled": p.enabled, "faults": faults}

    async def _system_simulate(self, params: dict) -> dict[str, Any]:
        p = _SimulateParams.model_validate(params)
        if p.kind == "missed_reminders":
            created = await self._reminders.simulate_missed(p.count)
            self._audit.write(actor="user", actor_id="user", action="system.simulate", result="ok",
                              detail=f"missed_reminders: {','.join(str(item) for item in created)}")
            return {"created": created, "fired": len(created), "misfired": len(created)}
        moved = await self._reminders.simulate_clock_jump(p.seconds)
        self._audit.write(actor="user", actor_id="user", action="system.simulate", result="ok",
                          detail=f"clock_jump: moved={moved} seconds={p.seconds}")
        return {"moved": moved, "fired": moved, "misfired": moved}

    def _system_alert(self, params: dict) -> dict[str, Any]:
        p = _AlertParams.model_validate(params)
        snapshot = self._loader.snapshot
        now = self._now()
        queued = 0
        with self._db.transaction():
            if snapshot.policy.desktop.enabled:
                if self._outbox.enqueue(channel="desktop",
                                        payload={"text": p.text, "severity": p.severity},
                                        now=now) is not None:
                    queued += 1
            if snapshot.policy.telegram is not None and snapshot.telegram_token is not None:
                if self._outbox.enqueue(channel="telegram", payload={"text": p.text}, now=now) is not None:
                    queued += 1
            self._audit.write(actor="user", actor_id="user", action="system.alert", result="ok",
                              args={"severity": p.severity}, detail=redact_text(p.text)[:200])
        if queued:
            self._on_outbox()
        return {"queued": queued > 0, "count": queued}

    def _system_methods(self, params: dict) -> list[str]:
        _Params.model_validate(params)
        return [] if self._dispatcher is None else self._dispatcher.methods()

    def _system_paths(self, params: dict) -> dict[str, Any]:
        _Params.model_validate(params)
        return self._paths_provider()

    def _system_api_token(self, params: dict) -> dict[str, Any]:
        _Params.model_validate(params)
        snapshot = self._loader.snapshot
        if not snapshot.policy.network.http.enabled or not snapshot.api_token:
            raise RpcError(APP_ERR_CONFIG, "HTTP API is disabled or its token is not configured")
        # The disclosure itself is audited; the value never reaches the audit log or the journal.
        self._audit.write(actor="user", actor_id="user", action="system.api_token", result="ok",
                          detail="токен выдан клиенту (значение не пишется)")
        return {
            "token": snapshot.api_token,
            "source": snapshot.policy.network.http.token_file,
            "note": "хранится только в памяти вкладки; в БД и аудит значение не пишется",
        }

    # --- LLM (stage 5) -------------------------------------------------------------

    def _llm_status(self, params: dict) -> dict[str, Any]:
        _Params.model_validate(params)
        if self._llm is None:
            return {"enabled": False, "configured": False, "model": None, "base_url": None}
        return self._llm.status_info()

    async def _llm_ask(self, params: dict) -> dict[str, Any]:
        p = _LlmAskParams.model_validate(params)
        if self._llm is None:
            raise RpcError(APP_ERR_CONFIG, "LLM не настроен в демоне")
        try:
            result = await self._llm.ask(p.text, origin="cli", actor_id="user", chat_id=p.chat_id)
        except LlmUnavailableError as exc:
            raise RpcError(APP_ERR_CONFIG, str(exc)) from None
        except LlmError as exc:
            raise RpcError(APP_ERR_CONFIG, str(exc)) from None
        return {
            "ok": True,
            "answer": result.text,
            "tool_calls": result.tool_calls,
            "pending_confirmation_id": result.pending_confirmation_id,
            "declined_tools": result.declined,
        }

    async def _llm_propose_config(self, params: dict) -> dict[str, Any]:
        p = _LlmProposeParams.model_validate(params)
        if self._llm is None:
            raise RpcError(APP_ERR_CONFIG, "LLM не настроен в демоне")
        try:
            proposal = await self._llm.propose_config(
                p.target, p.document, origin="cli", actor_id="user", chat_id=p.chat_id)
        except LlmConfirmationUnavailable as exc:
            raise RpcError(APP_ERR_INVALID_STATE, str(exc)) from None
        except LlmError as exc:
            raise RpcError(APP_ERR_CONFIG, str(exc)) from None
        return {
            "ok": True,
            "confirmation_id": proposal.confirmation_id,
            "target": proposal.filename,
            "diff": proposal.diff,
            "requires_confirmation": True,
        }
