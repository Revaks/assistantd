from datetime import datetime, timedelta, timezone

import pytest

from assistantd import __version__
from assistantd.timeutil import (
    format_utc,
    parse_duration,
    parse_reminder_due,
    parse_utc,
    utc_now,
)


def test_version_is_declared():
    assert __version__ == "0.1.0"


def test_parse_duration_units():
    assert parse_duration("30s") == timedelta(seconds=30)
    assert parse_duration("2h") == timedelta(hours=2)
    assert parse_duration("0s") == timedelta(0)
    assert parse_duration("1d") == timedelta(days=1)


@pytest.mark.parametrize("bad", ["30", "1.5h", "-5m", "5x", "", " 30s", "30s ", "30S", None, 30,
                                 "999999999999999999999d", "1000000000000000000000000000000s"])
def test_parse_duration_rejects_bad_format(bad):
    with pytest.raises(ValueError):
        parse_duration(bad)


@pytest.mark.parametrize("value, expected", [
    ("106751991d", timedelta(days=106751991)),
    ("2562047h", timedelta(hours=2562047)),
])
def test_parse_duration_still_accepts_long_but_representable_durations(value, expected):
    assert parse_duration(value) == expected


def test_parse_reminder_due_relative():
    now = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
    assert parse_reminder_due(at=None, in_="30m", now=now) == now + timedelta(minutes=30)


def test_parse_reminder_due_naive_at_uses_local_tz():
    now = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
    due = parse_reminder_due(at="2026-12-19T12:00:00", in_=None, now=now,
                             local_tz=timezone(timedelta(hours=3)))
    assert due == datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)


def test_parse_reminder_due_requires_exactly_one():
    now = datetime(2026, 12, 19, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        parse_reminder_due(at=None, in_=None, now=now)
    with pytest.raises(ValueError):
        parse_reminder_due(at="2026-12-19T10:00:00Z", in_="30m", now=now)


def test_parse_reminder_due_with_offset_is_converted_to_utc():
    now = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
    due = parse_reminder_due(at="2026-12-19T12:00:00+03:00", in_=None, now=now)
    assert due == datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
    assert due.tzinfo == timezone.utc


def test_parse_reminder_due_rejects_malformed_schedule():
    now = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        parse_reminder_due(at="tomorrow at noon", in_=None, now=now)
    with pytest.raises(ValueError):
        parse_reminder_due(at=None, in_="30x", now=now)


@pytest.mark.parametrize("too_long", ["106751991d", "999999999d"])
def test_parse_reminder_due_says_when_a_duration_does_not_fit_after_now(too_long):
    now = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError) as caught:
        parse_reminder_due(at=None, in_=too_long, now=now)
    assert str(caught.value) == "duration is too large"


@pytest.mark.parametrize("at", ["9999-12-31T23:30:00-01:00", "0001-01-01T00:30:00+02:00"])
def test_parse_reminder_due_says_when_a_moment_does_not_exist_in_utc(at):
    now = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError) as caught:
        parse_reminder_due(at=at, in_=None, now=now)
    assert str(caught.value) == "the moment does not fit the calendar"


@pytest.mark.parametrize("bad", ["tomorrow", "tomorrow at noon", "2026-13-45T10:00:00Z", "10:00", ""])
def test_parse_reminder_due_says_what_it_expected_and_never_what_it_was_given(bad):
    now = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError) as caught:
        parse_reminder_due(at=bad, in_=None, now=now)
    assert str(caught.value) == "expected an ISO timestamp like 2026-12-19T10:00:00Z"


def test_utc_format_roundtrip_keeps_milliseconds():
    dt = datetime(2026, 12, 19, 9, 30, 0, 123000, tzinfo=timezone.utc)
    assert format_utc(dt) == "2026-12-19T09:30:00.123Z"
    assert parse_utc("2026-12-19T09:30:00.123Z") == dt


def test_format_utc_converts_offset_and_drops_sub_millisecond_precision():
    dt = datetime(2026, 12, 19, 12, 30, 0, 123999, tzinfo=timezone(timedelta(hours=3)))
    assert format_utc(dt) == "2026-12-19T09:30:00.123Z"


def test_format_utc_rejects_naive_datetime():
    with pytest.raises(ValueError):
        format_utc(datetime(2026, 12, 19, 9, 30))


def test_parse_utc_rejects_naive_and_malformed_values():
    with pytest.raises(ValueError):
        parse_utc("2026-12-19T09:30:00")
    with pytest.raises(ValueError):
        parse_utc("yesterday")
    with pytest.raises((ValueError, TypeError)):
        parse_utc(None)


def test_parse_utc_normalizes_offset_to_utc():
    dt = parse_utc("2026-12-19T12:30:00+03:00")
    assert dt == datetime(2026, 12, 19, 9, 30, tzinfo=timezone.utc)
    assert dt.tzinfo == timezone.utc


def test_utc_now_is_aware_utc():
    now = utc_now()
    assert now.tzinfo is not None and now.utcoffset() == timedelta(0)
