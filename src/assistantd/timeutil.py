"""Time helpers. Every datetime here is timezone-aware UTC unless the name says otherwise."""

import re
from datetime import UTC, datetime, timedelta, tzinfo

_DURATION = re.compile(r"([0-9]+)([smhd])")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def utc_now() -> datetime:
    return datetime.now(UTC)


def format_utc(value: datetime) -> str:
    """ISO 8601 UTC with milliseconds and a trailing Z, e.g. 2026-12-19T09:30:00.000Z."""
    if value.utcoffset() is None:
        raise ValueError("timezone required")
    value = value.astimezone(UTC)
    return (
        f"{value.year:04d}-{value.month:02d}-{value.day:02d}T"
        f"{value.hour:02d}:{value.minute:02d}:{value.second:02d}.{value.microsecond // 1000:03d}Z"
    )


def parse_utc(value: str) -> datetime:
    value = _text(value)
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("timestamp must carry a UTC offset")
    return parsed.astimezone(UTC)


def parse_duration(value: str) -> timedelta:
    match = _DURATION.fullmatch(_text(value))
    if not match:
        raise ValueError("expected duration like 15m")
    try:
        return timedelta(seconds=int(match[1]) * _UNIT_SECONDS[match[2]])
    except OverflowError:
        raise ValueError("duration is too large") from None


def parse_reminder_due(
    *,
    at: str | None,
    in_: str | None,
    now: datetime,
    local_tz: tzinfo | None = None,
) -> datetime:
    """The due moment of a reminder given as an ISO timestamp or a duration from now."""
    if (at is None) == (in_ is None):
        raise ValueError("expected exactly one of 'at' or 'in'")
    if in_ is not None:
        try:
            return now + parse_duration(in_)
        except OverflowError:
            # It fits a timedelta, but not a date after `now`.
            raise ValueError("duration is too large") from None
    try:
        due = datetime.fromisoformat(_text(at))
    except ValueError:
        # Our own wording: Python's quotes the value it was given, and differs between versions.
        raise ValueError("expected an ISO timestamp like 2026-12-19T10:00:00Z") from None
    if due.tzinfo is None:
        due = due.replace(tzinfo=local_tz or datetime.now().astimezone().tzinfo)
    try:
        return due.astimezone(UTC)
    except OverflowError:
        # It exists where it was said, at the very edge of the calendar, but not in UTC.
        raise ValueError("the moment does not fit the calendar") from None


def _text(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("expected a string")
    return value


# Names used by the pre-plan reminder slice (legacy_store.py, daemon.py); they go with it.
stamp = format_utc
duration = parse_duration
