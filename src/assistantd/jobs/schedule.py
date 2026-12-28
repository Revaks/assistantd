"""When a job fires next (spec §5.5): cron in the job timezone, fixed intervals from a stored
anchor, and one-off moments. All results are timezone-aware UTC datetimes."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter
from dateutil.tz import gettz

from ..config.jobs import AtSchedule, EverySchedule, JobConfig
from ..timeutil import parse_duration

SYSTEM_ZONE_FILE = Path("/etc/localtime")


def job_timezone(name: str) -> tzinfo:
    """The job's timezone: the system zone for `system`, otherwise the named IANA zone."""
    if name != "system":
        return ZoneInfo(name)
    # datetime.now().astimezone().tzinfo only captures today's offset. Read the
    # actual timezone rules instead, so future dates keep the right DST offset.
    override = os.environ.get("TZ")
    if override is not None:
        override = override.removeprefix(":")
        if not override:
            return UTC
        if not os.path.isabs(override):
            try:
                return ZoneInfo(override)
            except ZoneInfoNotFoundError:
                # POSIX TZ strings (for example UTC0) are not IANA zone names.
                zone = gettz(override)
                if zone is None:
                    raise ValueError(f"unknown system timezone '{override}'") from None
                return zone
        with open(override, "rb") as handle:
            return ZoneInfo.from_file(handle)
    try:
        with SYSTEM_ZONE_FILE.open("rb") as handle:
            return ZoneInfo.from_file(handle)
    except FileNotFoundError:
        # On Linux, an absent /etc/localtime means UTC.
        return UTC


def parse_at(value: str, tz: tzinfo) -> datetime:
    """An `at` schedule moment in UTC; a naive timestamp is read in the job's timezone."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(UTC)


def _cron_moment(expr: str, instant: datetime, tz: tzinfo, *, forward: bool) -> datetime:
    """Find a cron wall-clock minute, then convert it to an actual UTC occurrence.

    croniter's DST adjustment differs across versions and can shift even unambiguous
    hours. Iterate naive local minutes instead: skip nonexistent spring-forward
    minutes and choose the first occurrence of a repeated autumn minute.
    """
    aware = instant.astimezone(tz)
    local = aware.replace(tzinfo=None)
    if not forward:
        if aware.fold:
            # During the second copy of a repeated interval, a wall-clock minute
            # later than the current local time may already have fired in its first copy.
            first_offset = aware.replace(fold=0).utcoffset()
            second_offset = aware.utcoffset()
            if first_offset is not None and second_offset is not None:
                local += first_offset - second_offset
        # get_prev is strict. Include the current minute without accidentally
        # rounding up to the following minute when instant has fractional seconds.
        local = local.replace(second=0, microsecond=0) + timedelta(seconds=1)
    iterator = croniter(expr, local)
    while True:
        candidate = iterator.get_next(datetime) if forward else iterator.get_prev(datetime)
        occurrence = candidate.replace(tzinfo=tz, fold=0).astimezone(UTC)
        if occurrence.astimezone(tz).replace(tzinfo=None) != candidate:
            continue  # no such wall-clock minute on this date
        if (forward and occurrence > instant) or (not forward and occurrence <= instant):
            return occurrence


def next_after(job: JobConfig, after: datetime, *, anchor_at: datetime | None = None) -> datetime | None:
    """The first scheduled moment strictly after `after` (UTC), or None for a spent `at` job."""
    tz = job_timezone(job.timezone)
    schedule = job.schedule
    if isinstance(schedule, str):
        return _cron_moment(schedule, after, tz, forward=True)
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
        return _cron_moment(schedule, instant, tz, forward=False)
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
