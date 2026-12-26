"""When a job fires next (spec §5.5): cron in the job timezone, fixed intervals from a stored
anchor, and one-off moments. All results are timezone-aware UTC datetimes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo

from croniter import croniter

from ..config.jobs import AtSchedule, EverySchedule, JobConfig
from ..timeutil import parse_duration


def job_timezone(name: str) -> tzinfo:
    """The job's timezone: the system zone for `system`, otherwise the named IANA zone."""
    if name == "system":
        local = datetime.now().astimezone().tzinfo
        return local if local is not None else UTC
    return ZoneInfo(name)


def parse_at(value: str, tz: tzinfo) -> datetime:
    """An `at` schedule moment in UTC; a naive timestamp is read in the job's timezone."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(UTC)


def _cron_next(expr: str, after_local: datetime) -> datetime:
    return croniter(expr, after_local).get_next(datetime)


def next_after(job: JobConfig, after: datetime, *, anchor_at: datetime | None = None) -> datetime | None:
    """The first scheduled moment strictly after `after` (UTC), or None for a spent `at` job."""
    tz = job_timezone(job.timezone)
    schedule = job.schedule
    if isinstance(schedule, str):
        return _cron_next(schedule, after.astimezone(tz)).astimezone(UTC)
    if isinstance(schedule, EverySchedule):
        if anchor_at is None:
            return None                       # the service sets the anchor before asking
        interval = parse_duration(schedule.every)
        elapsed = after - anchor_at
        steps = 1
        if elapsed >= interval:
            steps = elapsed // interval + 1
        candidate = anchor_at + steps * interval
        while candidate <= after:             # rounding guard; at most one extra turn
            steps += 1
            candidate = anchor_at + steps * interval
        return candidate.astimezone(UTC)
    moment = parse_at(schedule.at, tz)
    return moment if moment > after else None


def prev_at_or_before(job: JobConfig, instant: datetime, *, anchor_at: datetime | None = None) -> datetime | None:
    """The last scheduled moment at or before `instant` (UTC), or None when there is none."""
    tz = job_timezone(job.timezone)
    schedule = job.schedule
    if isinstance(schedule, str):
        # get_prev is strict, so step one second past the instant to include a moment on it.
        local = instant.astimezone(tz) + timedelta(seconds=1)
        return croniter(schedule, local).get_prev(datetime).astimezone(UTC)
    if isinstance(schedule, EverySchedule):
        if anchor_at is None:
            return None
        interval = parse_duration(schedule.every)
        if instant < anchor_at + interval:
            return None
        steps = (instant - anchor_at) // interval
        if steps < 1:
            return None
        return (anchor_at + steps * interval).astimezone(UTC)
    moment = parse_at(schedule.at, tz)
    return moment if moment <= instant else None


def occurrences_from(
    job: JobConfig, first: datetime, *, anchor_at: datetime | None, limit: int,
) -> list[datetime]:
    """Scheduled moments starting at `first`, at most `limit` of them (the caller bounds the end)."""
    out: list[datetime] = []
    current: datetime | None = first
    while current is not None and len(out) < limit:
        out.append(current)
        current = next_after(job, current, anchor_at=anchor_at)
    return out


def schedule_key(job: JobConfig) -> str:
    """Identity of a job's schedule; a changed key resets the persisted next moment (and anchor)."""
    if isinstance(job.schedule, str):
        schedule: object = job.schedule
    else:
        schedule = job.schedule.model_dump(mode="json")
    return json.dumps(
        {"schedule": schedule, "timezone": job.timezone, "enabled": job.enabled},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"))
