"""Telegram commands and buttons (plan Task 10): the plan's tests verbatim, then the failure modes of the spec."""

import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from assistantd.audit import AuditLogger
from assistantd.channels.telegram_commands import (
    NO_REMINDERS,
    USAGE,
    ParsedCommand,
    TelegramCommandHandler,
    parse_command,
)
from assistantd.reminders import ReminderService
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.outbox import OutboxRepo
from assistantd.store.processed import ProcessedRepo
from assistantd.store.reminders import ReminderRepo


# --- tests from the plan ---------------------------------------------------


T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)

def test_parse_command_variants():
    assert parse_command("/status@bot").kind == "status"
    assert parse_command("/remind in 30m Позвонить маме") == parse_command("/REMIND in 30m Позвонить маме")
    c = parse_command("/remind in 30m Позвонить маме")
    assert (c.kind, c.duration, c.text) == ("remind_in", "30m", "Позвонить маме")
    c2 = parse_command("/remind at 2026-12-20T09:00:00+03:00 Созвон")
    assert (c2.kind, c2.at, c2.text) == ("remind_at", "2026-12-20T09:00:00+03:00", "Созвон")
    assert parse_command("/cancel 42").reminder_id == 42
    assert parse_command("hello").kind == "unknown"

def make(tmp_path, allowed={1}):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    repo, outbox = ReminderRepo(db), OutboxRepo(db)
    svc = ReminderService(db=db, repo=repo, outbox=outbox,
                          desktop_enabled=lambda: True, telegram_enabled=lambda: True,
                          now=lambda: T0)
    h = TelegramCommandHandler(db=db, reminders=svc, outbox=outbox, processed=ProcessedRepo(db),
                               allowed_user_ids=set(allowed), status_provider=lambda: "STATUS",
                               now=lambda: T0)
    return h, svc, repo, outbox, db

async def test_allowed_user_remind_and_duplicate_update(tmp_path):
    h, svc, repo, outbox, db = make(tmp_path)
    ok = await h.handle_update(update_id=10, user_id=1, chat_id=1, chat_type="private",
                               text="/remind in 30m tea")
    assert ok is True
    assert repo.list()[0].text == "tea" and repo.list()[0].created_by == "telegram"
    msgs = outbox.due(T0 + timedelta(seconds=1))
    assert len(msgs) == 1 and msgs[0].channel == "telegram" and msgs[0].payload["chat_id"] == 1
    assert await h.handle_update(update_id=10, user_id=1, chat_id=1, chat_type="private",
                                 text="/remind in 30m tea") is False
    assert len(repo.list()) == 1

async def test_foreign_user_and_group_ignored(tmp_path):
    h, svc, repo, outbox, db = make(tmp_path, allowed={1})
    assert await h.handle_update(update_id=1, user_id=2, chat_id=2, chat_type="private",
                                 text="/remind in 1m x") is False
    assert await h.handle_update(update_id=2, user_id=1, chat_id=-5, chat_type="group",
                                 text="/status") is False
    assert repo.list() == [] and outbox.count_pending() == 0

async def test_invalid_remind_replies_usage_and_creates_nothing(tmp_path):
    h, svc, repo, outbox, db = make(tmp_path)
    assert await h.handle_update(update_id=3, user_id=1, chat_id=1, chat_type="private",
                                 text="/remind in 30x bad") is True
    assert repo.list() == []
    msg = outbox.due(T0 + timedelta(seconds=1))[0]
    assert "Ошибка" in msg.payload["text"] and msg.payload["chat_id"] == 1

async def test_buttons_done_and_snooze(tmp_path):
    h, svc, repo, outbox, db = make(tmp_path)
    await h.handle_update(update_id=4, user_id=1, chat_id=1, chat_type="private", text="/remind in 1m x")
    rid = repo.list()[0].id
    await h.handle_update(update_id=5, user_id=1, chat_id=1, chat_type="private",
                          callback_data=f"reminder:snooze:{rid}:10")
    assert repo.get(rid).snooze_count == 1
    await h.handle_update(update_id=6, user_id=1, chat_id=1, chat_type="private",
                          callback_data=f"reminder:done:{rid}")
    assert repo.get(rid).status == "done"


# --- own tests -------------------------------------------------------------


ME = dict(user_id=1, chat_id=1, chat_type="private")
A_MOMENT_LATER = T0 + timedelta(seconds=1)


def built(tmp_path, allowed=(1,), **handler_options):
    """The plan's make(), with room for the callbacks and whatever else the handler takes."""
    db = Database(tmp_path / "s.db")
    db.open()
    apply_migrations(db.conn)
    repo, outbox = ReminderRepo(db), OutboxRepo(db)
    svc = ReminderService(db=db, repo=repo, outbox=outbox, desktop_enabled=lambda: True,
                          telegram_enabled=lambda: True, now=lambda: T0, audit=AuditLogger(db))
    options = dict(db=db, reminders=svc, outbox=outbox, processed=ProcessedRepo(db),
                   allowed_user_ids=set(allowed), status_provider=lambda: "STATUS", now=lambda: T0)
    handler = TelegramCommandHandler(**{**options, **handler_options})
    return SimpleNamespace(db=db, svc=svc, repo=repo, outbox=outbox, h=handler)


async def send(handler, update_id, text=None, callback_data=None, **who):
    return await handler.handle_update(update_id=update_id, text=text, callback_data=callback_data,
                                       **{**ME, **who})


def replies(outbox):
    return [message.payload["text"] for message in outbox.due(A_MOMENT_LATER)]


def processed_count(db):
    return db.conn.execute("SELECT COUNT(*) FROM processed_messages").fetchone()[0]


@pytest.mark.parametrize("text, expected", [
    ("/status", ParsedCommand("status")),
    ("/REMINDERS@my_bot", ParsedCommand("reminders")),
    ("/help", ParsedCommand("help")),
    ("/status now", ParsedCommand("unknown")),               # the plain commands take no arguments
    ("/cancel", ParsedCommand("unknown")),
    ("/cancel 7x", ParsedCommand("unknown")),
    ("/cancel -7", ParsedCommand("unknown")),
    ("/cancel 7 8", ParsedCommand("unknown")),
    ("/remind in 30m", ParsedCommand("unknown")),            # nothing to remind of
    ("/remind on 30m tea", ParsedCommand("unknown")),
    ("/remind", ParsedCommand("unknown")),
    ("/remindex in 1m tea", ParsedCommand("unknown")),
    ("/", ParsedCommand("unknown")),
    ("", ParsedCommand("unknown")),
    ("   ", ParsedCommand("unknown")),
    ("status", ParsedCommand("unknown")),
    ("xstatus", ParsedCommand("unknown")),                  # a command starts with the slash, a word does not
    ("xremind in 1m tea", ParsedCommand("unknown")),
])
def test_what_is_not_a_command(text, expected):
    assert parse_command(text) == expected


def test_the_text_of_a_reminder_keeps_its_case_its_lines_and_its_spacing():
    assert parse_command("/Remind@Bot IN 10m   Позвонить\n  маме  ") == ParsedCommand(
        "remind_in", text="Позвонить\n  маме", duration="10m")
    assert parse_command("/remind at 2026-12-20T09:00 Созвон\nс клиентом") == ParsedCommand(
        "remind_at", text="Созвон\nс клиентом", at="2026-12-20T09:00")


def without_clock(text):
    """The answer with its local time replaced: that time is the machine's, not the test's."""
    return re.sub(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", "<когда>", text)


async def test_every_command_gets_exactly_one_answer_through_the_outbox(tmp_path):
    s = built(tmp_path)
    asked = [("/status", "STATUS"),
             ("/help", USAGE),
             ("привет", USAGE),                                             # free text: the list of commands
             ("/reminders", NO_REMINDERS),
             ("/remind in 1h чай", "✅ Напоминание #1 создано на <когда>"),   # due at 10:00 UTC
             ("/remind at 2026-12-19T12:00:00+03:00 звони", "✅ Напоминание #2 создано на <когда>"),   # 09:00 UTC
             ("/reminders", "#2 <когда> звони\n#1 <когда> чай"),             # the one due first comes first
             ("/cancel 1", "✅ Напоминание #1 отменено."),
             ("/cancel 1", "Ошибка: напоминание #1 уже завершено."),
             ("/cancel 99", "Ошибка: напоминание #99 не найдено.")]
    for update_id, (text, _) in enumerate(asked, start=1):
        assert await send(s.h, update_id, text) is True
    messages = s.outbox.due(A_MOMENT_LATER)
    assert [(m.channel, m.payload["chat_id"]) for m in messages] == [("telegram", 1)] * len(asked)
    assert [without_clock(m.payload["text"]) for m in messages] == [expected for _, expected in asked]
    assert [(r.id, r.status) for r in s.repo.list()] == [(2, "pending"), (1, "cancelled")]   # listed by due time


@pytest.mark.parametrize("text, expected", [
    ("/remind in 30x bad", "Ошибка: «30x» — не похоже на интервал. Пример: 30m, 2h, 1d."),
    ("/remind in 9999999d чай", "Ошибка: «9999999d» — не похоже на интервал. Пример: 30m, 2h, 1d."),
    ("/remind at завтра bad", "Ошибка: «завтра» — не похоже на дату и время. Пример: 2026-12-20T09:00."),
    ("/remind at 9999-12-31T23:30:00-01:00 чай",
     "Ошибка: «9999-12-31T23:30:00-01:00» — не похоже на дату и время. Пример: 2026-12-20T09:00."),
    ("/remind in 10m " + "д" * 5000, "Ошибка: напоминание не создано ("),
])
async def test_a_remind_that_cannot_be_understood_changes_nothing_and_says_why(tmp_path, text, expected):
    s = built(tmp_path)
    assert await send(s.h, 3, text) is True
    assert s.repo.list() == []
    answer = replies(s.outbox)
    assert len(answer) == 1 and answer[0].startswith(expected) and "Traceback" not in answer[0]
    assert s.db.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0


async def test_buttons_change_the_reminder_and_say_so(tmp_path):
    s = built(tmp_path)
    await send(s.h, 1, "/remind in 1m x")
    asked = [(2, "reminder:snooze:1:5", "✅ Напоминание #1 отложено на 5 мин."),
             (3, "reminder:snooze:1:60", "✅ Напоминание #1 отложено на 60 мин."),
             (4, "reminder:done:1", "✅ Напоминание #1 выполнено."),
             (5, "reminder:done:1", "Ошибка: напоминание #1 уже завершено."),
             (6, "reminder:done:99", "Ошибка: напоминание #99 не найдено."),
             (7, "reminder:snooze:99:10", "Ошибка: напоминание #99 не найдено.")]
    for update_id, callback_data, expected in asked:
        assert [await send(s.h, update_id, callback_data=callback_data), replies(s.outbox)[-1]] == [True, expected]
    reminder = s.repo.get(1)
    assert (reminder.status, reminder.snooze_count, reminder.due_at) == ("done", 2, T0 + timedelta(minutes=60))
    assert [(row[0], row[1]) for row in s.db.conn.execute(
        "SELECT action, actor_id FROM audit_log ORDER BY id")] == [
        ("reminders.create", "telegram"), ("reminders.snooze", "telegram"), ("reminders.snooze", "telegram"),
        ("reminders.done", "telegram")]


@pytest.mark.parametrize("callback_data", [
    "reminder:done", "reminder:done:x", "reminder:done:1:extra", "reminder:snooze:1", "reminder:snooze:1:x",
    "reminder:snooze:1:0", "reminder:snooze:1:-5", "confirm:5:approve",
    "job:run:1", "rule:enable:1:5",                         # buttons of features that are not here (yet)
])
async def test_a_button_that_means_nothing_here_gets_an_error_and_changes_nothing(tmp_path, callback_data):
    s = built(tmp_path)
    await send(s.h, 1, "/remind in 1m x")
    assert await send(s.h, 2, callback_data=callback_data) is True
    assert len(replies(s.outbox)) == 2 and "Ошибка" in replies(s.outbox)[-1]
    reminder = s.repo.get(1)
    assert (reminder.status, reminder.snooze_count, reminder.due_at) == ("pending", 0, T0 + timedelta(minutes=1))


async def test_an_update_is_handled_once_whatever_it_carried(tmp_path):
    s = built(tmp_path)
    assert await send(s.h, 5, "/remind in 1m tea") is True
    assert await send(s.h, 5, "/remind in 1m tea") is False                    # delivered again after a hiccup
    assert await send(s.h, 5, callback_data="reminder:done:1") is False       # even with another content
    assert [(r.text, r.status) for r in s.repo.list()] == [("tea", "pending")]
    assert len(replies(s.outbox)) == 1


async def test_updates_that_are_ignored_are_not_kept_and_cost_nothing(tmp_path):
    s = built(tmp_path)
    assert await send(s.h, 1, "/status", user_id=2) is False
    assert await send(s.h, 2, "/remind in 1m x", user_id=2) is False
    assert await send(s.h, 3, "/status", chat_id=-5, chat_type="group") is False
    assert await send(s.h, 4, "/status", chat_id=-5, chat_type="supergroup") is False
    assert replies(s.outbox) == [] and s.repo.list() == [] and processed_count(s.db) == 0
    assert await send(s.h, 1, "/status") is True            # an id an outsider used is not taken


async def test_the_allowed_users_are_the_handler_s_own_set(tmp_path):
    allowed = {1}
    s = built(tmp_path, allowed=allowed)
    allowed.add(2)                                          # the caller's set is not the handler's
    assert await send(s.h, 1, "/status", user_id=2) is False
    s.h.allowed_user_ids.add(2)                             # what the daemon does when the config is reloaded
    assert await send(s.h, 2, "/status", user_id=2) is True


async def test_the_callbacks_come_after_the_commit_and_only_when_something_came_of_it(tmp_path):
    seen = []
    other = Database(tmp_path / "s.db")                     # a second connection: it sees only what is committed
    other.open()

    def on_change():
        seen.append(("change", ReminderRepo(other).count_by_status()["pending"], OutboxRepo(other).count_pending()))

    def on_outbox():
        seen.append(("outbox", OutboxRepo(other).count_pending()))

    s = built(tmp_path, on_change=on_change, on_outbox=on_outbox)
    await send(s.h, 1, "/status")
    assert seen == [("outbox", 1)]                          # a reply, nothing changed
    await send(s.h, 2, "/remind in 1m tea")
    assert seen[-2:] == [("change", 1, 2), ("outbox", 2)]   # and both are already visible from outside
    await send(s.h, 3, callback_data="reminder:done:1")
    assert seen[-2:] == [("change", 0, 3), ("outbox", 3)]
    await send(s.h, 4, "/remind in 9x tea")                 # refused: a reply, nothing changed
    assert seen[-1] == ("outbox", 4) and len(seen) == 6
    await send(s.h, 2, "/remind in 1m tea")                 # a duplicate: nothing at all
    assert len(seen) == 6
    other.close()


async def test_what_the_handler_cannot_answer_leaves_no_trace_and_can_come_again(tmp_path):
    attempts = []

    def status():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("boom")                      # the first time: nothing is kept of it
        return "STATUS"

    s = built(tmp_path, status_provider=status)
    with pytest.raises(RuntimeError, match="boom"):
        await send(s.h, 1, "/status")
    assert replies(s.outbox) == [] and processed_count(s.db) == 0
    assert await send(s.h, 1, "/status") is True            # so the update can be delivered again
    assert replies(s.outbox) == ["STATUS"]


async def test_an_update_with_neither_text_nor_button_gets_the_list_of_commands(tmp_path):
    s = built(tmp_path)
    assert await send(s.h, 1) is True
    assert replies(s.outbox) == [USAGE]


async def test_a_button_wins_over_the_text_of_the_same_update(tmp_path):
    s = built(tmp_path)
    await send(s.h, 1, "/remind in 1m x")
    assert await send(s.h, 2, text="/cancel 1", callback_data="reminder:snooze:1:10") is True
    reminder = s.repo.get(1)
    assert (reminder.status, reminder.snooze_count) == ("pending", 1)


async def test_the_listing_shows_what_is_active_one_per_line_and_not_more_than_one_message(tmp_path):
    s = built(tmp_path)
    for index in range(32):
        s.svc.create(text=f"дело {index}\nвторая строка", due_at=T0 + timedelta(minutes=index),
                     created_by="user")
    s.svc.done(32, actor_id="user")                        # a finished one is not listed
    assert await send(s.h, 1, "/reminders") is True
    lines = replies(s.outbox)[-1].split("\n")
    assert len(lines) == 31                               # thirty lines, then how many are left unsaid
    assert lines[0].startswith("#1 ") and lines[0].endswith(" дело 0 вторая строка")   # due first, on one line
    assert lines[29].startswith("#30 ") and lines[30] == "… и ещё 1"


async def test_the_answer_goes_to_the_chat_the_update_came_from(tmp_path):
    s = built(tmp_path)
    assert await send(s.h, 1, "/status", chat_id=77) is True
    assert s.outbox.due(A_MOMENT_LATER)[0].payload == {"text": "STATUS", "chat_id": 77}


async def test_notified_reminders_are_listed_first_and_the_later_ones_after(tmp_path):
    s = built(tmp_path)
    s.svc.create(text="позднее", due_at=T0 + timedelta(hours=2), created_by="user")
    s.svc.create(text="уже сработало", due_at=T0 - timedelta(minutes=1), created_by="user")
    await s.svc.fire_due(T0)
    assert [r.status for r in s.repo.list()] == ["notified", "pending"]
    assert await send(s.h, 1, "/reminders") is True
    first, second = replies(s.outbox)[-1].split("\n")
    assert first.startswith("#2 ") and first.endswith(" уже сработало")
    assert second.startswith("#1 ") and second.endswith(" позднее")


async def test_times_are_shown_in_the_clock_of_this_machine(tmp_path):
    s = built(tmp_path)
    local = (T0 + timedelta(hours=1)).astimezone().strftime("%Y-%m-%d %H:%M")
    assert await send(s.h, 1, "/remind in 1h чай") is True
    assert replies(s.outbox) == [f"✅ Напоминание #1 создано на {local}"]
