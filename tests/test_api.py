"""RPC API methods (plan Task 12): the plan's tests verbatim, then the failure modes of the spec."""

import json

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from assistantd.api import Api
from assistantd.audit import AuditLogger
from assistantd.config.loader import ConfigLoader, ConfigError
from assistantd.reminders import ReminderService
from assistantd.rpc import RpcDispatcher
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo
from assistantd.store.reminders import ReminderRepo
from assistantd.timeutil import format_utc


# --- tests from the plan ---------------------------------------------------


T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)

def make(tmp_path, reload_config=None, checks=None):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    loader = ConfigLoader(tmp_path); loader.load_initial()
    repo, outbox = ReminderRepo(db), OutboxRepo(db)
    svc = ReminderService(db=db, repo=repo, outbox=outbox, desktop_enabled=lambda: True,
                          telegram_enabled=lambda: True, now=lambda: T0)
    api = Api(version="0.1.0", started_at=T0, loader=loader, db=db, reminders=svc, outbox=outbox,
              audit=AuditLogger(db), status_extra=lambda: {"channels": {"desktop": True}},
              reload_config=reload_config, doctor_checks=checks, now=lambda: T0)
    d = RpcDispatcher(); api.register(d)
    return d, db, outbox, repo

async def call(d, method, params=None, id=1):
    raw = json.dumps({"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}})
    return json.loads(await d.handle_line(raw))

async def test_reminders_roundtrip_and_errors(tmp_path):
    d, db, outbox, repo = make(tmp_path)
    r = await call(d, "reminders.add", {"text": "tea", "in": "30m"})
    rid = r["result"]["id"]; assert r["result"]["text"] == "tea"
    assert (await call(d, "reminders.list"))["result"][0]["id"] == rid
    assert (await call(d, "reminders.snooze", {"id": rid, "minutes": 10}))["result"]["ok"] is True
    assert (await call(d, "reminders.done", {"id": rid}))["result"]["ok"] is True
    assert (await call(d, "reminders.done", {"id": rid}))["error"]["code"] == -32002
    assert (await call(d, "reminders.done", {"id": 999}))["error"]["code"] == -32001
    assert (await call(d, "reminders.add", {"text": " ", "in": "5m"}))["error"]["code"] == -32602
    assert (await call(d, "reminders.add", {"text": "x", "in": "5m", "at": "2026-12-19T10:00:00Z"}))["error"]["code"] == -32602

async def test_status_and_summary(tmp_path):
    d, db, outbox, repo = make(tmp_path)
    st = (await call(d, "system.status"))["result"]
    assert st["version"] == "0.1.0" and st["config_hash"] and st["counts"]["pending_reminders"] == 0
    assert st["channels"] == {"desktop": True}

async def test_config_reload_and_error_mapping(tmp_path):
    snap_box = {}
    async def ok_reload(): return ConfigLoader(tmp_path).load_initial()
    d, *_ = make(tmp_path, reload_config=ok_reload)
    assert (await call(d, "config.reload"))["result"]["reloaded"] is True
    async def bad_reload(): raise ConfigError(["desktop: bad"])
    d2, *_ = make(tmp_path / "b", reload_config=bad_reload)
    err = (await call(d2, "config.reload"))["error"]
    assert err["code"] == -32003 and "desktop: bad" in err["message"]


# --- own tests -------------------------------------------------------------


METHODS = ("system.status", "reminders.add", "reminders.list", "reminders.done", "reminders.snooze",
           "reminders.cancel", "config.reload", "doctor")
STATES = ("pending", "notified", "done", "cancelled")
# What `a_busy_daemon` leaves: all five differ, so a count shown under another's name is seen.
COUNTS = {"pending_reminders": 2, "notified_reminders": 1, "outbox_pending": 3, "queued_runs": 5, "active_alerts": 4}


class Clock:
    """One clock for the API, for the reminder service and for the audit log."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def built(tmp_path, *, status_extra=None, reload_config=None, checks=None, version="0.1.0", started_at=T0):
    """The API over a real database; everything that needs a clock reads the same one."""
    clock = Clock(T0)
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    loader = ConfigLoader(tmp_path, clock=clock); loader.load_initial()
    repo, outbox = ReminderRepo(db), OutboxRepo(db)
    audit = AuditLogger(db, now_fn=clock)
    svc = ReminderService(db=db, repo=repo, outbox=outbox, desktop_enabled=lambda: True,
                          telegram_enabled=lambda: True, now=clock, audit=audit)
    api = Api(version=version, started_at=started_at, loader=loader, db=db, reminders=svc, outbox=outbox,
              audit=audit, status_extra=status_extra or (lambda: {}), reload_config=reload_config,
              doctor_checks=checks, now=clock)
    dispatcher = RpcDispatcher(); api.register(dispatcher)
    return SimpleNamespace(d=dispatcher, db=db, outbox=outbox, repo=repo, svc=svc, loader=loader, api=api,
                           clock=clock)


def refused(answer: dict) -> tuple[int, str]:
    assert "result" not in answer
    return answer["error"]["code"], answer["error"]["message"]


def audit_rows(db, action: str) -> list[tuple]:
    return [tuple(row) for row in db.conn.execute(
        "SELECT actor, actor_id, target, result, detail FROM audit_log WHERE action = ? ORDER BY id", (action,))]


async def add(b, text: str, in_: str) -> int:
    return (await call(b.d, "reminders.add", {"text": text, "in": in_}))["result"]["id"]


async def a_busy_daemon(tmp_path, **options):
    """Five reminders (two fired, one of them finished, another one cancelled), messages, runs and monitors."""
    b = built(tmp_path, **options)
    for text, in_ in (("a", "10m"), ("b", "20m"), ("c", "30m"), ("d", "1h"), ("e", "2h")):
        await add(b, text, in_)
    b.clock.now = T0 + timedelta(minutes=25)
    await b.svc.fire_due(b.clock())                           # a and b wait for a reaction
    await call(b.d, "reminders.done", {"id": 1})
    await call(b.d, "reminders.cancel", {"id": 4})
    for _ in range(2):                                         # not about any reminder
        b.outbox.enqueue(channel="desktop", payload={"text": "x"}, now=b.clock())
    b.outbox.mark_dead(b.outbox.due(b.clock())[-1].id, attempts=5, error="nobody home")
    stamp = format_utc(b.clock())
    for run_id, status in (("r1", "queued"), ("r2", "queued"), ("r3", "queued"), ("r4", "queued"), ("r5", "queued"),
                           ("r6", "running"), ("r7", "succeeded")):
        b.db.conn.execute("INSERT INTO runs (id, def_type, def_id, trigger_type, status, created_at) "
                          "VALUES (?, 'job', 'backup', 'manual', ?, ?)", (run_id, status, stamp))
    for monitor_id, status in (("disk", "warn"), ("cpu", "crit"), ("net", "unknown"), ("temp", "warn"), ("mem", "ok")):
        b.db.conn.execute("INSERT INTO monitor_state (monitor_id, status) VALUES (?, ?)", (monitor_id, status))
    b.clock.now = T0 + timedelta(days=1, hours=2, minutes=3, seconds=4)
    return b


# registration


async def test_every_method_answers_to_its_name(tmp_path):
    d, *_ = make(tmp_path)
    for method in METHODS:
        answer = await call(d, method)
        assert answer.get("error", {}).get("code") != -32601, method


# reminders.add


async def test_added_by_a_moment_or_by_a_duration(tmp_path):
    b = built(tmp_path)
    answer = await call(b.d, "reminders.add", {"text": "tea", "at": "2026-12-19T12:00:00+03:00"})
    assert answer["result"] == {"id": 1, "text": "tea", "due_at": "2026-12-19T09:00:00.000Z", "status": "pending",
                                "created_by": "user", "misfire": False, "snooze_count": 0}
    b.clock.now = T0 + timedelta(hours=1)
    by_duration = await call(b.d, "reminders.add", {"text": "walk", "in": "90m"})
    assert by_duration["result"]["due_at"] == "2026-12-19T11:30:00.000Z"
    by_name = await call(b.d, "reminders.add", {"text": "call", "in_": "1h"})
    assert by_name["result"]["due_at"] == "2026-12-19T11:00:00.000Z"
    assert b.repo.get(3).created_by == "user"


async def test_a_moment_without_a_zone_is_read_in_the_clock_of_this_machine(tmp_path):
    b = built(tmp_path)
    local = datetime.fromisoformat("2026-12-19T12:00").replace(tzinfo=datetime.now().astimezone().tzinfo)
    answer = await call(b.d, "reminders.add", {"text": "tea", "at": "2026-12-19T12:00"})
    assert answer["result"]["due_at"] == format_utc(local)


@pytest.mark.parametrize("params, message", [
    ({"text": "tea"}, "exactly one of 'at' or 'in' is needed"),
    ({"in": "5m"}, "text: Field required"),
    ({"text": "tea", "at": "2026-12-19T12:00:00Z", "in": "5m"}, "exactly one of 'at' or 'in' is needed"),
    ({"text": "tea", "at": "tomorrow"}, "at: expected an ISO timestamp like 2026-12-19T10:00:00Z"),
    ({"text": "tea", "at": 5}, "at: Input should be a valid string"),
    ({"text": "tea", "in": "five"}, "in: expected duration like 15m"),
    ({"text": "tea", "in": "30"}, "in: expected duration like 15m"),
    ({"text": "tea", "in": "999999999d"}, "in: duration is too large"),
    ({"text": "tea", "at": "9999-12-31T23:30:00-01:00"}, "at: the moment does not fit the calendar"),
    ({"text": "tea", "in": "5m", "user": "root"}, "user: Extra inputs are not permitted"),
    ({"text": "   ", "in": "5m"}, "text: reminder text must not be empty"),
    ({"text": "x" * 4097, "in": "5m"}, "text: reminder text must not be longer than 4096 characters"),
])
async def test_a_refused_add_names_the_parameter_and_leaves_nothing_behind(tmp_path, caplog, params, message):
    b = built(tmp_path)
    assert refused(await call(b.d, "reminders.add", params)) == (-32602, message)
    assert b.repo.list() == []
    assert not [record for record in caplog.records if record.exc_info]


# reminders.list


async def test_the_list_shows_the_reminders_in_the_state_asked_for(tmp_path):
    b = built(tmp_path)
    tea, walk, phone = [await add(b, text, in_) for text, in_ in (("tea", "30m"), ("walk", "10m"), ("phone", "2h"))]
    everything = (await call(b.d, "reminders.list"))["result"]
    assert [shown["id"] for shown in everything] == [walk, tea, phone]        # by the moment each is due
    assert (await call(b.d, "reminders.list", {"status": None}))["result"] == everything
    assert (await call(b.d, "reminders.done", {"id": tea}))["result"] == {"ok": True}
    assert (await call(b.d, "reminders.cancel", {"id": walk}))["result"] == {"ok": True}
    by_state = {state: [shown["id"] for shown in (await call(b.d, "reminders.list", {"status": state}))["result"]]
                for state in STATES}
    assert by_state == {"pending": [phone], "notified": [], "done": [tea], "cancelled": [walk]}
    assert [(shown["id"], shown["status"]) for shown in (await call(b.d, "reminders.list"))["result"]] == [
        (walk, "cancelled"), (tea, "done"), (phone, "pending")]
    assert refused(await call(b.d, "reminders.list", {"status": "finished"})) == (
        -32602, "status: Input should be 'pending', 'notified', 'done' or 'cancelled'")
    assert refused(await call(b.d, "reminders.list", {"status": "done", "limit": 5}))[0] == -32602


# reminders.done / snooze / cancel


async def test_a_fired_reminder_can_be_postponed(tmp_path):
    b = built(tmp_path)
    tea = await add(b, "tea", "30m")
    b.clock.now = T0 + timedelta(minutes=30)
    await b.svc.fire_due(b.clock())
    assert (await call(b.d, "reminders.list", {"status": "notified"}))["result"][0]["misfire"] is False
    b.clock.now = T0 + timedelta(minutes=40)
    assert (await call(b.d, "reminders.snooze", {"id": tea, "minutes": 5}))["result"] == {"ok": True}
    assert [(shown["due_at"], shown["snooze_count"]) for shown in (await call(b.d, "reminders.list", {"status": "pending"}))["result"]] == [
        ("2026-12-19T09:45:00.000Z", 1)]
    assert (await call(b.d, "reminders.snooze", {"id": tea, "minutes": 10080}))["result"] == {"ok": True}
    assert (await call(b.d, "reminders.list"))["result"][0]["snooze_count"] == 2


async def test_a_reminder_that_was_missed_is_shown_as_missed(tmp_path):
    b = built(tmp_path)
    tea = await add(b, "tea", "30m")
    b.clock.now = T0 + timedelta(days=1)
    await b.svc.fire_due(b.clock())
    shown = (await call(b.d, "reminders.list", {"status": "notified"}))["result"]
    assert [(item["id"], item["misfire"]) for item in shown] == [(tea, True)]


async def test_changes_are_audited_as_made_by_the_user(tmp_path):
    b = built(tmp_path)
    tea = await add(b, "tea", "30m")
    await call(b.d, "reminders.snooze", {"id": tea, "minutes": 5})
    await call(b.d, "reminders.done", {"id": tea})
    await call(b.d, "reminders.cancel", {"id": tea})
    await call(b.d, "reminders.done", {"id": 999})
    assert audit_rows(b.db, "reminders.create") == [("user", "user", str(tea), "ok", None)]
    assert audit_rows(b.db, "reminders.snooze") == [("user", "user", str(tea), "ok", None)]
    assert audit_rows(b.db, "reminders.done") == [("user", "user", str(tea), "ok", None)]
    assert audit_rows(b.db, "reminders.cancel") == []                  # a refusal changes nothing


@pytest.mark.parametrize("method, params, message", [
    ("reminders.done", {}, "id: Field required"),
    ("reminders.done", {"id": "3"}, "id: Input should be a valid integer"),
    ("reminders.done", {"id": 3.0}, "id: Input should be a valid integer"),
    ("reminders.done", {"id": True}, "id: Input should be a valid integer"),
    ("reminders.done", {"id": 0}, "id: Input should be greater than 0"),
    ("reminders.done", {"id": -7}, "id: Input should be greater than 0"),
    ("reminders.done", {"id": 3, "minutes": 5}, "minutes: Extra inputs are not permitted"),
    ("reminders.cancel", {"id": [3]}, "id: Input should be a valid integer"),
    ("reminders.snooze", {"id": 3}, "minutes: Field required"),
    ("reminders.snooze", {"id": 3, "minutes": "5"}, "minutes: Input should be a valid integer"),
    ("reminders.snooze", {"id": 3, "minutes": 5.5}, "minutes: Input should be a valid integer"),
])
async def test_an_id_or_a_number_that_only_looks_like_one_is_refused(tmp_path, method, params, message):
    b = built(tmp_path)
    await add(b, "tea", "30m")
    assert refused(await call(b.d, method, params)) == (-32602, message)
    assert [(shown["status"], shown["snooze_count"], shown["due_at"])
            for shown in (await call(b.d, "reminders.list"))["result"]] == [("pending", 0, "2026-12-19T09:30:00.000Z")]


async def test_a_snooze_outside_a_week_hears_its_bounds(tmp_path):
    b = built(tmp_path)
    tea = await add(b, "tea", "30m")
    for minutes in (0, -5, 10081):
        answer = await call(b.d, "reminders.snooze", {"id": tea, "minutes": minutes})
        assert refused(answer) == (-32602, "snooze minutes must be between 1 and 10080")
    assert b.repo.get(tea).snooze_count == 0


async def test_what_is_missing_and_what_is_over_are_told_apart(tmp_path):
    b = built(tmp_path)
    tea = await add(b, "tea", "30m")
    await call(b.d, "reminders.cancel", {"id": tea})
    for method in ("reminders.done", "reminders.cancel", "reminders.snooze"):
        params = {"id": tea} | ({"minutes": 5} if method == "reminders.snooze" else {})
        assert refused(await call(b.d, method, params)) == (-32002, "reminder 1 is already finished")
    for method in ("reminders.done", "reminders.cancel", "reminders.snooze"):
        params = {"id": 999} | ({"minutes": 5} if method == "reminders.snooze" else {})
        assert refused(await call(b.d, method, params)) == (-32001, "reminder 999 does not exist")
    assert b.repo.get(tea).status == "cancelled"


# system.status


async def test_status_counts_what_the_daemon_has_in_hands(tmp_path):
    b = built(tmp_path)
    assert (await call(b.d, "system.status"))["result"] == {
        "version": "0.1.0", "uptime_seconds": 0, "config_hash": b.loader.snapshot.config_hash,
        "counts": dict.fromkeys(COUNTS, 0)}
    b = await a_busy_daemon(tmp_path / "busy", version="0.2.0-rc.1")
    status = (await call(b.d, "system.status"))["result"]
    assert status == {"version": "0.2.0-rc.1", "uptime_seconds": 93784,
                      "config_hash": b.loader.snapshot.config_hash, "counts": COUNTS}
    assert type(status["uptime_seconds"]) is int


async def test_the_summary_says_in_words_what_the_status_says_in_numbers(tmp_path):
    b = await a_busy_daemon(tmp_path, status_extra=lambda: {"channels": {"desktop": True, "telegram": False}})
    assert b.api.status_summary() == (
        "assistantd 0.1.0, работает 1 д 2 ч\n"
        "Напоминания: 2 предстоящих, 1 ждут реакции\n"
        "На отправку: 3; в очереди запусков: 5; активных алертов: 4\n"
        "Каналы: desktop ✓, telegram ✗")
    plain = await a_busy_daemon(tmp_path / "plain")
    assert plain.api.status_summary().splitlines() == [
        "assistantd 0.1.0, работает 1 д 2 ч",
        "Напоминания: 2 предстоящих, 1 ждут реакции",
        "На отправку: 3; в очереди запусков: 5; активных алертов: 4"]


@pytest.mark.parametrize("seconds, shown", [
    (0, "0 с"), (45, "45 с"), (59, "59 с"), (60, "1 мин 0 с"), (125, "2 мин 5 с"), (3599, "59 мин 59 с"),
    (3600, "1 ч 0 мин"), (7380, "2 ч 3 мин"), (86399, "23 ч 59 мин"), (86400, "1 д 0 ч"), (93784, "1 д 2 ч"),
])
async def test_how_long_the_daemon_works_is_said_at_the_scale_that_fits(tmp_path, seconds, shown):
    b = built(tmp_path)
    b.clock.now = T0 + timedelta(seconds=seconds)
    assert b.api.status_summary().splitlines()[0] == f"assistantd 0.1.0, работает {shown}"


# config.reload


async def test_reload_goes_through_the_loader_when_the_daemon_gave_no_way_of_its_own(tmp_path):
    b = built(tmp_path)
    before = b.loader.snapshot.config_hash
    (tmp_path / "policy.yaml").write_text("- not a mapping of sections\n")
    answer = await call(b.d, "config.reload")
    assert refused(answer) == (-32003, "policy.yaml: the document must be a mapping of sections")
    assert b.loader.snapshot.config_hash == before                  # what worked is kept
    (tmp_path / "policy.yaml").write_text("desktop:\n  enabled: false\n")
    answer = await call(b.d, "config.reload")
    after = b.loader.snapshot.config_hash
    assert answer["result"] == {"reloaded": True, "config_hash": after} and after != before
    assert (await call(b.d, "system.status"))["result"]["config_hash"] == after
    assert audit_rows(b.db, "config.reload") == [
        ("user", None, None, "error", "policy.yaml: the document must be a mapping of sections"),
        ("user", None, None, "ok", after)]


async def test_reload_goes_the_way_the_daemon_shows_and_leaves_a_row_about_it(tmp_path):
    holder: dict = {}
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "policy.yaml").write_text("desktop:\n  enabled: false\n")

    async def the_daemons_way():
        holder["asked"] = holder.get("asked", 0) + 1
        return holder["loader"].reload()

    b = built(tmp_path, reload_config=the_daemons_way)
    holder["loader"] = ConfigLoader(tmp_path / "elsewhere"); holder["loader"].load_initial()
    answer = await call(b.d, "config.reload")
    elsewhere = holder["loader"].snapshot.config_hash
    assert answer["result"] == {"reloaded": True, "config_hash": elsewhere}
    assert elsewhere != b.loader.snapshot.config_hash       # reported is what the way returned, not the API's own loader
    assert holder["asked"] == 1
    assert audit_rows(b.db, "config.reload") == [("user", None, None, "ok", elsewhere)]


# doctor


async def test_doctor_tells_what_it_was_given_to_check_and_nothing_more(tmp_path):
    b = built(tmp_path)
    assert (await call(b.d, "doctor"))["result"] == {"checks": []}
    assert refused(await call(b.d, "doctor", {"verbose": True})) == (-32602, "verbose: Extra inputs are not permitted")
    asked = []
    checks = [{"name": "database", "ok": True}, {"name": "socket", "ok": False, "detail": "busy"}]

    async def doctor_checks():
        asked.append(1)
        return checks

    b = built(tmp_path / "with", checks=doctor_checks)
    assert (await call(b.d, "doctor"))["result"] == {"checks": checks}
    assert asked == [1]


async def test_the_methods_without_parameters_refuse_them(tmp_path):
    b = built(tmp_path)
    assert refused(await call(b.d, "system.status", {"verbose": True})) == (-32602, "verbose: Extra inputs are not permitted")
    assert refused(await call(b.d, "config.reload", {"force": True})) == (-32602, "force: Extra inputs are not permitted")
    assert audit_rows(b.db, "config.reload") == []                     # refused before anything was done
