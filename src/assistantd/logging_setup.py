"""Structured logs (spec §12.3): one JSON object per line on stdout, for journald to take in.

Secrets never reach this module: the callers keep tokens out of what they log (see the channels).
"""

import json
import logging
import sys
from datetime import datetime, timezone

from .timeutil import format_utc

_OPTIONAL = ("run_id", "def_id", "monitor_id")


class JsonFormatter(logging.Formatter):
    """A log record as one JSON line: ts, level, component, event, msg, then the optional keys."""

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, object] = {
            "ts": format_utc(datetime.now(timezone.utc)),
            "level": record.levelname,
            "component": record.name.removeprefix("assistantd."),
            "event": getattr(record, "event", ""),
            "msg": record.getMessage(),
        }
        for name in _OPTIONAL:
            value = getattr(record, name, None)
            if value is not None:
                out[name] = value
        if record.exc_info:
            out["error"] = self.formatException(record.exc_info)
        return json.dumps(out, ensure_ascii=False, default=str)


def configure_logging(level: str = "INFO") -> None:
    """Send the logs to stdout as JSON; the noisy libraries keep to warnings."""
    logging.basicConfig(level=level, stream=sys.stdout, force=True)
    formatter = JsonFormatter()
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)
    for name in ("aiogram", "aiohttp"):
        logging.getLogger(name).setLevel(logging.WARNING)
