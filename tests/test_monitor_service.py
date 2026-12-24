"""MonitorService (spec §7, §12.1): scheduling, checks, persistence, alerts, reload and views."""

import asyncio
import inspect
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from assistantd.audit import AuditLogger
from assistantd.bus import EventBus
from assistantd.config.loader import ConfigLoader
from assistantd.monitors.checks import CRIT, ERROR, OK, WARN, CheckResult
from assistantd.monitors.service import MONITOR_TYPES_KEY, MonitorService
from assistantd.store.db import Database
from assistantd.store.events import EVENT_MONITOR_STATE
from assistantd.store.meta import MetaRepo
from assistantd.store.migrations import apply_migrations
from assistantd.store.monitors import MonitorState, MonitorStateRepo
from assistantd.store.outbox import OutboxRepo
from assistantd.timeutil import format_utc, parse_utc

T0 = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


class Checker:
    def __init__(self, default=None):
        self.handlers = {}
        self.default = default
        self.calls = []
        self.active = 0
        self.max_active = 0

    def set(self, monitor_id, value):
        self.handlers[monitor_id] = value

    async def __call__(self, monitor, context):
        self.calls.append(SimpleNamespace(monitor=monitor, now=context.now, timeout=context.timeout,
                                          policy=context.policy))
        handler = self.handlers.get(monitor.id, self.default)
        if isinstance(handler, list):
            handler = handler.pop(0) if len(handler) > 1 else handler[0]
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if callable(handler):
                outcome = handler(monitor, context)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
                return outcome
            if isinstance(handler, BaseException):
                raise handler
            return handler
        finally:
            self.active -= 1


def build(tmp_path, monitors_yaml, policy_yaml="", *, flags=None, checker=None, **kwargs):
    config_dir = tmp_path / "cfg"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "monitors.yaml").write_text(monitors_yaml)
    if policy_yaml:
        (config_dir / "policy.yaml").write_text(policy_yaml)
    loader = ConfigLoader(config_dir)
    snapshot = loader.load_initial()
    db = Database(tmp_path / "state.db")
    db.open()
    apply_migrations(db.conn)
    clock = Clock()
    outbox = OutboxRepo(db)
    audit = AuditLogger(db, now_fn=clock)
    meta = MetaRepo(db)
    flags = flags if flags is not None else {"desktop": True, "telegram": False}
    checker = checker if checker is not None else Checker()
    bus = EventBus()
    wakes = []
    service = MonitorService(
        db=db, snapshot=snapshot, outbox=outbox, audit=audit, meta=meta, check_func=checker,
        desktop_enabled=lambda: flags["desktop"], telegram_enabled=lambda: flags["telegram"],
        on_outbox=lambda: wakes.append(1), bus=bus, **kwargs)
    return SimpleNamespace(
        config_dir=config_dir, loader=loader, snapshot=snapshot, db=db, clock=clock, outbox=outbox,
        audit=audit, meta=meta, flags=flags, checker=checker, bus=bus, wakes=wakes, service=service)


def reload_monitors(s, monitors_yaml, when):
    (s.config_dir / "monitors.yaml").write_text(monitors_yaml)
    snapshot = s.loader.reload()
    s.snapshot = snapshot
    s.service.reload(snapshot, when)
    return snapshot


async def fire(s, when):
    await s.service.fire_due(when)
    await s.service.wait_idle()


def state_repo(s):
    return MonitorStateRepo(s.db)


def messages(s):
    rows = s.db.conn.execute("SELECT channel, payload_json, status FROM outbox ORDER BY id").fetchall()
    return [(row["channel"], json.loads(row["payload_json"]), row["status"]) for row in rows]


def events(s):
    rows = s.db.conn.execute("SELECT id, ts, type, payload_json FROM events ORDER BY id").fetchall()
    return [(row["id"], row["ts"], row["type"], json.loads(row["payload_json"])) for row in rows]


def audit_rows(s):
    return [dict(row) for row in s.db.conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()]


DISK = """monitors:
  - id: disk-root
    type: disk_usage
    params: {path: /}
    thresholds: {warn: 85, crit: 95}
"""


# --- prepare / reload ------------------------------------------------------


async def test_prepare_cleans_stale_state_and_schedules_everything(tmp_path):
    yaml = """monitors:
  - id: keep
    type: disk_usage
    params: {path: /}
    thresholds: {warn: 85, crit: 95}
  - id: changed
    type: battery
    thresholds: {warn: 30, crit: 10}
"""
    s = build(tmp_path, yaml)
    repo = state_repo(s)
    keep = MonitorState(monitor_id="keep", status="warn", since=T0 - timedelta(minutes=5), value=90.0, details={})
    with s.db.transaction():
        repo.upsert(keep)
        repo.upsert(MonitorState(monitor_id="gone", status="crit", since=T0))
        repo.upsert(MonitorState(monitor_id="changed", status="ok", since=T0))
        repo.upsert(MonitorState(monitor_id="phantom", status="ok", since=T0))
    s.meta.set(MONITOR_TYPES_KEY, json.dumps({"keep": "disk_usage", "gone": "memory", "changed": "memory"}))
    s.checker.set("keep", CheckResult(OK, 50.0, "disk ok"))
    s.checker.set("changed", CheckResult(OK, 55.0, "battery ok"))
    assert s.service.next_due() is None

    s.service.prepare(T0)

    assert repo.get("keep") == keep
    for removed in ("gone", "changed", "phantom"):
        assert repo.get(removed) is None
    assert json.loads(s.meta.get(MONITOR_TYPES_KEY)) == {"keep": "disk_usage", "changed": "battery"}
    rows = audit_rows(s)
    assert [(row["actor"], row["action"], row["target"], row["result"], row["detail"]) for row in rows] == [
        ("system", "monitor.reset", "changed", "ok", "type changed: memory -> battery"),
        ("system", "monitor.removed", "gone", "ok", "removed"),
        ("system", "monitor.removed", "phantom", "ok", "removed"),
    ]
    assert s.service.next_due() == T0

    await fire(s, T0)
    assert {call.monitor.id for call in s.checker.calls} == {"keep", "changed"}
    assert repo.get("keep").status == OK and repo.get("changed").status == OK
    assert len(events(s)) == 2


async def test_prepare_restores_debounce_candidate_and_transitions_without_waiting(tmp_path):
    yaml = """monitors:
  - id: disk-root
    type: disk_usage
    params: {path: /}
    thresholds: {warn: 85, crit: 95}
    debounce: 2m
"""
    s = build(tmp_path, yaml)
    repo = state_repo(s)
    pending = MonitorState(
        monitor_id="disk-root", status="warn", since=T0 - timedelta(minutes=10), value=90.0, details={},
        last_checked_at=T0 - timedelta(minutes=3), pending_status="crit",
        pending_since=T0 - timedelta(minutes=3), last_notified_level="warn",
        last_notified_at=T0 - timedelta(minutes=10))
    with s.db.transaction():
        repo.upsert(pending)
    s.meta.set(MONITOR_TYPES_KEY, json.dumps({"disk-root": "disk_usage"}))
    s.checker.set("disk-root", CheckResult(OK, 96.0, "disk full"))

    s.service.prepare(T0)
    assert repo.get("disk-root") == pending               # prepare does not touch a live state row
    await fire(s, T0)
    state = repo.get("disk-root")
    assert state.status == CRIT and state.since == T0 and state.value == 96.0
    assert state.pending_status is None and state.pending_since is None
    payload = events(s)[0][3]
    assert payload["previous_state"] == WARN and payload["state"] == CRIT
    assert messages(s)[0][1]["severity"] == "critical"


async def test_prepare_restores_candidate_whose_debounce_is_not_over(tmp_path):
    yaml = """monitors:
  - id: disk-root
    type: disk_usage
    params: {path: /}
    thresholds: {warn: 85, crit: 95}
    debounce: 2m
"""
    s = build(tmp_path, yaml)
    repo = state_repo(s)
    pending = MonitorState(
        monitor_id="disk-root", status="ok", since=T0 - timedelta(minutes=10), value=50.0, details={},
        pending_status="warn", pending_since=T0 - timedelta(minutes=1))
    with s.db.transaction():
        repo.upsert(pending)
    s.meta.set(MONITOR_TYPES_KEY, json.dumps({"disk-root": "disk_usage"}))
    s.checker.set("disk-root", CheckResult(OK, 90.0, "disk 90"))
    s.service.prepare(T0)
    await fire(s, T0)
    state = repo.get("disk-root")
    assert state.status == OK and state.pending_status == WARN
    assert state.pending_since == T0 - timedelta(minutes=1)
    assert events(s) == [] and messages(s) == []
    s.checker.set("disk-root", CheckResult(OK, 91.0, "disk 91"))
    await fire(s, T0 + timedelta(minutes=1))
    state = repo.get("disk-root")
    assert state.status == WARN and state.since == T0 + timedelta(minutes=1)
    assert events(s)[0][3]["state"] == WARN


# --- checks, events, alerts ------------------------------------------------


async def test_fire_due_persists_state_event_bus_and_outbox_in_one_flow(tmp_path):
    yaml = """monitors:
  - id: disk-root
    type: disk_usage
    params: {path: /}
    thresholds: {warn: 85, crit: 95}
    interval: 30s
    timeout: 7s
"""
    s = build(tmp_path, yaml, flags={"desktop": True, "telegram": True})
    seen_events = []
    seen_states = []

    async def subscriber(event):
        seen_events.append(event)
        seen_states.append(state_repo(s).get("disk-root").status)

    s.bus.subscribe(subscriber)
    s.checker.set("disk-root", CheckResult(WARN, 90.5, "/: 90.5% занято", {"path": "/"}))
    s.service.prepare(T0)
    await fire(s, T0)

    state = state_repo(s).get("disk-root")
    assert state.status == WARN and state.value == 90.5 and state.details == {"path": "/"}
    assert state.since == T0 and state.last_checked_at == T0 and state.last_error is None
    assert state.last_notified_level == WARN and state.last_notified_at == T0
    assert state.consecutive_errors == 0 and state.pending_status is None

    rows = events(s)
    assert len(rows) == 1
    event_id, ts, event_type, payload = rows[0]
    assert event_type == EVENT_MONITOR_STATE and parse_utc(ts) == T0
    assert payload == {
        "monitor_id": "disk-root", "previous_state": "unknown", "state": WARN, "value": 90.5,
        "summary": "/: 90.5% занято", "details": {"path": "/"}, "ts": format_utc(T0),
    }
    assert len(seen_events) == 1
    assert seen_events[0].id == event_id and seen_events[0].type == EVENT_MONITOR_STATE
    assert seen_events[0].ts == T0 and seen_events[0].payload == payload
    assert seen_states == [WARN]                           # the subscriber sees the committed state

    sent = messages(s)
    assert len(sent) == 2
    assert sent[0][0] == "desktop" and sent[0][2] == "pending"
    assert sent[1][0] == "telegram" and sent[1][2] == "pending"
    text = sent[0][1]["text"]
    assert sent[0][1] == {"text": text, "severity": "warning"}
    assert sent[1][1] == {"text": text}
    assert "disk-root" in text and "warn" in text and "/: 90.5% занято" in text and "90.5" in text
    assert s.wakes == [1]
    assert s.checker.calls[0].timeout == 7.0 and s.checker.calls[0].now == T0
    assert s.service.next_due() == T0 + timedelta(seconds=30)

    await fire(s, T0 + timedelta(seconds=29))
    assert len(s.checker.calls) == 1
    await fire(s, T0 + timedelta(seconds=30))
    assert len(s.checker.calls) == 2
    assert len(events(s)) == 1 and len(messages(s)) == 2     # same state: no new transition or alert
    assert s.wakes == [1]


async def test_errors_and_timeouts_become_unknown_then_recover(tmp_path):
    yaml = """monitors:
  - id: broken
    type: disk_usage
    params: {path: /}
    thresholds: {warn: 85, crit: 95}
  - id: slow
    type: memory
    params: {kind: used_percent}
    thresholds: {warn: 80, crit: 90}
    timeout: 1s
"""
    s = build(tmp_path, yaml)
    secret = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
    s.checker.set("broken", ValueError(f"cannot read {secret}"))
    started = asyncio.Event()

    async def sleeper(monitor, context):
        started.set()
        await asyncio.sleep(30)
        return CheckResult(OK, 10.0)

    s.checker.set("slow", sleeper)
    s.service.prepare(T0)
    began = time.monotonic()
    await fire(s, T0)
    elapsed = time.monotonic() - began
    assert 0.9 <= elapsed < 5

    broken = state_repo(s).get("broken")
    assert broken.status == "unknown" and broken.consecutive_errors == 1
    assert broken.last_error.startswith("ValueError: cannot read ***")
    assert secret not in broken.last_error and secret not in json.dumps(broken.details)
    slow = state_repo(s).get("slow")
    assert slow.status == "unknown" and slow.consecutive_errors == 1
    assert "таймаут" in slow.last_error and slow.last_checked_at == T0
    assert events(s) == [] and messages(s) == [] and s.wakes == []

    s.checker.set("broken", CheckResult(OK, 50.0, "disk ok"))
    s.checker.set("slow", CheckResult(OK, 10.0, "memory ok"))
    await fire(s, T0 + timedelta(minutes=1))
    broken = state_repo(s).get("broken")
    assert broken.status == OK and broken.consecutive_errors == 0 and broken.last_error is None
    payload = events(s)[0][3]
    assert payload["previous_state"] == "unknown" and payload["state"] == OK
    assert messages(s)[0][1]["severity"] == "info"


async def test_three_errors_go_unknown_and_recovery_is_reported(tmp_path):
    s = build(tmp_path, DISK)
    s.checker.set("disk-root", [
        CheckResult(OK, 50.0, "ok"),
        CheckResult(ERROR, None, "e1", {"error": "e1"}),
        CheckResult(ERROR, None, "e2", {"error": "e2"}),
        CheckResult(ERROR, None, "e3", {"error": "e3"}),
        CheckResult(OK, 50.0, "recovered"),
    ])
    s.service.prepare(T0)
    for index in range(5):
        s.clock.now = T0 + timedelta(minutes=index)
        await fire(s, s.clock())

    rows = events(s)
    assert [row[3]["state"] for row in rows] == [OK, "unknown", OK]
    assert [row[3]["previous_state"] for row in rows] == ["unknown", OK, "unknown"]
    assert rows[1][3]["value"] is None and rows[1][3]["summary"] == "e3"
    assert rows[1][3]["details"] == {"error": "e3"}
    assert [item[1]["severity"] for item in messages(s)] == ["info", "critical", "info"]
    assert "восстановлено" in messages(s)[2][1]["text"]
    final = state_repo(s).get("disk-root")
    assert final.status == OK and final.consecutive_errors == 0 and final.last_error is None


async def test_debounce_hysteresis_and_repeat_every_end_to_end(tmp_path):
    yaml = """monitors:
  - id: disk-root
    type: disk_usage
    params: {path: /}
    thresholds: {warn: 85, crit: 95}
    debounce: 2m
    hysteresis: 2
    repeat_every: 1h
    interval: 1m
"""
    s = build(tmp_path, yaml)
    s.service.prepare(T0)

    async def at(when, result):
        s.clock.now = when
        s.checker.set("disk-root", result)
        await fire(s, when)

    await at(T0, CheckResult(OK, 50.0, "disk 50"))
    state = state_repo(s).get("disk-root")
    assert state.status == "unknown" and state.pending_status == OK and state.pending_since == T0
    assert events(s) == [] and messages(s) == []

    await at(T0 + timedelta(minutes=1), CheckResult(OK, 50.0, "disk 50"))
    assert state_repo(s).get("disk-root").status == "unknown"
    await at(T0 + timedelta(minutes=2), CheckResult(OK, 50.0, "disk 50"))
    state = state_repo(s).get("disk-root")
    assert state.status == OK and state.since == T0 + timedelta(minutes=2)
    assert [row[3]["state"] for row in events(s)] == [OK]

    await at(T0 + timedelta(minutes=3), CheckResult(WARN, 90.0, "disk 90"))
    state = state_repo(s).get("disk-root")
    assert state.status == OK and state.pending_status == WARN
    await at(T0 + timedelta(minutes=4), CheckResult(WARN, 91.0, "disk 91"))
    state = state_repo(s).get("disk-root")
    assert state.status == OK and state.pending_status == WARN and state.pending_since == T0 + timedelta(minutes=3)
    await at(T0 + timedelta(minutes=5), CheckResult(WARN, 92.0, "disk 92"))
    state = state_repo(s).get("disk-root")
    assert state.status == WARN and state.since == T0 + timedelta(minutes=5) and state.value == 92.0
    assert state.last_notified_at == T0 + timedelta(minutes=5)
    assert [row[3]["state"] for row in events(s)] == [OK, WARN]
    assert len(messages(s)) == 2

    warned_at = T0 + timedelta(minutes=5)
    await at(warned_at + timedelta(minutes=59), CheckResult(WARN, 93.0, "disk 93"))
    state = state_repo(s).get("disk-root")
    assert state.status == WARN and state.value == 93.0 and len(messages(s)) == 2
    assert state.last_notified_at == warned_at

    await at(warned_at + timedelta(hours=1), CheckResult(WARN, 94.0, "disk 94"))
    state = state_repo(s).get("disk-root")
    assert len(messages(s)) == 3 and messages(s)[-1][1]["severity"] == "warning"
    assert "disk 94" in messages(s)[-1][1]["text"] and "94.0" in messages(s)[-1][1]["text"]
    assert state.last_notified_at == warned_at + timedelta(hours=1)
    assert [row[3]["state"] for row in events(s)] == [OK, WARN]   # a repeat is not a transition

    await at(warned_at + timedelta(hours=1, minutes=1), CheckResult(OK, 84.0, "disk 84"))
    state = state_repo(s).get("disk-root")
    assert state.status == WARN and state.pending_status is None
    await at(warned_at + timedelta(hours=1, minutes=2), CheckResult(OK, 83.0, "disk 83"))
    state = state_repo(s).get("disk-root")
    assert state.status == WARN and state.pending_status == OK
    await at(warned_at + timedelta(hours=1, minutes=4), CheckResult(OK, 83.0, "disk 83"))
    state = state_repo(s).get("disk-root")
    assert state.status == OK and state.since == warned_at + timedelta(hours=1, minutes=4)
    assert [row[3]["state"] for row in events(s)] == [OK, WARN, OK]
    assert [item[1]["severity"] for item in messages(s)] == ["info", "warning", "warning", "info"]
    assert "восстановлено" in messages(s)[-1][1]["text"]


async def test_alert_false_suppresses_alerts_and_no_channels_means_no_outbox(tmp_path):
    yaml = """monitors:
  - id: quiet
    type: disk_usage
    params: {path: /}
    thresholds: {warn: 85, crit: 95}
    alert: false
  - id: loud
    type: memory
    params: {kind: used_percent}
    thresholds: {warn: 80, crit: 90}
"""
    s = build(tmp_path, yaml, flags={"desktop": False, "telegram": False})
    s.checker.set("quiet", CheckResult(WARN, 90.0, "disk 90"))
    s.checker.set("loud", CheckResult(CRIT, 95.0, "memory 95"))
    s.service.prepare(T0)
    await fire(s, T0)
    assert len(events(s)) == 2                              # events are written regardless
    assert messages(s) == [] and s.wakes == []
    for monitor_id in ("quiet", "loud"):
        assert state_repo(s).get(monitor_id).last_notified_at is None
        assert state_repo(s).get(monitor_id).last_notified_level is None

    s.flags["desktop"] = True
    s.clock.now = T0 + timedelta(minutes=1)
    await fire(s, s.clock())
    assert messages(s) == []                                # alert:false still off; no-channel warning never marked

    quiet = build(tmp_path / "b", DISK.replace("thresholds: {warn: 85, crit: 95}",
                                               "thresholds: {warn: 85, crit: 95}\n    alert: false"))
    quiet.checker.set("disk-root", CheckResult(CRIT, 99.0, "disk 99"))
    quiet.service.prepare(T0)
    await fire(quiet, T0)
    assert len(events(quiet)) == 1 and messages(quiet) == []
    quiet.clock.now = T0 + timedelta(days=7)
    quiet.checker.set("disk-root", CheckResult(CRIT, 99.0, "disk 99"))
    await fire(quiet, quiet.clock())
    assert messages(quiet) == []


# --- reload ----------------------------------------------------------------


async def test_reload_keeps_same_id_and_type_and_resets_or_removes_others(tmp_path):
    initial = """monitors:
  - id: keep
    type: disk_usage
    params: {path: /}
    thresholds: {warn: 85, crit: 95}
    interval: 60s
  - id: remove
    type: memory
    params: {kind: used_percent}
    thresholds: {warn: 80, crit: 90}
  - id: change
    type: battery
    thresholds: {warn: 30, crit: 10}
"""
    s = build(tmp_path, initial)
    s.checker.set("keep", CheckResult(WARN, 90.0, "disk 90"))
    s.checker.set("remove", CheckResult(OK, 50.0, "mem 50"))
    s.checker.set("change", CheckResult(WARN, 20.0, "battery 20"))
    s.service.prepare(T0)
    await fire(s, T0)
    keep_before = state_repo(s).get("keep")
    assert len(events(s)) == 3

    repo = state_repo(s)
    with s.db.transaction():
        repo.upsert(MonitorState(monitor_id="fresh", status="crit", since=T0))
    s.meta.set(MONITOR_TYPES_KEY, json.dumps({"keep": "disk_usage", "remove": "memory", "change": "battery"}))
    updated = """monitors:
  - id: keep
    type: disk_usage
    params: {path: /}
    thresholds: {warn: 80, crit: 99}
    interval: 60s
  - id: change
    type: load
    params: {period: 1m}
    thresholds: {warn: 1, crit: 2}
  - id: fresh
    type: http_check
    params: {url: "http://127.0.0.1:9/health"}
    interval: 30s
"""
    T1 = T0 + timedelta(seconds=10)
    reload_monitors(s, updated, T1)

    assert repo.get("keep") == keep_before
    assert repo.get("remove") is None and repo.get("change") is None and repo.get("fresh") is None
    rows = audit_rows(s)
    assert [(row["action"], row["target"], row["detail"]) for row in rows] == [
        ("monitor.removed", "remove", "removed"),
        ("monitor.reset", "change", "type changed: battery -> load"),
        ("monitor.reset", "fresh", "new monitor id"),
    ]
    assert all(row["actor"] == "system" and row["result"] == "ok" for row in rows)
    assert json.loads(s.meta.get(MONITOR_TYPES_KEY)) == {
        "keep": "disk_usage", "change": "load", "fresh": "http_check"}
    assert len(events(s)) == 3                              # removed history stays until retention
    assert s.service.next_due() == T1                       # new and type-changed monitors are due now

    s.checker.set("keep", CheckResult(CRIT, 99.0, "disk 99"))
    s.checker.set("change", CheckResult(OK, 0.5, "load 0.5"))
    s.checker.set("fresh", CheckResult(OK, True, "http ok"))
    s.checker.calls.clear()
    s.clock.now = T1
    await fire(s, T1)
    assert {call.monitor.id for call in s.checker.calls} == {"change", "fresh"}
    assert repo.get("keep") == keep_before
    assert repo.get("change").status == OK and repo.get("fresh").status == OK
    assert s.service.next_due() == T1 + timedelta(seconds=30)   # fresh interval 30s; keep is due at T0+60s

    s.clock.now = T1 + timedelta(seconds=30)                # T0+40s: fresh only
    s.checker.calls.clear()
    await fire(s, s.clock())
    assert [call.monitor.id for call in s.checker.calls] == ["fresh"]
    assert s.service.next_due() == T0 + timedelta(seconds=60)

    s.clock.now = T0 + timedelta(seconds=60)
    s.checker.calls.clear()
    await fire(s, s.clock())
    assert [call.monitor.id for call in s.checker.calls] == ["keep"]
    keep_after = repo.get("keep")
    assert keep_after.status == CRIT and keep_after.value == 99.0
    assert keep_after.since == T0 + timedelta(seconds=60)

    views = {item["id"]: item for item in s.service.views()}
    assert set(views) == {"keep", "change", "fresh"}
    assert views["keep"]["thresholds"] == {"warn": 80.0, "crit": 99.0}
    assert views["keep"]["status"] == CRIT
    assert s.service.get_view("remove") is None

    count_before = len(audit_rows(s))
    reload_monitors(s, updated, T1 + timedelta(seconds=1))
    assert len(audit_rows(s)) == count_before
    assert s.service.next_due() == T0 + timedelta(seconds=70)


async def test_reload_removed_monitor_is_audited_even_without_state_row(tmp_path):
    s = build(tmp_path, DISK)
    s.service.prepare(T0)
    reload_monitors(s, "monitors: []\n", T0 + timedelta(seconds=1))
    rows = audit_rows(s)
    assert [(row["action"], row["target"]) for row in rows] == [("monitor.removed", "disk-root")]
    assert s.service.next_due() is None
    assert s.service.views() == []


# --- in-flight changes, concurrency, cancellation --------------------------


async def test_result_of_removed_monitor_is_discarded(tmp_path):
    s = build(tmp_path, DISK)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(monitor, context):
        started.set()
        await release.wait()
        return CheckResult(WARN, 90.0, "late")

    s.checker.set("disk-root", slow)
    s.service.prepare(T0)
    await s.service.fire_due(T0)
    await asyncio.wait_for(started.wait(), timeout=1)
    reload_monitors(s, "monitors: []\n", T0)
    release.set()
    await asyncio.wait_for(s.service.wait_idle(), timeout=1)
    assert state_repo(s).get("disk-root") is None
    assert events(s) == [] and messages(s) == [] and s.wakes == []


async def test_result_of_reconfigured_same_id_and_type_is_discarded(tmp_path):
    s = build(tmp_path, DISK)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(monitor, context):
        started.set()
        await release.wait()
        return CheckResult(WARN, 90.0, "late")

    s.checker.set("disk-root", slow)
    s.service.prepare(T0)
    await s.service.fire_due(T0)
    await asyncio.wait_for(started.wait(), timeout=1)
    reload_monitors(s, DISK.replace("{warn: 85, crit: 95}", "{warn: 50, crit: 60}"), T0)
    release.set()
    await asyncio.wait_for(s.service.wait_idle(), timeout=1)
    assert state_repo(s).get("disk-root") is None
    assert events(s) == [] and messages(s) == []


async def test_checks_run_concurrently_but_not_more_than_eight(tmp_path):
    yaml = "monitors:\n" + "".join(
        f"  - id: web-{index:02d}\n    type: http_check\n    params: {{url: \"http://127.0.0.1:9/{index}\"}}\n"
        for index in range(10))
    s = build(tmp_path, yaml)

    async def slow(monitor, context):
        await asyncio.sleep(0.05)
        return CheckResult(OK, True, "ok")

    s.checker.default = slow
    s.service.prepare(T0)
    await fire(s, T0)
    assert 2 <= s.checker.max_active <= 8
    assert len(s.checker.calls) == 10
    assert all(state_repo(s).get(f"web-{index:02d}").status == OK for index in range(10))


async def test_stopping_cancels_checks_in_flight_without_writing(tmp_path):
    s = build(tmp_path, DISK)
    started = asyncio.Event()

    async def endless(monitor, context):
        started.set()
        await asyncio.sleep(30)
        return CheckResult(OK, 50.0)

    s.checker.set("disk-root", endless)
    s.service.prepare(T0)
    await s.service.fire_due(T0)
    await asyncio.wait_for(started.wait(), timeout=1)
    assert s.service.running_tasks()
    await s.service.stop()
    assert s.service.running_tasks() == []
    assert state_repo(s).get("disk-root") is None
    assert events(s) == [] and messages(s) == []


async def test_slow_check_does_not_block_scheduler_or_reminders(tmp_path):
    from assistantd.reminders import ReminderService
    from assistantd.scheduler import Scheduler
    from assistantd.store.reminders import ReminderRepo

    s = build(tmp_path, DISK)
    release = asyncio.Event()
    started = asyncio.Event()

    async def slow(monitor, context):
        started.set()
        await release.wait()
        return CheckResult(WARN, 90.0, "late")

    s.checker.set("disk-root", slow)
    s.service.prepare(T0)
    reminders = ReminderService(
        db=s.db, repo=ReminderRepo(s.db), outbox=s.outbox, desktop_enabled=lambda: True,
        telegram_enabled=lambda: False, now=s.clock)
    reminders.create(text="tea", due_at=T0, created_by="user")
    scheduler = Scheduler([reminders, s.service], now=s.clock)
    began = time.monotonic()
    await scheduler.tick(T0)
    elapsed = time.monotonic() - began
    assert elapsed < 0.2
    assert [reminder.status for reminder in reminders.list("notified")] == ["notified"]
    await asyncio.wait_for(started.wait(), timeout=1)
    assert s.service.running_tasks()                         # the monitor check runs in the background
    release.set()
    await s.service.wait_idle()
    assert state_repo(s).get("disk-root").status == WARN


async def test_apply_failure_rolls_back_state_event_and_outbox(tmp_path, monkeypatch):
    s = build(tmp_path, DISK)
    s.checker.set("disk-root", CheckResult(WARN, 90.0, "disk 90"))
    s.service.prepare(T0)
    original_append = s.service._events.append
    monkeypatch.setattr(s.service._events, "append", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("db down")))
    await fire(s, T0)
    assert state_repo(s).get("disk-root") is None and events(s) == [] and messages(s) == []
    monkeypatch.setattr(s.service._events, "append", original_append)
    await fire(s, T0 + timedelta(minutes=1))
    state = state_repo(s).get("disk-root")
    assert state.status == WARN and len(events(s)) == 1 and len(messages(s)) == 1

    s.checker.set("disk-root", CheckResult(CRIT, 96.0, "disk 96"))
    monkeypatch.setattr(s.outbox, "enqueue", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("outbox down")))
    await fire(s, T0 + timedelta(minutes=2))
    state = state_repo(s).get("disk-root")
    assert state.status == WARN and state.value == 90.0
    assert len(events(s)) == 1 and len(messages(s)) == 1


async def test_prepare_keeps_state_when_type_record_is_missing(tmp_path):
    s = build(tmp_path, DISK)
    repo = state_repo(s)
    seeded = MonitorState(
        monitor_id="disk-root", status="ok", since=T0 - timedelta(minutes=5), value=50.0, details={},
        pending_status="warn", pending_since=T0 - timedelta(minutes=1))
    with s.db.transaction():
        repo.upsert(seeded)
    s.service.prepare(T0)                                    # no meta.monitor_types at all
    assert repo.get("disk-root") == seeded
    assert json.loads(s.meta.get(MONITOR_TYPES_KEY)) == {"disk-root": "disk_usage"}


async def test_secrets_in_http_url_and_details_are_not_stored_or_exposed(tmp_path):
    raw_url = "http://nas/health?api_key=abc123"
    yaml = f"""monitors:
  - id: web
    type: http_check
    params: {{url: "{raw_url}"}}
"""
    s = build(tmp_path, yaml)
    s.checker.set("web", CheckResult(
        OK, True, f"{raw_url}: HTTP 200", {
            "url": raw_url, "api_key": "abc123", "nested": {"password": "hunter2"},
            "note": "secret=zzz", "status": 200}))
    s.service.prepare(T0)
    await fire(s, T0)
    state = state_repo(s).get("web")
    assert state.details == {
        "url": "http://nas/health?api_key=***", "api_key": "***",
        "nested": {"password": "***"}, "note": "secret=***", "status": 200}
    event = events(s)[0][3]
    assert event["details"] == state.details
    for secret in ("abc123", "hunter2", "zzz"):
        assert secret not in json.dumps(event, ensure_ascii=False)
        assert secret not in state.last_error if state.last_error else True
        assert secret not in json.dumps(messages(s), ensure_ascii=False)
    alert_text = messages(s)[0][1]["text"]
    assert "api_key=***" in alert_text and "abc123" not in alert_text
    view = s.service.get_view("web")
    assert view["params"] == {"url": "http://nas/health?api_key=***", "expected_status": 200}
    assert view["details"] == state.details
    assert "abc123" not in json.dumps(view, ensure_ascii=False)
    stored = s.db.conn.execute(
        "SELECT value_json, details_json FROM monitor_state WHERE monitor_id = 'web'").fetchone()
    assert "abc123" not in stored["value_json"] + stored["details_json"]
    raw_events = " ".join(row["payload_json"] for row in s.db.conn.execute("SELECT payload_json FROM events"))
    raw_outbox = " ".join(row["payload_json"] for row in s.db.conn.execute("SELECT payload_json FROM outbox"))
    assert "abc123" not in raw_events and "abc123" not in raw_outbox


async def test_reload_starts_new_check_while_old_one_is_in_flight(tmp_path):
    s = build(tmp_path, DISK)
    started = asyncio.Event()
    release = asyncio.Event()

    async def old_slow(monitor, context):
        started.set()
        await release.wait()
        return CheckResult(WARN, 90.0, "old")

    s.checker.set("disk-root", old_slow)
    s.service.prepare(T0)
    await s.service.fire_due(T0)
    await asyncio.wait_for(started.wait(), timeout=1)
    reload_monitors(s, DISK.replace("{warn: 85, crit: 95}", "{warn: 50, crit: 70}"), T0)
    s.checker.set("disk-root", CheckResult(OK, 65.0, "new"))
    await s.service.fire_due(T0 + timedelta(seconds=60))   # the old check is still blocked, the new one is due
    for _ in range(100):
        if state_repo(s).get("disk-root") is not None:
            break
        await asyncio.sleep(0.01)
    state = state_repo(s).get("disk-root")
    assert state is not None and state.status == WARN and state.value == 65.0
    release.set()
    await s.service.wait_idle()
    assert [row[3]["summary"] for row in events(s)] == ["new"]


async def test_views_redact_legacy_unredacted_state(tmp_path):
    raw_url = "http://nas/health?api_key=abc123"
    yaml = f"""monitors:
  - id: web
    type: http_check
    params: {{url: "{raw_url}"}}
"""
    s = build(tmp_path, yaml)
    state_repo(s).upsert(MonitorState(
        monitor_id="web", status="warn", value="secret=zzz", details={"url": raw_url, "password": "hunter2"},
        last_error="failed api_key=abc123"))
    view = s.service.get_view("web")
    assert view["details"] == {"url": "http://nas/health?api_key=***", "password": "***"}
    assert view["last_error"] == "failed api_key=***"
    assert view["value"] == "secret=***"
    assert view["params"]["url"] == "http://nas/health?api_key=***"
    assert "abc123" not in json.dumps(view, ensure_ascii=False)
    assert "hunter2" not in json.dumps(view, ensure_ascii=False)


async def test_remove_readd_identical_config_discards_old_in_flight_result(tmp_path):
    s = build(tmp_path, DISK)
    started = asyncio.Event()
    release = asyncio.Event()

    async def old_slow(monitor, context):
        started.set()
        await release.wait()
        return CheckResult(WARN, 90.0, "old")

    s.checker.set("disk-root", old_slow)
    s.service.prepare(T0)
    await s.service.fire_due(T0)
    await asyncio.wait_for(started.wait(), timeout=1)
    reload_monitors(s, "monitors: []\n", T0)
    reload_monitors(s, DISK, T0)
    s.checker.set("disk-root", CheckResult(OK, 50.0, "new"))
    await s.service.fire_due(T0)
    for _ in range(100):
        if state_repo(s).get("disk-root") is not None:
            break
        await asyncio.sleep(0.01)
    release.set()
    await s.service.wait_idle()
    state = state_repo(s).get("disk-root")
    assert state.status == OK and state.value == 50.0
    assert [(row[3]["state"], row[3]["summary"]) for row in events(s)] == [(OK, "new")]


async def test_config_a_b_a_discards_stale_in_flight_result(tmp_path):
    s = build(tmp_path, DISK)
    started = asyncio.Event()
    release = asyncio.Event()

    async def old_slow(monitor, context):
        started.set()
        await release.wait()
        return CheckResult(WARN, 90.0, "old")

    s.checker.set("disk-root", old_slow)
    s.service.prepare(T0)
    await s.service.fire_due(T0)
    await asyncio.wait_for(started.wait(), timeout=1)
    reload_monitors(s, DISK.replace("{warn: 85, crit: 95}", "{warn: 50, crit: 60}"), T0)
    reload_monitors(s, DISK, T0)
    s.checker.set("disk-root", CheckResult(OK, 50.0, "new"))
    await s.service.fire_due(T0 + timedelta(seconds=60))
    for _ in range(100):
        if state_repo(s).get("disk-root") is not None:
            break
        await asyncio.sleep(0.01)
    release.set()
    await s.service.wait_idle()
    state = state_repo(s).get("disk-root")
    assert state.status == OK and state.value == 50.0
    assert [(row[3]["state"], row[3]["summary"]) for row in events(s)] == [(OK, "new")]


async def test_stop_cancels_stubborn_checks_with_a_bounded_wait(tmp_path):
    s = build(tmp_path, DISK)
    started = asyncio.Event()

    async def stubborn(monitor, context):
        started.set()
        while True:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                await asyncio.sleep(5)

    s.checker.set("disk-root", stubborn)
    s.service.prepare(T0)
    await s.service.fire_due(T0)
    await asyncio.wait_for(started.wait(), timeout=1)
    began = time.monotonic()
    await asyncio.wait_for(s.service.stop(), 3.0)
    assert time.monotonic() - began < 2.0
    for task in s.service.running_tasks():
        task.cancel()
    await asyncio.gather(*s.service.running_tasks(), return_exceptions=True)
    assert state_repo(s).get("disk-root") is None and events(s) == []


async def test_long_valid_monitor_id_and_structured_fields_are_not_redacted(tmp_path):
    long_id = "my-very-long-monitor-identifier-1234"
    long_path = "/var/backups/very-long-backup-name-1234567890.tar.zst"
    long_unit = "very-long-service-unit-name-1234567890.service"
    yaml = f"""monitors:
  - id: {long_id}
    type: file_age
    params: {{path: "{long_path}"}}
    thresholds: {{warn: 26h, crit: 50h}}
"""
    s = build(tmp_path, yaml)
    s.checker.set(long_id, CheckResult(
        OK, 10.0, f"{long_path}: возраст 10 с", {"path": long_path, "units": [long_unit]}))
    s.service.prepare(T0)
    await fire(s, T0)
    view = s.service.get_view(long_id)
    assert view["id"] == long_id and view["type"] == "file_age"
    assert view["params"]["path"] == long_path
    assert view["details"] == {"path": long_path, "units": [long_unit]}
    state = state_repo(s).get(long_id)
    assert state.details == {"path": long_path, "units": [long_unit]}
    event = events(s)[0][3]
    assert event["monitor_id"] == long_id and event["details"] == state.details
    assert long_path in event["summary"]
    assert json.loads(s.meta.get(MONITOR_TYPES_KEY)) == {long_id: "file_age"}
    alert_text = messages(s)[0][1]["text"]
    assert long_id in alert_text and long_path in alert_text


async def test_long_unit_name_preserved_in_summary_and_details(tmp_path):
    long_unit = "very-long-service-unit-name-1234567890.service"
    yaml = f"""monitors:
  - id: svc
    type: service_active
    params: {{unit: "{long_unit}"}}
"""
    s = build(tmp_path, yaml)
    s.checker.set("svc", CheckResult(OK, True, f"{long_unit}: active",
                                     {"unit": long_unit, "scope": "system", "state": "active"}))
    s.service.prepare(T0)
    await fire(s, T0)
    event = events(s)[0][3]
    assert long_unit in event["summary"] and event["details"]["unit"] == long_unit
    assert long_unit in messages(s)[0][1]["text"]
    view = s.service.get_view("svc")
    assert view["params"]["unit"] == long_unit and view["details"]["unit"] == long_unit


# --- views -----------------------------------------------------------------


async def test_views_show_config_effective_defaults_and_state(tmp_path):
    yaml = """monitors:
  - id: disk-root
    type: disk_usage
    params: {path: /}
    thresholds: {warn: 85, crit: 95}
    debounce: 2m
    hysteresis: 2
"""
    policy_yaml = """defaults:
  monitor_interval: 45s
  monitor_timeout: 2s
  monitor_repeat_every: 10m
"""
    s = build(tmp_path, yaml, policy_yaml)
    before = s.service.views()
    assert before == [{
        "id": "disk-root", "type": "disk_usage", "params": {"path": "/"},
        "thresholds": {"warn": 85.0, "crit": 95.0},
        "interval": "45s", "timeout": "2s", "debounce": "2m", "hysteresis": 2.0,
        "repeat_every": "10m", "alert": True,
        "status": "unknown", "since": None, "value": None,
        "details": {}, "last_checked_at": None, "last_error": None,
        "consecutive_errors": 0, "pending_status": None, "pending_since": None,
        "last_notified_level": None, "last_notified_at": None,
    }]
    assert s.service.get_view("missing") is None

    s.checker.set("disk-root", CheckResult(WARN, 90.0, "disk 90", {"path": "/", "free": 10}))
    s.service.prepare(T0)
    await fire(s, T0)
    assert s.checker.calls[0].timeout == 2.0 and s.checker.calls[0].monitor.id == "disk-root"
    assert s.service.next_due() == T0 + timedelta(seconds=45)

    view = s.service.get_view("disk-root")
    assert view["status"] == "unknown" and view["pending_status"] == WARN   # debounce still waiting
    assert view["pending_since"] == format_utc(T0) and view["since"] == format_utc(T0)
    assert view["last_checked_at"] == format_utc(T0) and view["value"] == 90.0
    assert view["details"] == {"path": "/", "free": 10}

    s.checker.set("disk-root", CheckResult(WARN, 91.0, "disk 91", {"path": "/"}))
    await fire(s, T0 + timedelta(minutes=2))
    view = s.service.get_view("disk-root")
    assert view["status"] == WARN and view["since"] == format_utc(T0 + timedelta(minutes=2))
    assert view["pending_status"] is None and view["pending_since"] is None
    assert view["last_notified_level"] == WARN
    assert view["last_notified_at"] == format_utc(T0 + timedelta(minutes=2))
    assert view["value"] == 91.0 and view["last_error"] is None
    assert view["interval"] == "45s" and view["timeout"] == "2s" and view["repeat_every"] == "10m"

    s.checker.set("disk-root", RuntimeError("broken"))
    await fire(s, T0 + timedelta(minutes=5))
    view = s.service.get_view("disk-root")
    assert view["status"] == WARN and view["consecutive_errors"] == 1
    assert view["last_error"] == "RuntimeError: broken"
    assert view["last_checked_at"] == format_utc(T0 + timedelta(minutes=5))


async def test_views_respect_explicit_monitor_durations(tmp_path):
    yaml = """monitors:
  - id: svc
    type: service_active
    params: {unit: nginx.service}
    interval: 30s
    timeout: 7s
    repeat_every: 0s
"""
    s = build(tmp_path, yaml)
    view = s.service.get_view("svc")
    assert (view["interval"], view["timeout"], view["repeat_every"]) == ("30s", "7s", "0s")
    assert view["params"] == {"unit": "nginx.service", "scope": "system"}
    assert "thresholds" not in view
    assert view["debounce"] == "0s" and view["hysteresis"] == 0.0
