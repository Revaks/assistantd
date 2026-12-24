"""Monitor storage layer: monitor_state, events and the in-process event bus."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

from assistantd.bus import Event, EventBus
from assistantd.store.db import Database
from assistantd.store.events import EVENT_MONITOR_STATE, EventRepo
from assistantd.store.migrations import apply_migrations
from assistantd.store.monitors import MonitorState, MonitorStateRepo
from assistantd.timeutil import parse_utc

T0 = datetime(2026, 12, 24, 12, 0, 0, 123000, tzinfo=timezone.utc)


def opened(tmp_path):
    db = Database(tmp_path / "s.db")
    db.open()
    apply_migrations(db.conn)
    return db


def test_monitor_state_roundtrip_and_update(tmp_path):
    db = opened(tmp_path)
    repo = MonitorStateRepo(db)
    state = MonitorState(
        monitor_id="disk-root", status="warn", since=T0, value=91.5, details={"path": "/", "units": ["a"]},
        last_checked_at=T0 + timedelta(seconds=5), last_error="old error", consecutive_errors=2,
        pending_status="crit", pending_since=T0 + timedelta(seconds=1),
        last_notified_level="warn", last_notified_at=T0 + timedelta(seconds=2))
    with db.transaction():
        repo.upsert(state)
    loaded = repo.get("disk-root")
    assert loaded == state
    assert loaded.since == T0 and loaded.pending_since == T0 + timedelta(seconds=1)
    assert loaded.last_notified_at == T0 + timedelta(seconds=2)
    assert repo.get("missing") is None
    assert repo.all_states() == [state]

    updated = MonitorState(
        monitor_id="disk-root", status="ok", since=T0 + timedelta(minutes=1), value=False, details={"k": 1},
        last_checked_at=T0 + timedelta(minutes=1), last_error=None, consecutive_errors=0,
        pending_status=None, pending_since=None, last_notified_level=None, last_notified_at=None)
    with db.transaction():
        repo.upsert(updated)
    assert repo.get("disk-root") == updated
    assert repo.all_states() == [updated]

    with db.transaction():
        repo.upsert(MonitorState(monitor_id="a-mon", status="unknown"))
        repo.upsert(MonitorState(monitor_id="b-mon", status="crit"))
    assert [item.monitor_id for item in repo.all_states()] == ["a-mon", "b-mon", "disk-root"]
    with db.transaction():
        assert repo.delete("a-mon") is True
    assert repo.delete("a-mon") is False
    assert repo.get("a-mon") is None


def test_monitor_state_none_value_and_empty_details(tmp_path):
    db = opened(tmp_path)
    repo = MonitorStateRepo(db)
    with db.transaction():
        repo.upsert(MonitorState(monitor_id="mon", status="unknown", value=None, details=None))
    loaded = repo.get("mon")
    assert loaded.value is None and loaded.details == {}
    row = db.conn.execute(
        "SELECT value_json, details_json FROM monitor_state WHERE monitor_id = 'mon'").fetchone()
    assert row["value_json"] == "null" and row["details_json"] == "{}"


def test_events_append_and_latest_for_monitor(tmp_path):
    db = opened(tmp_path)
    repo = EventRepo(db)
    with db.transaction():
        first = repo.append(event_type=EVENT_MONITOR_STATE, payload={"monitor_id": "a", "state": "ok"}, ts=T0)
    with db.transaction():
        second = repo.append(event_type=EVENT_MONITOR_STATE, payload={"monitor_id": "a", "state": "warn"}, ts=T0)
        other = repo.append(event_type=EVENT_MONITOR_STATE, payload={"monitor_id": "b", "state": "crit"}, ts=T0)
    assert second > first
    assert repo.latest_for_monitor("a") == {"monitor_id": "a", "state": "warn"}
    assert repo.latest_for_monitor("b") == {"monitor_id": "b", "state": "crit"}
    assert repo.latest_for_monitor("missing") is None
    with db.transaction():
        repo.append(event_type="other.event", payload={"monitor_id": "a", "state": "ok"}, ts=T0)
        db.conn.execute("INSERT INTO events (ts, type, payload_json) VALUES (?, ?, ?)",
                        ("2026-12-24T12:00:00.000Z", EVENT_MONITOR_STATE, "not-json"))
    assert repo.latest_for_monitor("a") == {"monitor_id": "a", "state": "warn"}
    rows = db.conn.execute("SELECT id, ts, type, payload_json FROM events ORDER BY id").fetchall()
    assert [row["id"] for row in rows[:3]] == [first, second, other]
    assert parse_utc(rows[0]["ts"]) == T0
    assert json.loads(rows[1]["payload_json"]) == {"monitor_id": "a", "state": "warn"}


def test_event_append_returns_incrementing_ids(tmp_path):
    db = opened(tmp_path)
    repo = EventRepo(db)
    with db.transaction():
        ids = [repo.append(event_type="x", payload={}, ts=T0 + timedelta(seconds=index)) for index in range(3)]
    assert ids == sorted(set(ids)) and len(ids) == 3


async def test_event_bus_delivers_in_order_and_isolates_failures():
    bus = EventBus()
    seen: list[str] = []

    def sync_handler(event: Event) -> None:
        seen.append(f"sync:{event.id}")

    async def async_handler(event: Event) -> None:
        await asyncio.sleep(0)
        seen.append(f"async:{event.id}")

    def broken(event: Event) -> None:
        raise RuntimeError("boom")

    bus.subscribe(sync_handler)
    bus.subscribe(broken)
    bus.subscribe(async_handler)
    await bus.publish(Event(id=1, type=EVENT_MONITOR_STATE, ts=T0, payload={"monitor_id": "a"}))
    await bus.publish(Event(id=2, type=EVENT_MONITOR_STATE, ts=T0, payload={"monitor_id": "a"}))
    assert seen == ["sync:1", "async:1", "sync:2", "async:2"]


async def test_event_bus_awaits_each_subscriber_before_the_next():
    bus = EventBus()
    order: list[str] = []

    async def slow(event: Event) -> None:
        order.append("slow-start")
        await asyncio.sleep(0.01)
        order.append("slow-end")

    def fast(event: Event) -> None:
        order.append("fast")

    bus.subscribe(slow)
    bus.subscribe(fast)
    await bus.publish(Event(id=1, type="x", ts=T0, payload={}))
    assert order == ["slow-start", "slow-end", "fast"]


async def test_event_bus_serializes_concurrent_publishes():
    bus = EventBus()
    order: list[str] = []

    async def handler(event: Event) -> None:
        order.append(f"start{event.id}")
        await asyncio.sleep(0.02)
        order.append(f"end{event.id}")

    bus.subscribe(handler)
    await asyncio.gather(
        bus.publish(Event(id=1, type="x", ts=T0, payload={})),
        bus.publish(Event(id=2, type="x", ts=T0, payload={})))
    assert order in (["start1", "end1", "start2", "end2"], ["start2", "end2", "start1", "end1"])
