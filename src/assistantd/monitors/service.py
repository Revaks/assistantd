"""Monitor service (spec §4.3, §7, §12.1): scheduled checks, transactional state/events/alerts, reload."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from ..audit import AuditLogger, redact_text
from ..bus import Event, EventBus
from ..config.loader import ConfigSnapshot
from ..config.models import PolicyConfig
from ..config.monitors import MonitorConfig, effective_interval, effective_timeout
from ..scheduler import DueHandler
from ..store.db import Database
from ..store.events import EVENT_MONITOR_STATE, EventRepo
from ..store.meta import MetaRepo
from ..store.monitors import MonitorState, MonitorStateRepo
from ..store.outbox import OutboxRepo
from ..timeutil import format_utc
from . import checks as checks_module
from .checks import ERROR, CheckContext, CheckResult, CommandRunner, HttpGetter
from .state import UNKNOWN, advance_state

log = logging.getLogger(__name__)

MONITOR_TYPES_KEY = "monitor_types"
MAX_CONCURRENT_CHECKS = 8


class MonitorService(DueHandler):
    def __init__(
        self,
        *,
        db: Database,
        snapshot: ConfigSnapshot,
        outbox: OutboxRepo,
        audit: AuditLogger | None = None,
        meta: MetaRepo | None = None,
        check_func: Callable[[MonitorConfig, CheckContext], Awaitable[CheckResult] | CheckResult] | None = None,
        run_command: CommandRunner | None = None,
        http_get: HttpGetter | None = None,
        desktop_enabled: Callable[[], bool] = lambda: False,
        telegram_enabled: Callable[[], bool] = lambda: False,
        on_outbox: Callable[[], None] = lambda: None,
        bus: EventBus | None = None,
        max_concurrent: int = MAX_CONCURRENT_CHECKS,
    ) -> None:
        self._db = db
        self._outbox = outbox
        self._audit = audit
        self._meta = meta
        self._state_repo = MonitorStateRepo(db)
        self._events = EventRepo(db)
        self._check_func = check_func
        self._run_command = run_command if run_command is not None else checks_module.run_command
        self._http_get = http_get if http_get is not None else checks_module.http_get
        self._desktop_enabled = desktop_enabled
        self._telegram_enabled = telegram_enabled
        self._on_outbox = on_outbox
        self._bus = bus
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._policy, self._config = _from_snapshot(snapshot)
        self._due: dict[str, datetime] = {}

    # --- configuration -------------------------------------------------------

    def prepare(self, now: datetime) -> None:
        """Startup reconciliation: clean stale state, record types and make every monitor due now."""
        with self._db.transaction():
            prior_types = self._read_types()
            for state in self._state_repo.all_states():
                monitor_id = state.monitor_id
                monitor = self._config.get(monitor_id)
                if monitor is None:
                    self._state_repo.delete(monitor_id)
                    self._audit_monitor("monitor.removed", monitor_id, "removed")
                elif monitor_id in prior_types and prior_types[monitor_id] != monitor.type:
                    self._state_repo.delete(monitor_id)
                    self._audit_monitor(
                        "monitor.reset", monitor_id, f"type changed: {prior_types[monitor_id]} -> {monitor.type}")
            self._write_types()
        self._due = {monitor_id: now for monitor_id in self._config}

    def reload(self, snapshot: ConfigSnapshot, now: datetime) -> None:
        """Apply a new configuration: keep same id+type state, reset new/type-changed, remove deleted."""
        new_policy, new_config = _from_snapshot(snapshot)
        old_config = self._config
        with self._db.transaction():
            for monitor_id in old_config:
                if monitor_id not in new_config:
                    self._state_repo.delete(monitor_id)
                    self._audit_monitor("monitor.removed", monitor_id, "removed")
            for monitor_id, monitor in new_config.items():
                old = old_config.get(monitor_id)
                if old is not None and old.type != monitor.type:
                    self._state_repo.delete(monitor_id)
                    self._audit_monitor("monitor.reset", monitor_id, f"type changed: {old.type} -> {monitor.type}")
                elif old is None and self._state_repo.get(monitor_id) is not None:
                    self._state_repo.delete(monitor_id)
                    self._audit_monitor("monitor.reset", monitor_id, "new monitor id")
            self._write_types(new_config)
        self._policy, self._config = new_policy, new_config
        new_due = {monitor_id: due for monitor_id, due in self._due.items() if monitor_id in new_config}
        for monitor_id, monitor in new_config.items():
            old = old_config.get(monitor_id)
            if old is None or old.type != monitor.type or monitor_id not in self._due:
                new_due[monitor_id] = now
        self._due = new_due

    def _read_types(self) -> dict[str, str]:
        if self._meta is None:
            return {}
        raw = self._meta.get(MONITOR_TYPES_KEY)
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        return {key: value for key, value in parsed.items() if isinstance(key, str) and isinstance(value, str)}

    def _write_types(self, config: dict[str, MonitorConfig] | None = None) -> None:
        if self._meta is None:
            return
        monitors = self._config if config is None else config
        self._meta.set(
            MONITOR_TYPES_KEY,
            json.dumps({monitor_id: monitor.type for monitor_id, monitor in monitors.items()}, sort_keys=True))

    def _audit_monitor(self, action: str, monitor_id: str, detail: str) -> None:
        if self._audit is not None:
            self._audit.write(actor="system", action=action, target=monitor_id, result="ok", detail=detail)

    # --- scheduling ----------------------------------------------------------

    def next_due(self) -> datetime | None:
        if not self._config:
            return None
        dues = [self._due[monitor_id] for monitor_id in self._config if monitor_id in self._due]
        return min(dues) if dues else None

    async def fire_due(self, now: datetime) -> None:
        due = [
            monitor for monitor_id, monitor in self._config.items()
            if monitor_id in self._due and self._due[monitor_id] <= now
        ]
        if not due:
            return
        for monitor in due:
            self._due[monitor.id] = now + timedelta(seconds=effective_interval(monitor, self._policy))
        results = await asyncio.gather(*(self._run(monitor, now) for monitor in due), return_exceptions=True)
        posted = False
        for monitor, outcome in zip(due, results):
            if isinstance(outcome, BaseException):
                if isinstance(outcome, asyncio.CancelledError):
                    raise outcome
                log.error("assistantd: monitor %s failed unexpectedly: %s", monitor.id, type(outcome).__name__)
                continue
            current = self._config.get(monitor.id)
            if current is None or current != monitor:
                continue                                # removed or changed while the check was in flight
            if await self._apply(monitor, outcome, now):
                posted = True
        if posted:
            self._on_outbox()

    async def _run(self, monitor: MonitorConfig, now: datetime) -> CheckResult:
        timeout = effective_timeout(monitor, self._policy)
        context = CheckContext(
            now=now, policy=self._policy, timeout=timeout,
            run_command=self._run_command, http_get=self._http_get)
        checker = self._check_func if self._check_func is not None else checks_module.run_check
        async with self._semaphore:
            try:
                outcome = await asyncio.wait_for(self._invoke(checker, monitor, context), timeout=timeout)
            except TimeoutError:
                return CheckResult(ERROR, None, f"таймаут проверки ({timeout:g} с)", {"timeout": timeout})
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                text = redact_text(f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__)
                return CheckResult(ERROR, None, text, {"error": text})
        if not isinstance(outcome, CheckResult):
            text = "проверка вернула неожиданный результат"
            return CheckResult(ERROR, None, text, {"error": text})
        return outcome

    async def _invoke(
        self, checker: Callable[[MonitorConfig, CheckContext], Awaitable[CheckResult] | CheckResult],
        monitor: MonitorConfig, context: CheckContext,
    ) -> CheckResult:
        outcome = checker(monitor, context)
        if inspect.isawaitable(outcome):
            return await outcome
        return outcome

    async def _apply(self, monitor: MonitorConfig, result: CheckResult, now: datetime) -> bool:
        channels: list[str] = []
        if self._desktop_enabled():
            channels.append("desktop")
        if self._telegram_enabled():
            channels.append("telegram")
        event_id: int | None = None
        event_payload: dict[str, Any] | None = None
        posted = False
        with self._db.transaction():
            state = self._state_repo.get(monitor.id)
            transition = advance_state(monitor, self._policy, state, result, now, channels=channels)
            self._state_repo.upsert(transition.state)
            if transition.event is not None:
                event_payload = transition.event
                event_id = self._events.append(event_type=EVENT_MONITOR_STATE, payload=event_payload, ts=now)
            if transition.alert is not None:
                for channel in channels:
                    if channel == "desktop":
                        self._outbox.enqueue(
                            channel="desktop", now=now,
                            payload={"text": transition.alert.text, "severity": transition.alert.severity})
                    elif channel == "telegram":
                        self._outbox.enqueue(
                            channel="telegram", now=now, payload={"text": transition.alert.text})
                posted = True
        if event_id is not None and self._bus is not None and event_payload is not None:
            await self._bus.publish(Event(id=event_id, type=EVENT_MONITOR_STATE, ts=now, payload=event_payload))
        return posted

    # --- views ---------------------------------------------------------------

    def views(self) -> list[dict[str, Any]]:
        states = {state.monitor_id: state for state in self._state_repo.all_states()}
        return [self._view(monitor, states.get(monitor.id)) for monitor in self._config.values()]

    def get_view(self, monitor_id: str) -> dict[str, Any] | None:
        monitor = self._config.get(monitor_id)
        if monitor is None:
            return None
        return self._view(monitor, self._state_repo.get(monitor_id))

    def _view(self, monitor: MonitorConfig, state: MonitorState | None) -> dict[str, Any]:
        data = monitor.model_dump(mode="json")
        data["interval"] = monitor.interval if monitor.interval is not None else self._policy.defaults.monitor_interval
        data["timeout"] = monitor.timeout if monitor.timeout is not None else self._policy.defaults.monitor_timeout
        data["repeat_every"] = (
            monitor.repeat_every if monitor.repeat_every is not None else self._policy.defaults.monitor_repeat_every)
        data.update({
            "status": state.status if state is not None else UNKNOWN,
            "since": _stamp(state.since if state is not None else None),
            "value": state.value if state is not None else None,
            "details": dict(state.details or {}) if state is not None else {},
            "last_checked_at": _stamp(state.last_checked_at if state is not None else None),
            "last_error": state.last_error if state is not None else None,
            "consecutive_errors": state.consecutive_errors if state is not None else 0,
            "pending_status": state.pending_status if state is not None else None,
            "pending_since": _stamp(state.pending_since if state is not None else None),
            "last_notified_level": state.last_notified_level if state is not None else None,
            "last_notified_at": _stamp(state.last_notified_at if state is not None else None),
        })
        return data


def _from_snapshot(snapshot: ConfigSnapshot) -> tuple[PolicyConfig, dict[str, MonitorConfig]]:
    return snapshot.policy, {monitor.id: monitor for monitor in snapshot.monitors}


def _stamp(value: datetime | None) -> str | None:
    return None if value is None else format_utc(value)
