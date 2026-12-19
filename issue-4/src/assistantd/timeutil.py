import re
from datetime import UTC, datetime, timedelta


def stamp(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError('timezone required')
    return value.astimezone(UTC).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def duration(value: str) -> timedelta:
    match = re.fullmatch(r'([0-9]+)([smhd])', value)
    if not match:
        raise ValueError('expected duration like 15m')
    return timedelta(seconds=int(match[1]) * dict(s=1, m=60, h=3600, d=86400)[match[2]])


def parse_duration(value: str) -> int:
    return int(duration(value).total_seconds())
