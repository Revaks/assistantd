"""Monitor state machine (spec §7.1–§7.2): thresholds with hysteresis, debounce, events and alerts."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from ..audit import redact_details
from ..config.models import PolicyConfig
from ..config.monitors import (
    HIGHER_IS_WORSE,
    NUMERIC_TYPES,
    MonitorConfig,
    effective_repeat_every,
    numeric_thresholds,
)
from ..store.monitors import MonitorState
from ..timeutil import format_utc, parse_duration
from .checks import CRIT, ERROR, OK, WARN, CheckResult, worse_level

UNKNOWN = "unknown"
ACTIVE_STATES = (WARN, CRIT, UNKNOWN)
SEVERITY = {OK: "info", WARN: "warning", CRIT: "critical", UNKNOWN: "critical"}


@dataclass(frozen=True)
class Alert:
    severity: str
    text: str


@dataclass(frozen=True)
class Transition:
    state: MonitorState
    event: dict[str, Any] | None = None
    alert: Alert | None = None


def compute_level(
    value: float,
    warn: float,
    crit: float,
    *,
    higher_is_worse: bool,
    current: str,
    hysteresis: float = 0.0,
) -> str:
    """Target level from a numeric value: raw thresholds from ok/unknown, with hysteresis from warn/crit."""
    h = hysteresis if hysteresis > 0 else 0.0
    if current not in (WARN, CRIT):
        if higher_is_worse:
            return CRIT if value >= crit else WARN if value >= warn else OK
        return CRIT if value <= crit else WARN if value <= warn else OK
    if higher_is_worse:
        if current == CRIT:
            if value >= crit - h:
                return CRIT
            if value <= warn - h:
                return OK
            return WARN
        if value >= crit:
            return CRIT
        if value <= warn - h:
            return OK
        return WARN
    if current == CRIT:
        if value <= crit + h:
            return CRIT
        if value >= warn + h:
            return OK
        return WARN
    if value <= crit:
        return CRIT
    if value >= warn + h:
        return OK
    return WARN


def target_state(monitor: MonitorConfig, result: CheckResult, current: str) -> str:
    if monitor.type == "ups_nut":
        # The check reports the status-token level separately so a battery charge threshold
        # can only make things worse: running on battery stays crit even at 100% charge.
        token_level = result.details.get("status_level") if isinstance(result.details, dict) else None
        if token_level not in (OK, WARN, CRIT):
            token_level = result.raw_status if result.raw_status in (OK, WARN, CRIT) else CRIT
        thresholds = numeric_thresholds(monitor)
        if result.value is None or thresholds is None:
            return token_level
        warn, crit = thresholds
        charge_level = compute_level(
            float(result.value), warn, crit, higher_is_worse=False,
            current=current, hysteresis=float(monitor.hysteresis))
        return worse_level(token_level, charge_level)
    if monitor.type in NUMERIC_TYPES:
        if result.value is None:
            return result.raw_status if result.raw_status in (OK, WARN, CRIT) else CRIT
        thresholds = numeric_thresholds(monitor)
        if thresholds is None:                              # pragma: no cover - guarded by the models
            return result.raw_status
        warn, crit = thresholds
        return compute_level(
            float(result.value), warn, crit, higher_is_worse=monitor.type in HIGHER_IS_WORSE,
            current=current, hysteresis=float(monitor.hysteresis))
    if result.raw_status in (OK, WARN, CRIT):
        return result.raw_status
    return CRIT


def _value_text(value: Any) -> str:
    return "—" if value is None else str(value)


def alert_text(monitor_id: str, state: str, summary: str, value: Any) -> str:
    summary = redact_details(summary)
    if state == OK:
        return f"assistantd: монитор {monitor_id}: ok (восстановлено) — {summary} (значение: {_value_text(value)})"
    return f"assistantd: монитор {monitor_id}: {state} — {summary} (значение: {_value_text(value)})"


def _event(
    monitor_id: str, previous: str, state: str, value: Any, summary: str, details: dict[str, Any], now: datetime,
) -> dict[str, Any]:
    return {
        "monitor_id": monitor_id,
        "previous_state": previous,
        "state": state,
        "value": value,
        "summary": summary,
        "details": details,
        "ts": format_utc(now),
    }


def _maybe_repeat(
    monitor: MonitorConfig, policy: PolicyConfig, state: MonitorState, summary: str, value: Any,
    now: datetime, channels: Sequence[str],
) -> Alert | None:
    if state.status not in ACTIVE_STATES or not monitor.alert or not channels:
        return None
    repeat = effective_repeat_every(monitor, policy)
    if repeat <= 0 or state.last_notified_at is None:
        return None
    if (now - state.last_notified_at).total_seconds() < repeat:
        return None
    return Alert(SEVERITY[state.status], alert_text(monitor.id, state.status, summary, value))


def advance_state(
    monitor: MonitorConfig,
    policy: PolicyConfig,
    state: MonitorState | None,
    result: CheckResult,
    now: datetime,
    *,
    channels: Sequence[str] = (),
) -> Transition:
    """One check result in, next persisted state out (event and alert are queued by the caller)."""
    prior = state.status if state is not None else UNKNOWN
    since = state.since if state is not None and state.since is not None else now
    details = redact_details(dict(result.details or {}))
    summary = redact_details(result.summary or "")
    channels = tuple(channels)

    if result.raw_status == ERROR:
        consecutive = (state.consecutive_errors if state is not None else 0) + 1
        error_text = redact_details(result.summary or str(details.get("error") or "error"))
        max_errors = int(policy.defaults.monitor_max_consecutive_errors)
        base = MonitorState(
            monitor_id=monitor.id, status=prior, since=since,
            value=state.value if state is not None else None, details=details,
            last_checked_at=now, last_error=error_text, consecutive_errors=consecutive,
            pending_status=state.pending_status if state is not None else None,
            pending_since=state.pending_since if state is not None else None,
            last_notified_level=state.last_notified_level if state is not None else None,
            last_notified_at=state.last_notified_at if state is not None else None)
        if consecutive >= max_errors and prior != UNKNOWN:
            new = replace(base, status=UNKNOWN, since=now, value=None,
                          pending_status=None, pending_since=None)
            event = _event(monitor.id, prior, UNKNOWN, None, error_text, details, now)
            alert = None
            if monitor.alert and channels:
                alert = Alert(SEVERITY[UNKNOWN], alert_text(monitor.id, UNKNOWN, error_text, None))
                new = replace(new, last_notified_level=UNKNOWN, last_notified_at=now)
            return Transition(new, event, alert)
        alert = _maybe_repeat(monitor, policy, base, error_text, base.value, now, channels)
        if alert is not None:
            base = replace(base, last_notified_level=base.status, last_notified_at=now)
        return Transition(base, None, alert)

    target = target_state(monitor, result, prior)
    value = result.value
    debounce = parse_duration(monitor.debounce).total_seconds()
    pending_status = state.pending_status if state is not None else None
    pending_since = state.pending_since if state is not None else None
    transition = False

    if target == prior:
        final = prior
        pending_status, pending_since = None, None
    elif debounce <= 0:
        transition, final = True, target
        pending_status, pending_since = None, None
    elif (
        pending_status == target and pending_since is not None
        and (now - pending_since).total_seconds() >= debounce
    ):
        transition, final = True, target
        pending_status, pending_since = None, None
    else:
        final = prior
        if pending_status != target or pending_since is None:
            pending_status, pending_since = target, now

    new = MonitorState(
        monitor_id=monitor.id, status=final, since=now if transition else since,
        value=value, details=details, last_checked_at=now, last_error=None, consecutive_errors=0,
        pending_status=pending_status, pending_since=pending_since,
        last_notified_level=state.last_notified_level if state is not None else None,
        last_notified_at=state.last_notified_at if state is not None else None)

    if transition:
        event = _event(monitor.id, prior, final, value, summary, details, now)
        alert = None
        if monitor.alert and channels:
            alert = Alert(SEVERITY[final], alert_text(monitor.id, final, summary, value))
            new = replace(new, last_notified_level=final, last_notified_at=now)
        return Transition(new, event, alert)

    alert = _maybe_repeat(monitor, policy, new, summary, value, now, channels)
    if alert is not None:
        new = replace(new, last_notified_level=new.status, last_notified_at=now)
    return Transition(new, None, alert)
