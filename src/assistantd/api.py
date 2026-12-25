"""RPC API methods (spec §10.1): reminders, monitors, rules, runs, audit, status, reload, doctor.

Every method maps what the services raise onto the codes of `rpc`: a caller learns what
went wrong with its request, and never anything about the inside of the daemon.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .audit import AuditLogger
from .config.loader import ConfigError, ConfigLoader, ConfigSnapshot
from .monitors.service import MonitorService
from .rules.engine import RuleEngine
from .reminders import InvalidReminderStateError, Reminder, ReminderNotFoundError, ReminderService
from .rpc import APP_ERR_CONFIG, APP_ERR_INVALID_STATE, APP_ERR_NOT_FOUND, JSONRPC_INVALID_PARAMS, RpcDispatcher, RpcError
from .store.db import Database
from .store.outbox import OutboxRepo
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
        self._now = now

    def register(self, dispatcher: RpcDispatcher) -> None:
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
            ("audit.tail", self._audit_tail),
            ("config.reload", self._reload),
            ("doctor", self._doctor),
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
