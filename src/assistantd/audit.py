"""Audit log: each recorded action leaves one row, with secret-looking arguments redacted."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from .store.db import Database
from .timeutil import format_utc, utc_now

_SECRET_KEY = re.compile(r"token|password|passwd|secret|api[_-]?key|authorization", re.IGNORECASE)
_SECRET_BOT = re.compile(r"(?:bot)?\d{6,}:[A-Za-z0-9_-]{20,}")
_SECRET_VALUE = re.compile(r"(?:bot)?\d{6,}:[A-Za-z0-9_-]{20,}|[A-Za-z0-9_-]{32,}")
_AUTH_HEADER = re.compile(r"\b(authorization\s*[:=]\s*)(?:bearer|basic)\s+\S+", re.IGNORECASE)
_AUTH_SCHEME = re.compile(r"\b(?:bearer|basic)\s+([A-Za-z0-9._~+/=-]{6,})", re.IGNORECASE)
_AUTH_SHAPE = re.compile(r"[0-9._~+/=-]")
_SECRET_PAIR = re.compile(
    r"\b([A-Za-z0-9_-]*(?:api[_-]?key|token|password|passwd|secret|authorization)[A-Za-z0-9_-]*)\b"
    r"([\"']?\s*[=:]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s&;,\"']+)",
    re.IGNORECASE)
_URL_USERINFO = re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@]+@)")
REDACTED = "***"


def _pair(match: re.Match[str]) -> str:
    return match.group(1) + match.group(2) + REDACTED


def _auth_header(match: re.Match[str]) -> str:
    return match.group(1) + REDACTED


def _auth_scheme(match: re.Match[str]) -> str:
    token = match.group(1)
    mixed_case = any(c.isupper() for c in token) and any(c.islower() for c in token)
    if _AUTH_SHAPE.search(token) or len(token) >= 24 or mixed_case:
        return REDACTED
    return match.group(0)


def _userinfo(match: re.Match[str]) -> str:
    return match.group(1) + REDACTED + "@"


def redact_text(text: str) -> str:
    """Secret-looking substrings in free text (bot tokens, auth schemes, long tokens, key=value) become `***`."""
    text = _AUTH_HEADER.sub(_auth_header, text)
    text = _AUTH_SCHEME.sub(_auth_scheme, text)
    text = _SECRET_VALUE.sub(REDACTED, text)
    text = _URL_USERINFO.sub(_userinfo, text)
    return _SECRET_PAIR.sub(_pair, text)


def _redact_structured_text(text: str) -> str:
    # Structured values keep ordinary identifiers, paths and unit names; only unambiguous secret
    # shapes are replaced (the 32+ token heuristic would corrupt a valid 32+ char monitor id/path).
    text = _SECRET_BOT.sub(REDACTED, text)
    text = _AUTH_HEADER.sub(_auth_header, text)
    text = _AUTH_SCHEME.sub(_auth_scheme, text)
    text = _URL_USERINFO.sub(_userinfo, text)
    return _SECRET_PAIR.sub(_pair, text)


def redact_details(value: Any) -> Any:
    """Structured details/config/views: secret keys, key=value/query secrets, headers and URL credentials are redacted."""
    if isinstance(value, dict):
        return {
            key: REDACTED if isinstance(key, str) and _SECRET_KEY.search(key) else redact_details(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_details(item) for item in value]
    if isinstance(value, str):
        return _redact_structured_text(value)
    return value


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

    def list(
        self, *, limit: int = 50, action: str | None = None, actor: str | None = None,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        """Newest-first audit rows with optional exact action/actor and substring search."""
        clauses: list[str] = []
        params: list[Any] = []
        if action:
            clauses.append("action = ?")
            params.append(action)
        if actor:
            clauses.append("actor = ?")
            params.append(actor)
        if search:
            term = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append(
                "lower(action || ' ' || coalesce(target, '') || ' ' || coalesce(detail, '') "
                "|| ' ' || coalesce(actor_id, '')) LIKE ? ESCAPE '\\'")
            params.append(f"%{term.lower()}%")
        sql = "SELECT * FROM audit_log"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        rows = self._db.conn.execute(sql, params).fetchall()
        return self._rows(rows)

    def tail(self, limit: int = 50) -> list[dict[str, Any]]:
        """The newest `limit` audit rows, newest first, as JSON-ready objects."""
        rows = self._db.conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return self._rows(rows)

    @staticmethod
    def _rows(rows: list) -> list[dict[str, Any]]:
        return [
            {
                "id": row["id"], "ts": row["ts"], "actor": row["actor"], "actor_id": row["actor_id"],
                "action": row["action"], "target": row["target"],
                "args": json.loads(row["args_redacted_json"] or "{}"),
                "result": row["result"], "detail": row["detail"], "run_id": row["run_id"],
            }
            for row in rows
        ]
