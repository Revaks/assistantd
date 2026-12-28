"""Rules engine (spec §8.1, §8.3): event matching, limits, dedup, modes, confirmations and audit."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from ..audit import AuditLogger
from ..bus import Event
from ..config.loader import ConfigSnapshot
from ..config.models import PolicyConfig
from ..config.rules import (
    RuleConfig,
    effective_rule_limits,
    effective_rule_timeout,
    rule_fingerprint,
    step_name,
)
from ..store.confirmations import APPROVED, DENIED, Confirmation, ConfirmationRepo
from ..store.db import Database
from ..store.definitions import DefinitionStateRepo
from ..store.outbox import OutboxRepo
from ..store.runs import RunRepo
from ..timeutil import format_utc, parse_duration, utc_now
from .matcher import rule_matches
from .templates import TemplateError, raw_step_args, render_step_args

log = logging.getLogger(__name__)

RULE_DEF_TYPE = "rule"
RULE_CONFIRM_KIND = "rule"
STEP_AUDIT_PREFIX = "rule."
BUTTON_APPROVE = "✅ Выполнить"
BUTTON_DENY = "❌ Отмена"


def _from_snapshot(snapshot: ConfigSnapshot) -> tuple[PolicyConfig, dict[str, RuleConfig]]:
    return snapshot.policy, {rule.id: rule for rule in snapshot.rules}


def _duration_label(seconds: float) -> str:
    return f"{seconds:g}s"


def _rule_fingerprint(rule: RuleConfig) -> str:
    """The definition the user saw in the confirmation message; a reload that changes it invalidates the button."""
    return rule_fingerprint(rule)


class RuleEngine:
    def __init__(
        self,
        *,
        db: Database,
        snapshot: ConfigSnapshot,
        outbox: OutboxRepo,
        audit: AuditLogger,
        confirmations: ConfirmationRepo | None = None,
        runs: RunRepo | None = None,
        definitions: DefinitionStateRepo | None = None,
        desktop_enabled: Callable[[], bool] = lambda: False,
        telegram_enabled: Callable[[], bool] = lambda: False,
        on_outbox: Callable[[], None] = lambda: None,
        on_run: Callable[[], None] = lambda: None,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._db = db
        self._outbox = outbox
        self._audit = audit
        self._confirmations = confirmations if confirmations is not None else ConfirmationRepo(db)
        self._runs = runs if runs is not None else RunRepo(db)
        self._definitions = definitions if definitions is not None else DefinitionStateRepo(db)
        self._desktop_enabled = desktop_enabled
        self._telegram_enabled = telegram_enabled
        self._on_outbox = on_outbox
        self._on_run = on_run
        self._now = now
        self._policy, self._config = _from_snapshot(snapshot)

    # --- configuration -------------------------------------------------------

    def reload(self, snapshot: ConfigSnapshot) -> None:
        """Take the new rules and policy; breaker state in definition_state is untouched."""
        self._policy, self._config = _from_snapshot(snapshot)

    # --- event handling ------------------------------------------------------

    def handle_event(self, event: Event) -> None:
        """EventBus subscriber: rules are checked in config order."""
        if event.type != "monitor.state_changed":
            return
        for rule in self._config.values():
            if not rule.enabled or not rule_matches(rule, event.type, event.payload):
                continue
            try:
                posted, wake_run = self._handle_rule(rule, event)
            except Exception:
                log.exception("rules: rule %s could not handle event %s", rule.id, event.id)
                continue
            if posted:
                self._on_outbox()
            if wake_run:
                self._on_run()

    def _handle_rule(self, rule: RuleConfig, event: Event) -> tuple[bool, bool]:
        now = self._now()
        with self._db.transaction():
            state = self._definitions.get(RULE_DEF_TYPE, rule.id)
            if state is not None and state.disabled:
                self._audit_rule(rule, "rule.breaker_open", "breaker_open",
                                 detail=state.disabled_reason or "disabled")
                return False, False

            max_runs, per_seconds, _max_failures = effective_rule_limits(rule, self._policy)
            since = now - timedelta(seconds=per_seconds)
            started = self._runs.count_started_since(RULE_DEF_TYPE, rule.id, since)
            if started >= max_runs:
                self._audit_rule(rule, "rule.rate_limited", "rate_limited",
                                 detail=f"{started}/{max_runs} за {_duration_label(per_seconds)}")
                posted = self._rate_limited_notice(rule, max_runs, per_seconds, now)
                return posted, False

            dedup_key = f"rule:{rule.id}:{event.id}"
            if self._runs.find_by_dedup_key(dedup_key) is not None:
                self._audit_rule(rule, "rule.dedup_skipped", "dedup_skipped",
                                 detail=f"event {event.id} already handled")
                return False, False

            active = self._runs.active_for(RULE_DEF_TYPE, rule.id)
            if active is not None:
                self._audit_rule(rule, "rule.already_running", "already_running",
                                 detail=f"run {active.id} is {active.status}")
                return False, False

            if self._policy.defaults.dry_run or rule.mode == "dry_run":
                run_id = self._create_dry_run(rule, event.id, event.payload, dedup_key, now)
                self._audit_rule(rule, "rule.dry_run", "dry_run", detail=f"run {run_id}", run_id=run_id)
                return False, False

            if rule.mode == "confirm":
                if self._confirmations.has_rule_event(rule.id, dedup_key):
                    self._audit_rule(rule, "rule.dedup_skipped", "dedup_skipped",
                                     detail=f"event {event.id} already awaiting confirmation")
                    return False, False
                if not self._telegram_enabled():
                    run_id = self._create_cancelled(rule.id, event.id, event.payload, dedup_key, now,
                                                    "telegram unavailable")
                    self._audit_rule(rule, "rule.confirm_unavailable", "denied",
                                     detail="telegram unavailable", run_id=run_id)
                    return False, False
                pending = self._confirmations.count_live_rule_requests(rule.id, now)
                if started + pending >= max_runs:
                    self._audit_rule(rule, "rule.confirm_limit", "rate_limited",
                                     detail=f"{started} started + {pending} pending / {max_runs}")
                    return False, False
                return self._request_confirmation(rule, event, dedup_key, now), False

            run_id = self._runs.create(
                def_type=RULE_DEF_TYPE, def_id=rule.id, trigger_type="event",
                trigger_event_id=event.id, dedup_key=dedup_key, status="queued",
                params={"event": event.payload, "rule_hash": rule_fingerprint(rule)}, created_at=now)
            if run_id is None:
                self._audit_rule(rule, "rule.dedup_skipped", "dedup_skipped",
                                 detail=f"event {event.id} already handled")
                return False, False
            self._audit_rule(rule, "rule.queued", "ok", detail=f"run {run_id}", run_id=run_id)
            return False, True

    def _request_confirmation(self, rule: RuleConfig, event: Event, dedup_key: str, now: datetime) -> bool:
        expires = now + parse_duration(self._policy.defaults.confirmation_timeout)
        payload = {"rule_id": rule.id, "event_id": event.id, "event": event.payload,
                   "dedup_key": dedup_key, "rule_hash": _rule_fingerprint(rule)}
        confirmation_id = self._confirmations.create(
            kind=RULE_CONFIRM_KIND, def_type=RULE_DEF_TYPE, def_id=rule.id, payload=payload,
            channel="telegram", user_id=0, created_at=now, expires_at=expires)
        steps = ", ".join(f"{step_name(step, index)} ({step.tool})" for index, step in enumerate(rule.steps))
        summary = str(event.payload.get("summary", "")).strip()
        text = (f"Подтвердите запуск правила «{rule.id}»:\n"
                f"{event.payload.get('monitor_id', '')}: {event.payload.get('previous_state', '')} → "
                f"{event.payload.get('state', '')}\n{summary}\nШаги: {steps}\n\nВыполнить?")
        keyboard = [[
            {"text": BUTTON_APPROVE, "callback_data": f"confirm:{confirmation_id}:approve"},
            {"text": BUTTON_DENY, "callback_data": f"confirm:{confirmation_id}:deny"},
        ]]
        enqueued = self._outbox.enqueue(
            channel="telegram", payload={"text": text, "inline_keyboard": keyboard}, now=now,
            dedup_key=f"rule-confirm:{confirmation_id}:telegram")
        self._audit_rule(rule, "rule.confirm_requested", "requested",
                         detail=f"confirmation {confirmation_id}")
        return enqueued is not None

    # --- confirmations -------------------------------------------------------

    def confirm_decision(
        self, confirmation_id: int, decision: Literal["approve", "deny"], *, user_id: int, now: datetime,
    ) -> tuple[str, bool]:
        """Apply a rule-confirmation button press; returns (reply, wake_executor)."""
        with self._db.transaction():
            confirmation = self._confirmations.get(confirmation_id)
            if confirmation is None or confirmation.kind != RULE_CONFIRM_KIND:
                return "Ошибка: подтверждение не найдено.", False
            if confirmation.status != "pending":
                if confirmation.status == "expired":
                    return "Ошибка: подтверждение истекло.", False
                return "Ошибка: подтверждение уже обработано.", False
            if now >= confirmation.expires_at:
                if self._confirmations.mark_expired(confirmation_id, now=now):
                    self._expire_confirmation(confirmation, now, "expired")
                return "Ошибка: подтверждение истекло.", False
            if decision == "deny":
                if not self._confirmations.claim(confirmation_id, DENIED, now=now):
                    return "Ошибка: подтверждение уже обработано или истекло.", False
                run_id = self._cancelled_from_payload(confirmation.def_id, confirmation.payload, now, "denied")
                self._audit_confirm(confirmation, "rule.confirm_denied", "denied", "denied_by_user",
                                    actor="user", actor_id=str(user_id), run_id=run_id)
                return "❌ Отменено.", False

            rule = self._config.get(confirmation.def_id)
            payload = confirmation.payload
            event = payload.get("event") if isinstance(payload, dict) else None
            if rule is None or not rule.enabled or not isinstance(event, dict):
                if self._confirmations.claim(confirmation_id, DENIED, now=now):
                    run_id = self._cancelled_from_payload(confirmation.def_id, payload, now, "rule unavailable")
                    self._audit_confirm(confirmation, "rule.confirm_denied", "denied", "rule_unavailable",
                                        actor="user", actor_id=str(user_id), run_id=run_id)
                return "Ошибка: правило больше недоступно.", False
            if payload.get("rule_hash") != _rule_fingerprint(rule):
                if self._confirmations.claim(confirmation_id, DENIED, now=now):
                    run_id = self._cancelled_from_payload(confirmation.def_id, payload, now, "rule changed")
                    self._audit_confirm(confirmation, "rule.confirm_denied", "denied", "rule_changed",
                                        actor="user", actor_id=str(user_id), run_id=run_id)
                return "Ошибка: правило изменилось после запроса подтверждения — запросите заново.", False
            state = self._definitions.get(RULE_DEF_TYPE, rule.id)
            if state is not None and state.disabled:
                if self._confirmations.claim(confirmation_id, DENIED, now=now):
                    run_id = self._cancelled_from_payload(
                        confirmation.def_id, payload, now, f"disabled: {state.disabled_reason or 'disabled'}")
                    self._audit_confirm(confirmation, "rule.confirm_denied", "denied", "rule_disabled",
                                        actor="user", actor_id=str(user_id), run_id=run_id)
                return "Ошибка: правило отключено.", False
            dedup_key = payload.get("dedup_key")
            event_id = payload.get("event_id")
            if not isinstance(dedup_key, str):
                dedup_key = f"rule:{rule.id}:{event_id}"
            if self._runs.find_by_dedup_key(dedup_key) is not None:
                if self._confirmations.claim(confirmation_id, DENIED, now=now):
                    self._audit_confirm(confirmation, "rule.confirm_denied", "denied", "duplicate",
                                        actor="user", actor_id=str(user_id))
                return "Ошибка: запуск уже был выполнен.", False
            max_runs, per_seconds, _max_failures = effective_rule_limits(rule, self._policy)
            since = now - timedelta(seconds=per_seconds)
            started = self._runs.count_started_since(RULE_DEF_TYPE, rule.id, since)
            if started >= max_runs:
                if self._confirmations.claim(confirmation_id, DENIED, now=now):
                    run_id = self._cancelled_from_payload(confirmation.def_id, payload, now, "rate_limited")
                    self._audit_confirm(confirmation, "rule.confirm_denied", "denied", "rate_limited",
                                        actor="user", actor_id=str(user_id), run_id=run_id)
                    self._audit_rule(rule, "rule.rate_limited", "rate_limited",
                                     detail=f"{started}/{max_runs} за {_duration_label(per_seconds)}",
                                     run_id=run_id)
                    self._rate_limited_notice(rule, max_runs, per_seconds, now)
                return "Ошибка: превышен лимит запусков правила — повторите позже.", False
            active = self._runs.active_for(RULE_DEF_TYPE, rule.id)
            if active is not None:
                if self._confirmations.claim(confirmation_id, DENIED, now=now):
                    run_id = self._cancelled_from_payload(confirmation.def_id, payload, now, "already_running")
                    self._audit_confirm(confirmation, "rule.confirm_denied", "denied", "already_running",
                                        actor="user", actor_id=str(user_id), run_id=run_id)
                    self._audit_rule(rule, "rule.already_running", "already_running",
                                     detail=f"run {active.id} is {active.status}", run_id=run_id)
                return "Ошибка: правило уже выполняется.", False
            if not self._confirmations.claim(confirmation_id, APPROVED, now=now):
                return "Ошибка: подтверждение уже обработано или истекло.", False
            if self._policy.defaults.dry_run or rule.mode == "dry_run":
                run_id = self._create_dry_run(rule, event_id if isinstance(event_id, int) else None,
                                              event, dedup_key, now)
                self._confirmations.finish(confirmation_id, now=now)
                self._audit_confirm(confirmation, "rule.confirm_approved", "ok", "dry_run",
                                    actor="user", actor_id=str(user_id), run_id=run_id)
                return f"🧪 Правило «{rule.id}» подтверждено, но включён dry_run — запуск не выполнялся.", False
            run_id = self._runs.create(
                def_type=RULE_DEF_TYPE, def_id=rule.id, trigger_type="event",
                trigger_event_id=event_id if isinstance(event_id, int) else None,
                dedup_key=dedup_key, status="queued",
                params={"event": event, "confirmation_id": confirmation_id,
                        "rule_hash": rule_fingerprint(rule)}, created_at=now)
            self._audit_confirm(confirmation, "rule.confirm_approved", "ok", f"confirmation {confirmation_id}",
                                actor="user", actor_id=str(user_id), run_id=run_id)
            return f"▶️ Запускаю правило «{rule.id}»…", True

    def expire_confirmations(self, now: datetime) -> int:
        """Expire overdue pending rule confirmations; approved in-flight rows are finished by the executor."""
        expired = 0
        with self._db.transaction():
            for confirmation in self._confirmations.overdue_pending(
                    now=now, kinds=(RULE_CONFIRM_KIND,)):
                if self._confirmations.mark_expired(confirmation.id, now=now):
                    self._expire_confirmation(confirmation, now, "expired")
                    expired += 1
        return expired

    def interrupt_confirmations(self, now: datetime) -> int:
        """Startup recovery (spec §12.1): expire approved confirmations whose run did not finish."""
        interrupted = 0
        with self._db.transaction():
            for confirmation in self._confirmations.unfinished_approved(kinds=(RULE_CONFIRM_KIND,)):
                run = self._linked_run(confirmation)
                if run is not None and run.status in ("queued", "running"):
                    continue                          # still in flight, not a restart leftover
                if self._confirmations.mark_interrupted(confirmation.id, now=now):
                    self._interrupt_confirmation(confirmation, run, now)
                    interrupted += 1
        return interrupted

    def _linked_run(self, confirmation: Confirmation) -> Any:
        data = confirmation.payload if isinstance(confirmation.payload, dict) else {}
        dedup_key = data.get("dedup_key")
        if not isinstance(dedup_key, str):
            event_id = data.get("event_id") if isinstance(data.get("event_id"), int) else None
            dedup_key = f"rule:{confirmation.def_id}:{event_id}"
        return self._runs.find_by_dedup_key(dedup_key)

    def _interrupt_confirmation(self, confirmation: Confirmation, run: Any, now: datetime) -> None:
        run_id = None if run is None else run.id
        if run_id is None:
            run_id = self._cancelled_from_payload(confirmation.def_id, confirmation.payload, now, "interrupted")
        self._audit_confirm(confirmation, "rule.confirm_expired", "expired", "interrupted",
                            actor="system", actor_id=None, run_id=run_id)
        if self._telegram_enabled():
            text = (f"⌛ Подтверждение #{confirmation.id} правила «{confirmation.def_id}»: "
                    "исполнение прервано рестартом, результат неизвестен.")
            self._outbox.enqueue(channel="telegram", payload={"text": text}, now=now)

    def _expire_confirmation(self, confirmation: Confirmation, now: datetime, reason: str) -> None:
        run_id = self._cancelled_from_payload(confirmation.def_id, confirmation.payload, now, reason)
        self._audit_confirm(confirmation, "rule.confirm_expired", "expired", reason,
                            actor="system", actor_id=None, run_id=run_id)

    def _audit_confirm(
        self, confirmation: Confirmation, action: str, result: str, detail: str, *, actor: str,
        actor_id: str | None, run_id: str | None = None,
    ) -> None:
        # A resolved request must not arrive with obsolete buttons after an outage.
        self._outbox.discard_pending(f"rule-confirm:{confirmation.id}")
        self._audit.write(
            actor=actor, actor_id=actor_id, action=action, target=confirmation.def_id,
            args={"confirmation": confirmation.id}, result=result, detail=detail, run_id=run_id)

    # --- runs and dry-run/cancelled creation ----------------------------------

    def _audit_rule(
        self, rule: RuleConfig, action: str, result: str, *, detail: str | None = None,
        run_id: str | None = None,
    ) -> None:
        self._audit.write(actor=RULE_DEF_TYPE, actor_id=rule.id, action=action, target=rule.id,
                          result=result, detail=detail, run_id=run_id)

    def _create_dry_run(
        self, rule: RuleConfig, event_id: int | None, event_payload: dict[str, Any], dedup_key: str,
        now: datetime,
    ) -> str | None:
        run_id = self._runs.create(
            def_type=RULE_DEF_TYPE, def_id=rule.id, trigger_type="event", trigger_event_id=event_id,
            dedup_key=dedup_key, status="dry_run", params={"event": event_payload},
            created_at=now, finished_at=now)
        if run_id is None:
            return None
        definition = {"id": rule.id, "type": RULE_DEF_TYPE}
        steps_context: dict[str, dict[str, Any]] = {}
        for index, step in enumerate(rule.steps):
            name = step_name(step, index)
            try:
                rendered = render_step_args(step, event=event_payload, definition=definition, steps=steps_context)
                error = None
            except TemplateError as exc:
                rendered = raw_step_args(step)
                error = str(exc)
            self._runs.insert_step(
                run_id=run_id, step_index=index, name=name, tool=step.tool, args=rendered,
                status="dry_run", now=now, error=error)
            steps_context[name] = {
                "status": "dry_run", "exit_code": None, "stdout_tail": None, "stderr_tail": None,
                "error": error, "duration_ms": 0,
            }
        return run_id

    def _create_cancelled(
        self, rule_id: str, event_id: int | None, event_payload: dict[str, Any], dedup_key: str,
        now: datetime, error: str,
    ) -> str | None:
        return self._runs.create(
            def_type=RULE_DEF_TYPE, def_id=rule_id, trigger_type="event", trigger_event_id=event_id,
            dedup_key=dedup_key, status="cancelled", params={"event": event_payload}, error=error,
            created_at=now, finished_at=now)

    def _cancelled_from_payload(
        self, rule_id: str, payload: Any, now: datetime, error: str,
    ) -> str | None:
        data = payload if isinstance(payload, dict) else {}
        event = data.get("event") if isinstance(data.get("event"), dict) else {}
        event_id = data.get("event_id") if isinstance(data.get("event_id"), int) else None
        dedup_key = data.get("dedup_key") if isinstance(data.get("dedup_key"), str) else None
        if dedup_key is None:
            dedup_key = f"rule:{rule_id}:{event_id}"
        return self._create_cancelled(rule_id, event_id, event, dedup_key, now, error)

    # --- notices -------------------------------------------------------------

    def _rate_limited_notice(self, rule: RuleConfig, max_runs: int, per_seconds: float, now: datetime) -> bool:
        window = max(1, int(per_seconds))
        window_start = int(now.timestamp() // window) * window
        dedup_base = f"rule-rate:{rule.id}:{window_start}"
        text = (f"assistantd: правило «{rule.id}»: превышен лимит запусков "
                f"({max_runs} за {_duration_label(per_seconds)})")
        return self._enqueue_notice(text, "warning", now, dedup_base=dedup_base)

    def _enqueue_notice(self, text: str, severity: str, now: datetime, *, dedup_base: str | None = None) -> bool:
        posted = False
        if self._desktop_enabled():
            key = None if dedup_base is None else f"{dedup_base}:desktop"
            if self._outbox.enqueue(channel="desktop", payload={"text": text, "severity": severity},
                                    dedup_key=key, now=now) is not None:
                posted = True
        if self._telegram_enabled():
            key = None if dedup_base is None else f"{dedup_base}:telegram"
            if self._outbox.enqueue(channel="telegram", payload={"text": text},
                                    dedup_key=key, now=now) is not None:
                posted = True
        return posted

    # --- management views ----------------------------------------------------

    def list_rules(self) -> list[dict[str, Any]]:
        return [self._rule_view(rule) for rule in self._config.values()]

    def rule_view(self, rule_id: str) -> dict[str, Any] | None:
        rule = self._config.get(rule_id)
        return None if rule is None else self._rule_view(rule)

    def _rule_view(self, rule: RuleConfig) -> dict[str, Any]:
        max_runs, _per_seconds, max_failures = effective_rule_limits(rule, self._policy)
        state = self._definitions.get(RULE_DEF_TYPE, rule.id)
        data = rule.model_dump(mode="json")
        data["limits"] = {
            "max_runs": max_runs,
            "per": rule.limits.per if rule.limits.per is not None else self._policy.defaults.rule_per,
            "max_consecutive_failures": max_failures,
        }
        data["timeout"] = rule.timeout if rule.timeout is not None else self._policy.defaults.chain_timeout
        data["steps"] = [
            {"name": step_name(step, index), "tool": step.tool, "on_error": step.on_error,
             "args": step.args.model_dump(mode="json")}
            for index, step in enumerate(rule.steps)
        ]
        data.update({
            "disabled": bool(state.disabled) if state is not None else False,
            "disabled_reason": state.disabled_reason if state is not None else None,
            "consecutive_failures": state.consecutive_failures if state is not None else 0,
            "last_run_at": (format_utc(state.last_run_at)
                            if state is not None and state.last_run_at is not None else None),
        })
        return data

    def enable_rule(self, rule_id: str, *, actor: str = "user", actor_id: str | None = "user") -> bool:
        rule = self._config.get(rule_id)
        if rule is None or not rule.enabled:
            return False
        with self._db.transaction():
            self._definitions.reset(RULE_DEF_TYPE, rule_id)
            self._audit.write(actor=actor, actor_id=actor_id, action="rule.enable", target=rule_id,
                              result="ok", detail=None)
        return True

    def disable_rule(self, rule_id: str, *, actor: str = "user", actor_id: str | None = "user") -> bool:
        if rule_id not in self._config:
            return False
        with self._db.transaction():
            self._definitions.disable(RULE_DEF_TYPE, rule_id)
            self._audit.write(actor=actor, actor_id=actor_id, action="rule.disable", target=rule_id,
                              result="ok", detail="manual")
        return True

    def list_runs(
        self, *, limit: int = 50, def_type: str | None = None, def_id: str | None = None,
    ) -> list[dict[str, Any]]:
        return [run.to_dict() for run in self._runs.list(limit=limit, def_type=def_type, def_id=def_id)]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        run = self._runs.get(run_id)
        if run is None:
            return None
        data = run.to_dict()
        data["steps"] = [step.to_dict() for step in self._runs.steps(run_id)]
        return data
