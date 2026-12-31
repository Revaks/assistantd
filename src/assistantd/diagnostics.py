"""Read-only health checks. Never execute a configured action to test its availability."""

import os
import stat
import shutil
from pathlib import Path
from typing import Any

from .audit import redact_text
from .config.loader import ConfigError, ConfigLoader, ConfigSnapshot
from .store.db import Database


Check = dict[str, Any]


def check(name: str, ok: bool, detail: str) -> Check:
    return {"name": name, "ok": bool(ok), "detail": detail}


def safe_detail(text: str, snapshot: ConfigSnapshot) -> str:
    """Redact known credentials even when their shape does not match an audit regex."""
    for token in (snapshot.api_token, snapshot.telegram_token):
        if token:
            text = text.replace(token, "***")
    return redact_text(text).replace("\n", " ")[:300]


def check_config(loader: ConfigLoader, active: ConfigSnapshot) -> Check:
    """Validate the files on disk without reloading or replacing last-known-good state."""
    try:
        candidate = loader.build_candidate({})
    except ConfigError as exc:
        return check("config", False, "invalid on disk; active configuration retained: "
                     + safe_detail(str(exc), active))
    if (candidate.config_hash != active.config_hash
            or candidate.api_token != active.api_token
            or candidate.telegram_token != active.telegram_token):
        return check("config", False, "valid on disk, but reload required; active " + active.config_hash)
    return check("config", True, active.config_hash)


def private_path_problem(path: Path, *, mode: int, kind: str) -> str | None:
    """Inspect rather than chmod or follow symlinks: doctor must have no side effects."""
    try:
        info = path.lstat()
    except OSError:
        return f"{kind} unavailable"
    predicates = {"directory": stat.S_ISDIR, "file": stat.S_ISREG, "socket": stat.S_ISSOCK}
    if not predicates[kind](info.st_mode):
        return f"not a regular {kind}"
    if info.st_uid != os.geteuid():
        return f"{kind} has wrong owner"
    actual = stat.S_IMODE(info.st_mode)
    if actual != mode:
        return f"{kind} mode {actual:04o}, expected {mode:04o}"
    return None


def recent_errors(db: Database, snapshot: ConfigSnapshot) -> Check:
    """A bounded diagnostic history, with identifiers but no payloads or arguments."""
    try:
        outbox = db.conn.execute(
            "SELECT id, channel, status, last_error FROM outbox "
            "WHERE last_error IS NOT NULL ORDER BY id DESC LIMIT 3").fetchall()
        runs = db.conn.execute(
            "SELECT id, def_type, def_id, status, error FROM runs "
            "WHERE status IN ('failed', 'interrupted') ORDER BY created_at DESC, id DESC LIMIT 3").fetchall()
    except Exception as exc:
        return check("recent_errors", False, f"history unavailable ({type(exc).__name__})")
    items = [
        f"outbox #{row['id']} {row['channel']} {row['status']}: {safe_detail(row['last_error'], snapshot)}"
        for row in outbox
    ] + [
        f"run {row['id']} {row['def_type']}:{row['def_id']} {row['status']}: "
        + safe_detail(row["error"] or row["status"], snapshot)
        for row in runs
    ]
    # Historical errors do not permanently make the daemon unhealthy. The outbox
    # and worker checks separately report current failures.
    return check("recent_errors", True, "history: " + "; ".join(items) if items else "none")


def check_execution_tools(snapshot: ConfigSnapshot) -> Check | None:
    """Check capabilities without attempting any privileged command."""
    policy = snapshot.policy
    sandbox = bool(policy.scripts or (policy.telegram and policy.telegram.manual.shell.enabled))
    sudo = any(entry.sudo for entry in policy.systemctl)
    tools = (["systemd-run", "systemctl"] if sandbox else
             ["systemctl"] if policy.systemctl else [])
    if sudo:
        tools.extend(["sudo", "/usr/bin/systemctl"])
    if not tools:
        return None
    missing = [name for name in tools if shutil.which(name) is None]
    if missing:
        return check("execution_tools", False, "not found: " + ", ".join(missing))
    if sudo:
        try:
            status = Path("/proc/self/status").read_text()
        except OSError:
            return check("execution_tools", False, "cannot verify NoNewPrivileges; verify sudoers manually")
        if any(line.startswith("NoNewPrivs:") and line.split()[-1] == "1"
               for line in status.splitlines()):
            return check("execution_tools", False,
                         "sudo configured but NoNewPrivileges is active; see hardening guide")
    return check("execution_tools", True, "binaries found; verify sandbox and sudoers on target")
