"""Job service (spec §5.5, §9.1): schedule state, misfire policies, manual runs, job views.

The next scheduled moment is kept in the `meta` table with the identity of the schedule it was
computed from; an interval job's anchor lives in `definition_state.anchor_at`. On a reload with
an unchanged schedule both survive, so a restart computes exactly which firings were missed and
applies the job's misfire policy to them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

from ..audit import AuditLogger
from ..config.jobs import EverySchedule, JobConfig, effective_job_timeout
from ..config.loader import ConfigSnapshot
from ..config.models import PolicyConfig
from ..config.rules import step_name
from ..store.db import Database
from ..store.definitions import DefinitionStateRepo
from ..store.meta import MetaRepo
from ..store.runs import Run, RunRepo
from ..timeutil import format_utc, parse_duration, utc_now
from .schedule import next_after, prev_at_or_before, schedule_key

log = logging.getLogger(__name__)

JOB_DEF_TYPE = "job"
FINISHED_RUN_STATUSES = ("succeeded", "failed", "cancelled", "dry_run", "interrupted")


class JobNotFoundError(Exception):
    """No job with this id in the current configuration."""


class JobDisabledError(Exception):
    """The job is disabled in jobs.yaml (`enabled: false`)."""


class JobOverlapError(Exception):
    """A run of the same job is still queued or running."""


def job_fingerprint(job: JobConfig) -> str:
    """Stable identity of a job's behavior; `enabled` is operational, like for rules."""
    data = job.model_dump(mode="json")
    data.pop("enabled", None)
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _from_snapshot(snapshot: ConfigSnapshot) -> tuple[PolicyConfig, dict[str, JobConfig]]:
    return snapshot.policy, {job.id: job for job in snapshot.jobs}


def _meta_key(job_id: str) -> str:
    return f"job_schedule:{job_id}"


class JobService:
    """DueHandler for the scheduler, plus the manual-run entry point of API/Telegram/LLM."""

    def __init__(
        self,
        *,
        db: Database,
        snapshot: ConfigSnapshot,
        audit: AuditLogger,
        meta: MetaRepo | None = None,
        definitions: DefinitionStateRepo | None = None,
        runs: RunRepo | None = None,
        on_run: Callable[[], None] = lambda: None,
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._db = db
        self._audit = audit
        self._meta = meta if meta is not None else MetaRepo(db)
        self._definitions = definitions if definitions is not None else DefinitionStateRepo(db)
        self._runs = runs if runs is not None else RunRepo(db)
        self._on_run = on_run
        self._now = now
        self._policy, self._config = _from_snapshot(snapshot)
        self._next: dict[str, datetime | None] = {}

    # --- configuration -------------------------------------------------------

    def prepare(self, now: datetime) -> None:
        """Startup: restore each job's next moment (in the past after downtime) or compute it."""
        self._initialise(now)

    def reload(self, snapshot: ConfigSnapshot, now: datetime) -> None:
        """Take the new jobs; an unchanged schedule keeps its next moment and anchor."""
        removed = [job_id for job_id in self._config if job_id not in {job.id for job in snapshot.jobs}]
        self._policy, self._config = _from_snapshot(snapshot)
        self._initialise(now)
        if removed:
            with self._db.transaction():
                for job_id in removed:
                    self._meta.delete(_meta_key(job_id))
                    self._next.pop(job_id, None)

    def _initialise(self, now: datetime) -> None:
        with self._db.transaction():
            self._next = {}
            for job in self._config.values():
                key = schedule_key(job)
                stored = self._read_state(job.id)
                anchor = self._anchor_for(job, now, reset=stored is not None and stored[0] != key)
                if stored is not None and stored[0] == key:
                    next_at = stored[1]
                else:
                    next_at = next_after(job, now, anchor_at=anchor)
                    self._write_state(job.id, key, next_at)
                self._next[job.id] = next_at

    def _anchor_for(self, job: JobConfig, now: datetime, *, reset: bool) -> datetime | None:
        if not isinstance(job.schedule, EverySchedule):
            state = self._definitions.get(JOB_DEF_TYPE, job.id)
            return None if state is None else state.anchor_at
        if reset:
            self._definitions.set_anchor(JOB_DEF_TYPE, job.id, when=now)
            return now
        return self._definitions.ensure_anchor(JOB_DEF_TYPE, job.id, when=now)

    def _read_state(self, job_id: str) -> tuple[str, datetime | None] | None:
        raw = self._meta.get(_meta_key(job_id))
        if raw is None:
            return None
        try:
            document = json.loads(raw)
            from ..timeutil import parse_utc

            next_raw = document["next"]
            return str(document["key"]), None if next_raw is None else parse_utc(next_raw)
        except (ValueError, KeyError, TypeError):
            return None

    def _write_state(self, job_id: str, key: str, next_at: datetime | None) -> None:
        self._meta.set(_meta_key(job_id), json.dumps(
            {"key": key, "next": None if next_at is None else format_utc(next_at)},
            separators=(",", ":")))

    # --- scheduling ----------------------------------------------------------

    def next_due(self) -> datetime | None:
        dues = [self._next[job.id] for job in self._config.values()
                if job.enabled and self._next.get(job.id) is not None]
        return min(dues) if dues else None

    async def fire_due(self, now: datetime, *, at_start: bool = False) -> None:
        """Fire every job whose moment has come, applying the misfire policy (spec §5.5, §9.1).

        `at_start` is accepted for symmetry with the startup reconciliation; the grace rule is
        the same at startup and in running: a lateness within `job_misfire_grace` is an ordinary
        delay, anything older is a misfire.
        """
        for job in list(self._config.values()):
            if not job.enabled:
                continue
            if self._fire_job(job, now):
                self._on_run()

    def _fire_job(self, job: JobConfig, now: datetime) -> bool:
        """Process one job's due firings in one transaction; True when a run was queued."""
        created = False
        with self._db.transaction():
            first = self._next.get(job.id)
            if first is None or first > now:
                return False
            anchor = self._anchor_of(job.id)
            last = prev_at_or_before(job, now, anchor_at=anchor)
            if last is None:
                last = first
            grace = parse_duration(self._policy.defaults.job_misfire_grace)
            misfire = (now - first) > grace
            new_next = next_after(job, last, anchor_at=anchor)
            active = self._runs.active_for(JOB_DEF_TYPE, job.id)
            if active is not None:
                self._audit.write(
                    actor=JOB_DEF_TYPE, actor_id=job.id, action="job.overlap_skipped", target=job.id,
                    args={"scheduled_for": format_utc(first), "last_scheduled_for": format_utc(last)},
                    result="skipped", detail=f"run {active.id} is {active.status}")
            elif not misfire:
                current: datetime | None = first
                while current is not None and current <= now:
                    created = self._create_run(
                        job, scheduled_for=current, now=now, trigger="schedule", misfire=False,
                        actor=JOB_DEF_TYPE, actor_id=job.id) is not None or created
                    current = next_after(job, current, anchor_at=anchor)
            elif job.misfire == "skip":
                self._audit.write(
                    actor=JOB_DEF_TYPE, actor_id=job.id, action="job.misfire_skipped", target=job.id,
                    args={"first_scheduled_for": format_utc(first),
                          "last_scheduled_for": format_utc(last)},
                    result="skipped", detail=f"policy=skip missed {format_utc(first)}")
            elif job.misfire == "run_once":
                created = self._create_run(
                    job, scheduled_for=last, now=now, trigger="schedule", misfire=True,
                    actor=JOB_DEF_TYPE, actor_id=job.id) is not None
                self._audit.write(
                    actor="system", actor_id=job.id, action="job.misfire_run_once", target=job.id,
                    args={"first_scheduled_for": format_utc(first),
                          "scheduled_for": format_utc(last)},
                    result="ok", detail=f"policy=run_once scheduled_for={format_utc(last)}")
            else:  # catch_up_all
                limit = max(0, int(self._policy.defaults.job_max_catch_up))
                current = first
                made = 0
                final: datetime | None = None
                while current is not None and current <= now and made < limit:
                    if self._create_run(
                        job, scheduled_for=current, now=now, trigger="schedule", misfire=True,
                        actor=JOB_DEF_TYPE, actor_id=job.id) is not None:
                        made += 1
                        created = True
                    final = current
                    current = next_after(job, current, anchor_at=anchor)
                self._audit.write(
                    actor="system", actor_id=job.id, action="job.misfire_catch_up", target=job.id,
                    args={"first_scheduled_for": format_utc(first),
                          "last_scheduled_for": format_utc(last), "created": made},
                    result="ok", detail=f"policy=catch_up_all created={made}")
                if current is not None and current <= now:
                    self._audit.write(
                        actor=JOB_DEF_TYPE, actor_id=job.id, action="job.misfire_skipped", target=job.id,
                        args={"first_scheduled_for": format_utc(current),
                              "last_scheduled_for": format_utc(last)},
                        result="skipped",
                        detail=f"policy=catch_up_all limit={limit} remaining from {format_utc(current)}")
            self._next[job.id] = new_next
            self._write_state(job.id, schedule_key(job), new_next)
        return created

    def _anchor_of(self, job_id: str) -> datetime | None:
        state = self._definitions.get(JOB_DEF_TYPE, job_id)
        return None if state is None else state.anchor_at

    # --- manual runs -----------------------------------------------------------

    def get_job(self, job_id: str) -> JobConfig | None:
        return self._config.get(job_id)

    def run_manually(
        self, job_id: str, *, actor: str, actor_id: str | None = None,
        now: datetime | None = None, confirmation_id: int | None = None,
    ) -> str:
        """Queue a manual run (`trigger_type = manual`); raises on unknown/disabled/overlap."""
        moment = self._now() if now is None else now
        with self._db.transaction():
            job = self._config.get(job_id)
            if job is None:
                raise JobNotFoundError(f"job «{job_id}» не найден")
            if not job.enabled:
                raise JobDisabledError(f"job «{job_id}» отключён в конфигурации (jobs.yaml)")
            active = self._runs.active_for(JOB_DEF_TYPE, job_id)
            if active is not None:
                raise JobOverlapError(f"job «{job_id}» уже выполняется (run {active.id})")
            run_id = self._create_run(
                job, scheduled_for=moment, now=moment, trigger="manual", misfire=False,
                actor=actor, actor_id=actor_id, confirmation_id=confirmation_id)
            if run_id is None:
                raise JobOverlapError(f"job «{job_id}» уже выполняется")
        self._on_run()
        return run_id

    def _create_run(
        self, job: JobConfig, *, scheduled_for: datetime, now: datetime, trigger: str,
        misfire: bool, actor: str, actor_id: str | None, confirmation_id: int | None = None,
    ) -> str | None:
        dedup_key = f"job:{job.id}:{format_utc(scheduled_for)}" if trigger == "schedule" else None
        params: dict[str, Any] = {
            "event": {
                "job_id": job.id,
                "trigger": trigger,
                "scheduled_for": format_utc(scheduled_for),
            },
            "job_hash": job_fingerprint(job),
            "scheduled_for": format_utc(scheduled_for),
            "misfire": misfire,
        }
        if confirmation_id is not None:
            params["confirmation_id"] = confirmation_id
        run_id = self._runs.create(
            def_type=JOB_DEF_TYPE, def_id=job.id, trigger_type=trigger, dedup_key=dedup_key,
            status="queued", params=params, created_at=now)
        if run_id is not None:
            self._audit.write(
                actor=actor, actor_id=actor_id, action="job.queued", target=job.id,
                args={"scheduled_for": format_utc(scheduled_for), "trigger": trigger,
                      "misfire": misfire},
                result="ok", detail=f"run {run_id}", run_id=run_id)
        return run_id

    def run_timeout_seconds(self, job_id: str) -> float:
        """How long a manual-run summary may wait: the job's own timeout plus a grace minute."""
        job = self._config.get(job_id)
        if job is None:
            raise JobNotFoundError(f"job «{job_id}» не найден")
        return effective_job_timeout(job, self._policy) + 60.0

    async def wait_run(self, run_id: str, *, timeout: float) -> Run | None:
        """Wait until a run finishes (used for the `/run <job>` summary in Telegram)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        while True:
            run = self._runs.get(run_id)
            if run is None or run.status in FINISHED_RUN_STATUSES:
                return run
            if loop.time() >= deadline:
                return run
            await asyncio.sleep(0.05)

    # --- views -----------------------------------------------------------------

    def views(self) -> list[dict[str, Any]]:
        return [self._view(job) for job in self._config.values()]

    def get_view(self, job_id: str) -> dict[str, Any] | None:
        job = self._config.get(job_id)
        return None if job is None else self._view(job)

    def _view(self, job: JobConfig) -> dict[str, Any]:
        data = job.model_dump(mode="json")
        data["timeout"] = (job.timeout if job.timeout is not None
                           else self._policy.defaults.chain_timeout)
        data["steps"] = [
            {"name": step_name(step, index), "tool": step.tool, "on_error": step.on_error,
             "args": step.args.model_dump(mode="json")}
            for index, step in enumerate(job.steps)
        ]
        data["timeout_seconds"] = effective_job_timeout(job, self._policy)
        state = self._definitions.get(JOB_DEF_TYPE, job.id)
        active = self._runs.active_for(JOB_DEF_TYPE, job.id)
        last_runs = self._runs.list(limit=1, def_type=JOB_DEF_TYPE, def_id=job.id)
        last = last_runs[0] if last_runs else None
        data.update({
            "next_scheduled_at": (None if self._peek_next(job) is None else format_utc(self._peek_next(job))),  # type: ignore[arg-type]
            "anchor_at": (None if state is None or state.anchor_at is None else format_utc(state.anchor_at)),
            "last_run_at": (None if state is None or state.last_run_at is None
                            else format_utc(state.last_run_at)),
            "consecutive_failures": state.consecutive_failures if state is not None else 0,
            "active_run_id": active.id if active is not None else None,
            "running": active is not None,
            "last_run_id": last.id if last is not None else None,
            "last_run_status": last.status if last is not None else None,
            "last_run_error": last.error if last is not None else None,
        })
        return data

    def _peek_next(self, job: JobConfig) -> datetime | None:
        if job.id in self._next:
            return self._next[job.id]
        return next_after(job, self._now(), anchor_at=self._anchor_of(job.id))
