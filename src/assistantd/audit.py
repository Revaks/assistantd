"""Audit log: each recorded action leaves one row, with secret-looking arguments redacted."""

import json
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from .store.db import Database
from .timeutil import format_utc, utc_now

_SECRET_KEY = re.compile(r"token|password|secret|api_key", re.IGNORECASE)
_SECRET_VALUE = re.compile(r"(?:bot)?\d{6,}:[A-Za-z0-9_-]{20,}|Bearer\s+\S+|[A-Za-z0-9_-]{32,}")
REDACTED = "***"


def redact_text(text: str) -> str:
    """Secret-looking substrings in free text (bot tokens, Bearer, long tokens) become `***`."""
    return _SECRET_VALUE.sub(REDACTED, text)


def redact_args(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: REDACTED if isinstance(key, str) and _SECRET_KEY.search(key) else redact_args(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_args(item) for item in value]
    return value


class AuditLogger:
    def __init__(self, db: Database, now_fn: Callable[[], datetime] = utc_now) -> None:
        self._db = db
        self._now = now_fn

    def write(
        self,
        *,
        actor: str,
        actor_id: str | None = None,
        action: str,
        target: str | None = None,
        args: Any = None,
        result: str,
        detail: str | None = None,
        run_id: str | None = None,
    ) -> None:
        """Insert one audit_log row; joins the caller's transaction when there is one."""
        redacted = json.dumps(redact_args(args or {}), ensure_ascii=False, separators=(",", ":"))
        self._db.conn.execute(
            "INSERT INTO audit_log "
            "(ts, actor, actor_id, action, target, args_redacted_json, result, detail, run_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (format_utc(self._now()), actor, actor_id, action, target, redacted, result, detail, run_id))
