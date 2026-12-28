"""Run executor (spec §8.2, §8.3): FIFO pool of four workers, chain steps, tools, breaker and audit."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..audit import AuditLogger, redact_details, redact_text
from ..config.loader import ConfigSnapshot
from ..config.models import PolicyConfig
from ..config.jobs import JobConfig, effective_job_timeout
from ..config.rules import (
    RuleConfig,
    RuleStep,
    effective_rule_limits,
    effective_rule_timeout,
    rule_fingerprint,
    step_name,
)
from ..jobs.service import JOB_DEF_TYPE, job_fingerprint
from ..manual_run import ManualOutcome, execute_command, script_properties, systemd_run_argv
from ..rules.templates import EVENT_FIELDS, JOB_EVENT_FIELDS, TemplateError, raw_step_args, render_step_args
from ..store.confirmations import ConfirmationRepo
from ..store.db import Database
from ..store.definitions import DefinitionStateRepo
from ..store.outbox import OutboxRepo
from ..store.runs import Run, RunRepo
from ..timeutil import format_utc, parse_duration, utc_now

log = logging.getLogger(__name__)

POOL_SIZE = 4
RULE_DEF_TYPE = "rule"
RULE_UNIT_PREFIX = "assistantd-rule-"
NOTIFY_LIMIT = 4096
SYSTEMCTL = "/usr/bin/systemctl"


@dataclass(frozen=True)
class StepResult:
    status: str                         # succeeded | failed
    exit_code: int | None = None
    stdout_tail: str | None = None
    stderr_tail: str | None = None
    error: str | None = None
    duration_ms: int | None = None


def _new_rule_unit() -> str:
    return f"{RULE_UNIT_PREFIX}{os.getpid()}-{secrets.token_hex(4)}"


class RunExecutor:
    def __init__(
        self,
        *,
        db: Database,
        snapshot_provider: Callable[[], ConfigSnapshot],
        outbox: OutboxRepo,
        audit: AuditLogger,
        config_dir: Path,
        runs: RunRepo | None = None,
        definitions: DefinitionStateRepo | None = None,
        confirmations: ConfirmationRepo | None = None,
        desktop_enabled: Callable[[], bool] = lambda: False,
        telegram_enabled: Callable[[], bool] = lambda: False,
        on_outbox: Callable[[], None] = lambda: None,
        execute: Callable[..., Awaitable[ManualOutcome]] | None = None,
        now: Callable[[], datetime] = utc_now,
        pool_size: int = POOL_SIZE,
    ) -> None:
        self._db = db
        self._snapshot_provider = snapshot_provider
        self._outbox = outbox
        self._audit = audit
        self._config_dir = Path(config_dir)
        self._runs = runs if runs is not None else RunRepo(db)
        self._definitions = definitions if definitions is not None else DefinitionStateRepo(db)
        self._confirmations = confirmations if confirmations is not None else ConfirmationRepo(db)
        self._desktop_enabled = desktop_enabled
        self._telegram_enabled = telegram_enabled
        self._on_outbox = on_outbox
        self._execute = execute if execute is not None else execute_command
        self._now = now
        self._pool_size = pool_size
        self._wake = asyncio.Event()
        self._stopping = False
        self._workers: list[asyncio.Task[None]] = []
        self._busy = 0
        self._running_defs: set[str] = set()      # job keys executing: a job never runs parallel to itself

    # --- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        if self._workers:
            raise RuntimeError("the executor is already running")
        self._stopping = False
        self._workers = [asyncio.create_task(self._worker()) for _ in range(self._pool_size)]
        self.wake()

    def wake(self) -> None:
        self._wake.set()

    async def stop(self, timeout: float | None = None) -> None:
        self._stopping = True
        self.wake()
        workers = list(self._workers)
        if not workers:
            return
        if timeout is not None and timeout > 0:
            _done, pending = await asyncio.wait(workers, timeout=timeout)
        else:
            pending = set(workers)
        for task in pending:
            task.cancel()
        if pending:
            _done, stubborn = await asyncio.wait(pending, timeout=1.0)
            if stubborn:
                log.error("assistantd: an executor worker did not stop after its cancellation")
            for task in pending:
                if task.done() and not task.cancelled():
                    task.exception()
        self._workers = []

    def running_tasks(self) -> list[asyncio.Task[None]]:
        return list(self._workers)

    async def wait_idle(self, timeout: float | None = None) -> None:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            row = self._db.conn.execute(
                "SELECT COUNT(*) FROM runs WHERE status IN ('queued', 'running')").fetchone()
            if int(row[0]) == 0 and self._busy == 0:
                return
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("runs are still active")
            await asyncio.sleep(0.01)

    async def _worker(self) -> None:
        while not self._stopping:
            try:
                run = self._claim()
                if run is not None:
                    await self._process(run)
                    continue
                self._wake.clear()
                run = self._claim()
                if run is not None:
                    await self._process(run)
                    continue
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=1.0)
                except TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("executor: worker iteration failed")
                await asyncio.sleep(0.05)

    async def _process(self, run: Run) -> None:
        self._busy += 1
        key = f"{run.def_type}:{run.def_id}" if run.def_type == JOB_DEF_TYPE else None
        if key is not None:
            self._running_defs.add(key)
        try:
            try:
                await self._execute_run(run)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("executor: run %s failed unexpectedly", run.id)
                self._safe_handle_crashed_run(run, exc)
        finally:
            if key is not None:
                self._running_defs.discard(key)
            self._busy -= 1
            self.wake()                   # a queued run of the same job may go now

    def _claim(self) -> Run | None:
        with self._db.transaction():
            return self._runs.claim_next(self._now(), exclude_defs=self._running_defs)

    async def run_next(self) -> bool:
        """Run one queued run (used by tests and by the worker loop); False when the queue is empty."""
        run = self._claim()
        if run is None:
            return False
        key = f"{run.def_type}:{run.def_id}" if run.def_type == JOB_DEF_TYPE else None
        if key is not None:
            self._running_defs.add(key)
        try:
            await self._execute_run(run)
        finally:
            if key is not None:
                self._running_defs.discard(key)
        return True

    # --- one run -------------------------------------------------------------

    async def _execute_run(self, run: Run) -> None:
        if run.def_type == JOB_DEF_TYPE:
            await self._execute_job_run(run)
            return
        if run.def_type != RULE_DEF_TYPE:
            now = self._now()
            with self._db.transaction():
                self._runs.finish(run.id, "failed", now=now, error=f"{run.def_type} not found")
                self._finish_linked_confirmation(run, now=now)
            return
        snapshot = self._snapshot_provider()
        policy = snapshot.policy
        rule = next((item for item in snapshot.rules if item.id == run.def_id), None)
        params = run.params if isinstance(run.params, dict) else {}
        event_payload = params.get("event") if isinstance(params.get("event"), dict) else {}
        now = self._now()
        if rule is None:
            with self._db.transaction():
                self._runs.finish(run.id, "failed", now=now, error="rule not found")
                self._finish_linked_confirmation(run, now=now)
            return
        pinned = params.get("rule_hash")
        if isinstance(pinned, str) and pinned != rule_fingerprint(rule):
            with self._db.transaction():
                self._runs.finish(run.id, "cancelled", now=now, error="rule changed")
                self._audit.write(
                    actor=RULE_DEF_TYPE, actor_id=rule.id, action="rule.rule_changed", target=rule.id,
                    result="cancelled", detail="rule_changed", run_id=run.id)
                self._finish_linked_confirmation(run, now=now)
            return
        state = self._definitions.get(RULE_DEF_TYPE, rule.id)
        if state is not None and state.disabled:
            with self._db.transaction():
                self._runs.finish(run.id, "cancelled", now=now, error="breaker_open")
                self._audit.write(
                    actor=RULE_DEF_TYPE, actor_id=rule.id, action="rule.breaker_open", target=rule.id,
                    result="breaker_open", detail=state.disabled_reason or "disabled", run_id=run.id)
                self._finish_linked_confirmation(run, now=now)
            return
        if not rule.enabled:
            with self._db.transaction():
                self._runs.finish(run.id, "cancelled", now=now, error="rule disabled")
                self._audit.write(
                    actor=RULE_DEF_TYPE, actor_id=rule.id, action="rule.disabled_skip", target=rule.id,
                    result="disabled", detail="rule is disabled in configuration", run_id=run.id)
                self._finish_linked_confirmation(run, now=now)
            return
        if policy.defaults.dry_run or rule.mode == "dry_run":
            self._finish_as_dry_run(run, RULE_DEF_TYPE, rule.id, list(rule.steps), event_payload, now)
            return
        timeout_seconds = effective_rule_timeout(rule, policy)
        final_status, final_error = await self._run_chain(
            run, policy=policy, def_type=RULE_DEF_TYPE, def_id=rule.id, steps=list(rule.steps),
            timeout_seconds=timeout_seconds, event_payload=event_payload,
            event_fields=EVENT_FIELDS)
        now = self._now()
        breaker_notified = False
        with self._db.transaction():
            self._runs.finish(run.id, final_status, now=now, error=final_error)
            self._finish_linked_confirmation(run, now=now)
            breaker_notified = self._update_breaker_locked(run, rule, policy, final_status, now)
        if breaker_notified:
            self._on_outbox()

    async def _execute_job_run(self, run: Run) -> None:
        snapshot = self._snapshot_provider()
        policy = snapshot.policy
        job = next((item for item in snapshot.jobs if item.id == run.def_id), None)
        params = run.params if isinstance(run.params, dict) else {}
        event_payload = params.get("event") if isinstance(params.get("event"), dict) else {}
        now = self._now()
        if job is None:
            with self._db.transaction():
                self._runs.finish(run.id, "failed", now=now, error="job not found")
                self._audit.write(
                    actor=JOB_DEF_TYPE, actor_id=run.def_id, action="job.not_found", target=run.def_id,
                    result="error", detail="job not found", run_id=run.id)
                self._finish_linked_confirmation(run, now=now)
            return
        pinned = params.get("job_hash")
        if isinstance(pinned, str) and pinned != job_fingerprint(job):
            with self._db.transaction():
                self._runs.finish(run.id, "cancelled", now=now, error="job changed")
                self._audit.write(
                    actor=JOB_DEF_TYPE, actor_id=job.id, action="job.job_changed", target=job.id,
                    result="cancelled", detail="job_changed", run_id=run.id)
                self._finish_linked_confirmation(run, now=now)
            return
        if not job.enabled:
            with self._db.transaction():
                self._runs.finish(run.id, "cancelled", now=now, error="job disabled")
                self._audit.write(
                    actor=JOB_DEF_TYPE, actor_id=job.id, action="job.disabled_skip", target=job.id,
                    result="disabled", detail="job is disabled in configuration", run_id=run.id)
                self._finish_linked_confirmation(run, now=now)
            return
        if policy.defaults.dry_run:
            self._finish_as_dry_run(run, JOB_DEF_TYPE, job.id, list(job.steps), event_payload, now)
            return
        final_status, final_error = await self._run_chain(
            run, policy=policy, def_type=JOB_DEF_TYPE, def_id=job.id, steps=list(job.steps),
            timeout_seconds=effective_job_timeout(job, policy), event_payload=event_payload,
            event_fields=JOB_EVENT_FIELDS)
        notified = False
        finish_now = self._now()
        with self._db.transaction():
            self._runs.finish(run.id, final_status, now=finish_now, error=final_error)
            self._finish_linked_confirmation(run, now=finish_now)
            self._definitions.record_outcome(
                JOB_DEF_TYPE, job.id, now=finish_now, succeeded=final_status == "succeeded")
            if final_status == "failed" and job.notify_on_failure:
                text = (f"assistantd: job «{job.id}» завершился с ошибкой: {final_error} "
                        f"(run {run.id})")
                notified = self._enqueue_notice(text, "warning", finish_now)
        if notified:
            self._on_outbox()

    async def _run_chain(
        self, run: Run, *, policy: PolicyConfig, def_type: str, def_id: str, steps: list[RuleStep],
        timeout_seconds: float, event_payload: dict[str, Any], event_fields: tuple[str, ...],
    ) -> tuple[str, str | None]:
        """Execute one chain (rule or job): steps in order, templates per step, chain timeout."""
        definition = {"id": def_id, "type": def_type}
        deadline = time.monotonic() + timeout_seconds
        steps_context: dict[str, dict[str, Any]] = {}
        failed_any = False
        first_error: str | None = None
        chain_timed_out = False

        for index, step in enumerate(steps):
            name = step_name(step, index)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                chain_timed_out = True
                first_error = first_error or "timeout"
                self._skip_remaining(run, def_type, def_id, steps, index, "timeout")
                break
            try:
                rendered = render_step_args(
                    step, event=event_payload, definition=definition, steps=steps_context,
                    event_fields=event_fields)
            except TemplateError as exc:
                error = redact_text(f"template: {exc}")
                now = self._now()
                with self._db.transaction():
                    step_id = self._runs.start_step(
                        run_id=run.id, step_index=index, name=name, tool=step.tool,
                        args=raw_step_args(step), now=now)
                    self._runs.finish_step(step_id, status="failed", now=now, error=error, duration_ms=0)
                    self._audit_step(run, def_type, def_id, step, index, name, raw_step_args(step),
                                     "error", error, now)
                failed_any = True
                first_error = first_error or error
                steps_context[name] = _step_context("failed", error=error)
                if step.on_error == "stop":
                    self._skip_remaining(run, def_type, def_id, steps, index + 1, "previous step failed")
                    break
                continue

            if step.tool == "notify":
                posted, result = self._run_notify(run, def_type, def_id, step, index, name, rendered)
                if posted:
                    self._on_outbox()
            else:
                result, chain_timed_out = await self._run_command_step(
                    run, def_type, def_id, policy, step, index, name, rendered, remaining, deadline)
            now = self._now()
            steps_context[name] = _step_context(
                result.status, exit_code=result.exit_code, stdout_tail=result.stdout_tail,
                stderr_tail=result.stderr_tail, error=result.error, duration_ms=result.duration_ms)
            if result.status == "failed":
                failed_any = True
                first_error = first_error or result.error or "step failed"
                if chain_timed_out:
                    self._skip_remaining(run, def_type, def_id, steps, index + 1, "timeout")
                    break
                if step.on_error == "stop":
                    self._skip_remaining(run, def_type, def_id, steps, index + 1, "previous step failed")
                    break

        final_status = "failed" if (failed_any or chain_timed_out) else "succeeded"
        final_error = first_error if failed_any else None
        if chain_timed_out:
            final_error = "timeout"
        return final_status, final_error

    def _finish_as_dry_run(
        self, run: Run, def_type: str, def_id: str, steps: list[RuleStep],
        event_payload: dict[str, Any], now: datetime,
    ) -> None:
        definition = {"id": def_id, "type": def_type}
        event_fields = JOB_EVENT_FIELDS if def_type == JOB_DEF_TYPE else EVENT_FIELDS
        steps_context: dict[str, dict[str, Any]] = {}
        with self._db.transaction():
            for index, step in enumerate(steps):
                name = step_name(step, index)
                try:
                    rendered = render_step_args(
                        step, event=event_payload, definition=definition, steps=steps_context,
                        event_fields=event_fields)
                    error = None
                except TemplateError as exc:
                    rendered = raw_step_args(step)
                    error = str(exc)
                self._runs.insert_step(
                    run_id=run.id, step_index=index, name=name, tool=step.tool, args=rendered,
                    status="dry_run", now=now, error=error)
                steps_context[name] = _step_context("dry_run", error=error, duration_ms=0)
            self._runs.finish(run.id, "dry_run", now=now, error=None, clear_started=True)
            self._audit.write(
                actor=def_type, actor_id=def_id, action=f"{def_type}.dry_run", target=def_id,
                result="dry_run", detail=f"run {run.id}", run_id=run.id)
            self._finish_linked_confirmation(run, now=now)

    def _update_breaker_locked(
        self, run: Run, rule: RuleConfig, policy: PolicyConfig, final_status: str, now: datetime,
    ) -> bool:
        if final_status == "succeeded":
            self._definitions.record_success(RULE_DEF_TYPE, rule.id, now=now)
            return False
        _max_runs, _per, max_failures = effective_rule_limits(rule, policy)
        newly = self._definitions.record_failure(
            RULE_DEF_TYPE, rule.id, now=now, max_failures=max_failures)
        if not newly:
            return False
        self._audit.write(
            actor="system", action="rule.breaker_opened", target=rule.id, result="disabled",
            detail=f"consecutive_failures={max_failures}", run_id=run.id)
        text = (f"assistantd: правило «{rule.id}» отключено после {max_failures} ошибок подряд "
                f"(consecutive_failures)")
        return self._enqueue_notice(text, "critical", now)

    def _linked_confirmation_id(self, run: Run) -> int | None:
        params = run.params if isinstance(run.params, dict) else {}
        value = params.get("confirmation_id")
        return value if isinstance(value, int) else None

    def _finish_linked_confirmation(self, run: Run, *, now: datetime) -> None:
        confirmation_id = self._linked_confirmation_id(run)
        if confirmation_id is not None:
            self._confirmations.finish(confirmation_id, now=now)

    def _safe_handle_crashed_run(self, run: Run, exc: Exception) -> None:
        try:
            self._handle_crashed_run(run, exc)
        except Exception:
            log.exception("executor: crash recovery failed for run %s; recording minimal failure", run.id)
            try:
                now = self._now()
                error = redact_text(f"internal error: {type(exc).__name__}")
                with self._db.transaction():
                    self._db.conn.execute(
                        "UPDATE run_steps SET status = 'failed', error = ?, finished_at = ? "
                        "WHERE run_id = ? AND finished_at IS NULL", (error, format_utc(now), run.id))
                    self._runs.finish(run.id, "failed", now=now, error=error)
                    self._finish_linked_confirmation(run, now=now)
                    self._audit.write(
                        actor=run.def_type, actor_id=run.def_id, action=f"{run.def_type}.executor_error",
                        target=run.def_id, result="error", detail=type(exc).__name__, run_id=run.id)
            except Exception:
                log.exception("executor: could not record failed run %s", run.id)

    def _handle_crashed_run(self, run: Run, exc: Exception) -> None:
        now = self._now()
        current = self._runs.get(run.id)
        if current is None or current.status != "running":
            return
        snapshot = self._snapshot_provider()
        policy = snapshot.policy
        rule = next((item for item in snapshot.rules if item.id == run.def_id), None) \
            if run.def_type == RULE_DEF_TYPE else None
        job = next((item for item in snapshot.jobs if item.id == run.def_id), None) \
            if run.def_type == JOB_DEF_TYPE else None
        error = redact_text(f"internal error: {type(exc).__name__}")
        notified = False
        with self._db.transaction():
            self._db.conn.execute(
                "UPDATE run_steps SET status = 'failed', error = ?, finished_at = ? "
                "WHERE run_id = ? AND finished_at IS NULL", (error, format_utc(now), run.id))
            self._runs.finish(run.id, "failed", now=now, error=error)
            self._finish_linked_confirmation(run, now=now)
            self._audit.write(
                actor=run.def_type, actor_id=run.def_id, action=f"{run.def_type}.executor_error",
                target=run.def_id, result="error", detail=type(exc).__name__, run_id=run.id)
            if rule is not None:
                notified = self._update_breaker_locked(run, rule, policy, "failed", now)
            elif job is not None:
                self._definitions.record_outcome(JOB_DEF_TYPE, job.id, now=now, succeeded=False)
                if job.notify_on_failure:
                    text = (f"assistantd: job «{job.id}» завершился с ошибкой: {error} "
                            f"(run {run.id})")
                    notified = self._enqueue_notice(text, "warning", now)
        if notified:
            self._on_outbox()

    async def _run_command_step(
        self, run: Run, def_type: str, def_id: str, policy: PolicyConfig, step: RuleStep, index: int, name: str,
        rendered: dict[str, Any], remaining: float, deadline: float,
    ) -> tuple[StepResult, bool]:
        now = self._now()
        started = time.monotonic()
        with self._db.transaction():
            step_id = self._runs.start_step(
                run_id=run.id, step_index=index, name=name, tool=step.tool, args=rendered, now=now)
        tool_timeout: float | None
        if step.tool == "run_script":
            tool_timeout = (None if step.args.name not in policy.scripts
                            else self._script_timeout(policy, step))
            coroutine = self._execute_script(policy, step, rendered)
        else:
            tool_timeout = parse_duration(policy.defaults.systemctl_timeout).total_seconds()
            coroutine = self._execute_systemctl(policy, step, rendered)
        limit = remaining if tool_timeout is None else min(remaining, tool_timeout)
        chain_timed_out = False
        try:
            result = await asyncio.wait_for(coroutine, timeout=max(0.001, limit))
        except TimeoutError:
            result = StepResult(status="failed", error="timeout")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            result = StepResult(status="failed", error=redact_text(f"{type(exc).__name__}: {exc}"))
        result = StepResult(
            status=result.status, exit_code=result.exit_code, stdout_tail=result.stdout_tail,
            stderr_tail=result.stderr_tail, error=result.error,
            duration_ms=max(0, int((time.monotonic() - started) * 1000)))
        if result.error == "timeout" and (tool_timeout is None or remaining <= tool_timeout):
            chain_timed_out = True
        finished = self._now()
        with self._db.transaction():
            self._runs.finish_step(
                step_id, status=result.status, now=finished, exit_code=result.exit_code,
                stdout_tail=result.stdout_tail, stderr_tail=result.stderr_tail, error=result.error,
                duration_ms=result.duration_ms)
            self._audit_step(run, def_type, def_id, step, index, name, rendered,
                             "ok" if result.status == "succeeded" else "error",
                             _step_detail(result), finished)
        return result, chain_timed_out

    def _run_notify(
        self, run: Run, def_type: str, def_id: str, step: RuleStep, index: int, name: str, rendered: dict[str, Any],
    ) -> tuple[bool, StepResult]:
        now = self._now()
        started = time.monotonic()
        text = str(rendered.get("text", ""))[:NOTIFY_LIMIT]
        severity = rendered.get("severity", "info")
        requested = rendered.get("channels")
        channels = list(requested) if requested is not None else ["desktop", "telegram"]
        with self._db.transaction():
            step_id = self._runs.start_step(
                run_id=run.id, step_index=index, name=name, tool=step.tool, args=rendered, now=now)
            enqueued = False
            if "desktop" in channels and self._desktop_enabled():
                if self._outbox.enqueue(channel="desktop", payload={"text": text, "severity": severity},
                                        now=now) is not None:
                    enqueued = True
            if "telegram" in channels and self._telegram_enabled():
                if self._outbox.enqueue(channel="telegram", payload={"text": text}, now=now) is not None:
                    enqueued = True
            duration = max(0, int((time.monotonic() - started) * 1000))
            self._runs.finish_step(step_id, status="succeeded", now=now, duration_ms=duration)
            self._audit_step(run, def_type, def_id, step, index, name, rendered, "ok",
                             "queued" if enqueued else "no channels", now)
        return enqueued, StepResult(status="succeeded", duration_ms=duration)

    # --- tools ---------------------------------------------------------------

    def _script_timeout(self, policy: PolicyConfig, step: RuleStep) -> float:
        script = policy.scripts.get(step.args.name)
        if script is None:
            return 0.0
        value = step.args.timeout if step.args.timeout is not None else script.timeout
        return parse_duration(value).total_seconds()

    async def _execute_script(
        self, policy: PolicyConfig, step: RuleStep, rendered: dict[str, Any],
    ) -> StepResult:
        script = policy.scripts.get(step.args.name)
        if script is None:
            return StepResult(status="failed", error=f"скрипт «{step.args.name}» не найден")
        path = (self._config_dir / script.path).resolve()
        timeout = self._script_timeout(policy, step)
        timeout_seconds = int(timeout)
        unit = _new_rule_unit()
        argv = systemd_run_argv(
            properties=script_properties(script, timeout_seconds), working_directory=path.parent,
            argv=[str(path), *rendered["args"]], unit=unit)
        outcome = await self._execute(
            argv, timeout_seconds=timeout_seconds,
            max_output=policy.defaults.step_max_output_bytes, grace_seconds=0.0, unit=unit)
        return _outcome_result(outcome)

    async def _execute_systemctl(
        self, policy: PolicyConfig, step: RuleStep, rendered: dict[str, Any],
    ) -> StepResult:
        unit, action, scope = rendered["unit"], rendered["action"], rendered["scope"]
        allowed = next((entry for entry in policy.systemctl
                        if entry.unit == unit and entry.scope == scope and action in entry.actions), None)
        if allowed is None:
            return StepResult(status="failed", error=f"systemctl {action} {unit} (scope {scope}) is not allowed")
        if allowed.sudo:
            argv = ["sudo", "-n", SYSTEMCTL, *(["--user"] if scope == "user" else []), action, unit]
        else:
            argv = ["systemctl", *(["--user"] if scope == "user" else []), action, unit]
        timeout_seconds = max(1, int(parse_duration(policy.defaults.systemctl_timeout).total_seconds()))
        outcome = await self._execute(
            argv, timeout_seconds=timeout_seconds,
            max_output=policy.defaults.step_max_output_bytes, grace_seconds=0.0, unit=None)
        return _outcome_result(outcome)

    # --- helpers -------------------------------------------------------------

    def _skip_remaining(
        self, run: Run, def_type: str, def_id: str, steps: list[RuleStep], start: int, reason: str,
    ) -> None:
        now = self._now()
        with self._db.transaction():
            for index in range(start, len(steps)):
                step = steps[index]
                name = step_name(step, index)
                self._runs.insert_step(
                    run_id=run.id, step_index=index, name=name, tool=step.tool, args=None,
                    status="skipped", now=now)
                self._audit_step(run, def_type, def_id, step, index, name, None, "skipped", reason, now)

    def _audit_step(
        self, run: Run, def_type: str, def_id: str, step: RuleStep, index: int, name: str,
        args: dict[str, Any] | None, result: str, detail: str | None, now: datetime,
    ) -> None:
        target = name
        if step.tool == "run_script":
            target = step.args.name
        elif step.tool == "systemctl":
            target = step.args.unit
        self._audit.write(
            actor=def_type, actor_id=def_id, action=f"{def_type}.{step.tool}", target=target,
            args=redact_details(args) if args is not None else {}, result=result,
            detail=detail, run_id=run.id)

    def _enqueue_notice(self, text: str, severity: str, now: datetime) -> bool:
        posted = False
        if self._desktop_enabled():
            if self._outbox.enqueue(channel="desktop", payload={"text": text, "severity": severity},
                                    now=now) is not None:
                posted = True
        if self._telegram_enabled():
            if self._outbox.enqueue(channel="telegram", payload={"text": text}, now=now) is not None:
                posted = True
        return posted


def _step_context(
    status: str, *, exit_code: int | None = None, stdout_tail: str | None = None,
    stderr_tail: str | None = None, error: str | None = None, duration_ms: int | None = None,
) -> dict[str, Any]:
    return {"status": status, "exit_code": exit_code, "stdout_tail": stdout_tail,
            "stderr_tail": stderr_tail, "error": error, "duration_ms": duration_ms}


def _step_detail(result: StepResult) -> str:
    if result.error is not None:
        return result.error
    if result.exit_code is not None:
        return f"exit={result.exit_code}"
    return "ok"


def _outcome_result(outcome: ManualOutcome) -> StepResult:
    if outcome.error is not None:
        error = redact_text(outcome.error)
        return StepResult(status="failed", exit_code=outcome.exit_code, stdout_tail=outcome.stdout,
                          stderr_tail=outcome.stderr, error=error)
    if outcome.timed_out:
        return StepResult(status="failed", exit_code=outcome.exit_code, stdout_tail=outcome.stdout,
                          stderr_tail=outcome.stderr, error="timeout")
    if outcome.exit_code == 0:
        return StepResult(status="succeeded", exit_code=0, stdout_tail=outcome.stdout,
                          stderr_tail=outcome.stderr, error=None)
    return StepResult(status="failed", exit_code=outcome.exit_code, stdout_tail=outcome.stdout,
                      stderr_tail=outcome.stderr, error=f"exit {outcome.exit_code}")
