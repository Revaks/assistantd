import json
from datetime import datetime, timezone

import pytest

from assistantd.audit import AuditLogger, redact_args
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations

T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
T0_TEXT = "2026-12-19T09:00:00.000Z"


# --- tests from the plan ---------------------------------------------------


def test_redact_args_recurses():
    assert redact_args({"api_token": "x", "nested": {"Password": "y", "ok": 1}, "list": [{"secret": "z"}]}) == \
        {"api_token": "***", "nested": {"Password": "***", "ok": 1}, "list": [{"secret": "***"}]}


def test_audit_logger_persists_redacted_row(tmp_path):
    db = Database(tmp_path / "state.db"); db.open(); apply_migrations(db.conn)
    AuditLogger(db).write(actor="user", action="reminders.create", target="1",
                          args={"text": "hi", "api_token": "SHOULD_NOT_APPEAR"}, result="ok")
    row = db.conn.execute("SELECT actor, action, args_redacted_json, result FROM audit_log").fetchone()
    assert row["actor"] == "user" and row["action"] == "reminders.create" and row["result"] == "ok"
    assert "SHOULD_NOT_APPEAR" not in row["args_redacted_json"]


# --- redact_args -----------------------------------------------------------


@pytest.mark.parametrize("key", [
    "token", "api_token", "ACCESS_TOKEN", "Password", "user_password", "client_secret", "SECRET",
    "api_key", "bearer_token", "telegram_token",
])
def test_secret_like_keys_are_redacted_regardless_of_case(key):
    assert redact_args({key: "value"}) == {key: "***"}


@pytest.mark.parametrize("key", ["tokens_used", "password_hint", "secrets_file"])
def test_redaction_matches_substrings_so_related_names_are_redacted_too(key):
    assert redact_args({key: "value"}) == {key: "***"}


@pytest.mark.parametrize("key", ["text", "chat_id", "minutes", "id", "user_id", "auth"])
def test_ordinary_keys_keep_their_values(key):
    assert redact_args({key: "value"}) == {key: "value"}


def test_redact_args_handles_scalars_containers_and_deep_nesting():
    assert redact_args(None) is None
    assert redact_args(7) == 7
    assert redact_args("text") == "text"
    assert redact_args([]) == []
    assert redact_args(()) == []
    assert redact_args({"a": [1, {"b": ({"secret": 1}, 2)}], "c": None}) == {"a": [1, {"b": [{"secret": "***"}, 2]}], "c": None}
    source = {"nested": {"secret": "s"}, "kept": [1, 2]}
    redact_args(source)
    assert source == {"nested": {"secret": "s"}, "kept": [1, 2]}


def test_redact_args_reaches_uppercase_keys_deep_inside_lists():
    row = {"list": [{"Secret": "a"}, {"x": [{"API_KEY": "b"}]}]}
    assert redact_args(row) == {"list": [{"Secret": "***"}, {"x": [{"API_KEY": "***"}]}]}


# --- AuditLogger -----------------------------------------------------------


def make(tmp_path, now=lambda: T0):
    db = Database(tmp_path / "state.db")
    db.open()
    apply_migrations(db.conn)
    return db, AuditLogger(db, now_fn=now)


def test_write_stores_every_column_with_the_injected_clock(tmp_path):
    db, audit = make(tmp_path)
    audit.write(actor="telegram", actor_id="42", action="reminders.snooze", target="7",
                args={"minutes": 10, "token": "x"}, result="ok", detail="by button", run_id="r1")
    row = db.conn.execute("SELECT * FROM audit_log").fetchone()
    assert dict(row) == {
        "id": 1, "ts": T0_TEXT, "actor": "telegram", "actor_id": "42", "action": "reminders.snooze",
        "target": "7", "args_redacted_json": '{"minutes":10,"token":"***"}', "result": "ok",
        "detail": "by button", "run_id": "r1",
    }


def test_write_defaults_optional_fields(tmp_path):
    db, audit = make(tmp_path)
    audit.write(actor="system", action="scheduler.tick", result="ok")
    row = dict(db.conn.execute("SELECT * FROM audit_log").fetchone())
    assert row == {
        "id": 1, "ts": T0_TEXT, "actor": "system", "actor_id": None, "action": "scheduler.tick",
        "target": None, "args_redacted_json": "{}", "result": "ok", "detail": None, "run_id": None,
    }


def test_timestamp_follows_the_clock_between_writes(tmp_path):
    clock = {"n": 0}
    def now():
        clock["n"] += 1
        return T0.replace(microsecond=clock["n"] * 1000)
    db, audit = make(tmp_path, now=now)
    audit.write(actor="a", action="one", result="ok")
    audit.write(actor="a", action="two", result="ok")
    stamps = [row["ts"] for row in db.conn.execute("SELECT ts FROM audit_log ORDER BY id")]
    assert stamps == ["2026-12-19T09:00:00.001Z", "2026-12-19T09:00:00.002Z"]


def test_rows_are_valid_compact_json_with_unescaped_unicode(tmp_path):
    db, audit = make(tmp_path)
    audit.write(actor="user", action="reminders.create", args={"text": "Привет, мир"}, result="ok")
    stored = db.conn.execute("SELECT args_redacted_json FROM audit_log").fetchone()["args_redacted_json"]
    assert stored == '{"text":"Привет, мир"}'
    assert json.loads(stored) == {"text": "Привет, мир"}


def test_rows_written_outside_a_transaction_are_visible_immediately(tmp_path):
    db, audit = make(tmp_path)
    audit.write(actor="user", action="a", result="ok")
    assert db.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 1
    assert db.conn.in_transaction is False


def test_write_joins_the_callers_transaction(tmp_path):
    db, audit = make(tmp_path)
    with pytest.raises(RuntimeError):
        with db.transaction():
            audit.write(actor="user", action="a", result="ok")
            raise RuntimeError("rolled back")
    assert db.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
