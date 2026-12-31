"""Telegram channel (plan Task 11): the plan's tests verbatim, then the failure modes of the spec."""

import asyncio
import logging
import sqlite3
import time
from types import SimpleNamespace

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramConflictError,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.types import InlineKeyboardMarkup

from assistantd.channels import telegram as telegram_module
from assistantd.channels.base import DeliveryError, PermanentDeliveryError
from assistantd.channels.telegram import (
    MAX_MESSAGE_UNITS,
    NOT_REACHABLE,
    TelegramChannel,
    _units,
)
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations
from assistantd.store.meta import MetaRepo


# --- tests from the plan ---------------------------------------------------


class FakeSession:
    async def close(self): pass

class FakeBot:
    def __init__(self, updates=()): self.updates, self.sent, self.offset, self.session = list(updates), [], None, FakeSession()
    async def get_updates(self, offset=None, timeout=25):
        if not self.updates: await asyncio.sleep(0.01); return []
        batch, self.updates = self.updates, []; self.offset = offset; return batch
    async def send_message(self, **kw): self.sent.append(kw)
    async def answer_callback_query(self, cid): pass
    async def get_me(self): return SimpleNamespace(username="assistant_bot")

async def test_polling_processes_update_and_persists_offset(tmp_path):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    class H:
        def __init__(self): self.calls = []
        async def handle_update(self, **kw): self.calls.append(kw); return True
    bot = FakeBot([SimpleNamespace(update_id=77, message=SimpleNamespace(
        text="/status", chat=SimpleNamespace(id=5, type="private"),
        from_user=SimpleNamespace(id=1)), callback_query=None)])
    ch = TelegramChannel(token="t", allowed_user_ids={1}, handler=H(), meta=MetaRepo(db), bot=bot, poll_timeout=0)
    await ch.start()
    for _ in range(50):
        if MetaRepo(db).get("telegram_offset") == "78": break
        await asyncio.sleep(0.01)
    await asyncio.wait_for(ch.stop(), 5.0)               # bounded, as every wait in these tests: a hang proves nothing
    assert MetaRepo(db).get("telegram_offset") == "78"
    assert ch.handler.calls[0]["update_id"] == 77 and ch.handler.calls[0]["text"] == "/status"

async def test_send_maps_keyboard_truncates_and_broadcasts(tmp_path):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    bot = FakeBot()
    ch = TelegramChannel(token="t", allowed_user_ids={1, 2}, handler=None, meta=MetaRepo(db), bot=bot)
    await ch.send({"text": "x" * 5000, "inline_keyboard": [[{"text": "OK", "callback_data": "c:1"}]]})
    assert len(bot.sent) == 2 and bot.sent[0]["chat_id"] in (1, 2)
    assert len(bot.sent[0]["text"]) <= 4096 and bot.sent[0]["reply_markup"] is not None
    await ch.send({"text": "only", "chat_id": 2})
    assert bot.sent[-1]["chat_id"] == 2
    async def fail(**kw): raise PermanentDeliveryError("forbidden")
    bot.send_message = fail
    try:
        await ch.send({"text": "z"})
        assert False
    except DeliveryError as e:
        assert e.retryable is False

async def test_check_returns_username(tmp_path):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    ch = TelegramChannel(token="t", allowed_user_ids={1}, handler=None, meta=MetaRepo(db), bot=FakeBot())
    assert await ch.check() == "assistant_bot"


# --- own tests -------------------------------------------------------------

TOKEN = "123456:TEST-TOKEN-xxxxxxxxxxxxxxxxxxxxxxxxxxx"
URL_WITH_TOKEN = f"https://api.telegram.org/bot{TOKEN}/sendMessage"


class NoNetwork(BaseException):
    """Not an Exception on purpose: nothing in the channel may swallow it and go on."""


@pytest.fixture(autouse=True)
def no_real_bot(monkeypatch):
    """No test may get the real Bot of aiogram: that would be a call into the network."""
    def forbidden(*, token):
        raise NoNetwork("a real bot was asked for")

    monkeypatch.setattr(telegram_module, "Bot", forbidden)


def message(update_id, text="/status", user=1, chat=1, kind="private"):
    return SimpleNamespace(update_id=update_id, callback_query=None, message=SimpleNamespace(
        text=text, chat=SimpleNamespace(id=chat, type=kind), from_user=SimpleNamespace(id=user)))


def press(update_id, data, user=1, chat=1, query_id="cbq"):
    return SimpleNamespace(update_id=update_id, message=None, callback_query=SimpleNamespace(
        id=query_id, data=data, from_user=SimpleNamespace(id=user),
        message=SimpleNamespace(chat=SimpleNamespace(id=chat, type="private"))))


class Recorder:
    """A handler that remembers what it was asked, and may refuse given updates."""

    def __init__(self, refuse=(), meta=None):
        self.calls, self.refuse, self.sees = [], set(refuse), []
        self.meta = meta

    async def handle_update(self, **what):
        self.calls.append(what)
        if self.meta is not None:
            self.sees.append(self.meta.get("telegram_offset"))
        if what["update_id"] in self.refuse:
            raise RuntimeError("boom")


class Bot:
    """A stand-in for the Bot of aiogram, with the memory of getUpdates: what was not confirmed comes back."""

    def __init__(self, *updates):
        self.updates, self.offsets, self.sent, self.acks, self.moments, self.fails, self.closed = (
            list(updates), [], [], [], [], {}, 0)
        self.in_call = False                                # inside getUpdates, from its first line to its last
        self.session = self                                  # it is its own session, so `stop()` closes it

    def failing(self, name, exception):
        self.fails[name] = exception
        return self

    def _maybe_fail(self, name):
        if name in self.fails:
            raise self.fails[name]

    async def get_updates(self, offset=None, timeout=25):
        self.offsets.append(offset)
        self.in_call = True
        try:
            await asyncio.sleep(0)                          # a real call always yields, a failing one too
            self._maybe_fail("get_updates")
            pending = [update for update in self.updates if update.update_id >= (offset or 0)]
            if not pending:
                await asyncio.sleep(0.05)                   # what long polling does: wait
            return pending
        finally:
            await asyncio.sleep(0.01)                       # and a real one takes a moment to put its things away
            self.in_call = False

    async def send_message(self, **what):
        self._maybe_fail("send_message")
        self.sent.append(what)
        self.moments.append(time.monotonic())

    async def answer_callback_query(self, callback_id):
        self._maybe_fail("answer_callback_query")
        self.acks.append(callback_id)

    async def get_me(self):
        self._maybe_fail("get_me")
        return SimpleNamespace(username="assistant_bot")

    async def close(self):
        self.closed += 1


def channel(tmp_path, bot, handler=None, allowed=(1,), first=None, **options):
    """A channel on an open database; `first` may put something into the database before the channel sees it."""
    db = Database(tmp_path / "s.db")
    db.open()
    apply_migrations(db.conn)
    if first is not None:
        first(db)
    # A set the caller holds is given as it is: whether the channel copies it is the channel's business.
    made = TelegramChannel(token=TOKEN, allowed_user_ids=set(allowed) if not isinstance(allowed, set) else allowed,
                           handler=handler, meta=MetaRepo(db), bot=bot, **options)
    return SimpleNamespace(ch=made, db=db)


async def stopped(s):
    await asyncio.wait_for(s.ch.stop(), 5.0)


async def settled(s, offset, seconds=5.0):
    """Wait until the stored offset says that the update before `offset` was taken."""

    async def wait():
        while MetaRepo(s.db).get("telegram_offset") != str(offset):
            if not still_polling():
                raise AssertionError("the polling ended before the update was taken")
            await asyncio.sleep(0.005)

    await asyncio.wait_for(wait(), seconds)


def still_polling():
    return [task for task in asyncio.all_tasks() if task.get_coro().__qualname__.endswith("TelegramChannel._poll")]


async def inside_call(bot):
    """Wait until the polling waits inside getUpdates, well away from both of its ends."""

    async def wait():
        while not bot.in_call:
            if not still_polling():
                raise AssertionError("the polling ended before it asked for updates")
            await asyncio.sleep(0.002)

    await asyncio.wait_for(wait(), 5.0)
    await asyncio.sleep(0.02)


async def test_updates_are_taken_in_order_and_the_offset_follows_the_last_one(tmp_path):
    bot = Bot(message(5), press(6, "reminder:done:9"), message(7, text=None))
    s = channel(tmp_path, bot, handler=None)
    seen = s.ch.handler = Recorder(meta=MetaRepo(s.db))    # the recorder is made after the database, to look at it
    await s.ch.start()
    try:
        await settled(s, 8)
    finally:
        await stopped(s)
    assert [(c["update_id"], c.get("text"), c.get("callback_data")) for c in seen.calls] == [
        (5, "/status", None), (6, None, "reminder:done:9"), (7, None, None)]
    assert [(c["user_id"], c["chat_id"], c["chat_type"]) for c in seen.calls] == [(1, 1, "private")] * 3
    assert bot.acks == ["cbq"]
    # While an update is being taken, the stored offset still names the one before it:
    # an update is never skipped because it was counted before it was handled.
    assert seen.sees == [None, "6", "7"] and MetaRepo(s.db).get("telegram_offset") == "8"


async def test_when_the_offset_cannot_be_stored_the_polling_goes_on_and_says_it(tmp_path, caplog):
    class Forgetful:
        """The store of the daemon with a bad moment: the first write fails, as one on a full disk does."""

        def __init__(self, inner):
            self.inner, self.failed = inner, False

        def get(self, key):
            return self.inner.get(key)

        def set(self, key, value):
            if not self.failed:
                self.failed = True
                raise sqlite3.OperationalError("database is locked")
            self.inner.set(key, value)

    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    bot, seen = Bot(message(5), message(6)), Recorder()
    ch = TelegramChannel(token=TOKEN, allowed_user_ids={1}, handler=seen, meta=Forgetful(MetaRepo(db)),
                         bot=bot, error_backoff=0.05)
    s = SimpleNamespace(ch=ch, db=db)
    await ch.start()
    try:
        await settled(s, 7)                                # the second write works, and the polling is still there
    finally:
        await stopped(s)
    assert [c["update_id"] for c in seen.calls] == [5, 6]
    assert MetaRepo(db).get("telegram_offset") == "7"
    failure = [record for record in caplog.records if record.exc_info]
    assert len(failure) == 1 and "the offset could not be stored" in failure[0].getMessage()
    assert failure[0].exc_info[0] is sqlite3.OperationalError


async def test_the_stored_offset_says_where_to_continue(tmp_path):
    bot = Bot(message(100), message(101))
    seen = Recorder()
    s = channel(tmp_path, bot, handler=seen, first=lambda db: MetaRepo(db).set("telegram_offset", "100"))
    await s.ch.start()
    try:
        await settled(s, 102)
    finally:
        await stopped(s)
    assert bot.offsets[0] == 100 and [c["update_id"] for c in seen.calls] == [100, 101]


async def test_an_update_the_handler_cannot_take_does_not_stop_the_ones_after_it(tmp_path, caplog):
    bot = Bot(message(1), message(2), message(3))
    seen = Recorder(refuse={1})
    s = channel(tmp_path, bot, handler=seen)
    await s.ch.start()
    try:
        with caplog.at_level(logging.ERROR, logger="assistantd.channels.telegram"):
            await settled(s, 4)
    finally:
        await stopped(s)
    assert [c["update_id"] for c in seen.calls] == [1, 2, 3]
    assert "update 1 could not be handled" in caplog.text


async def test_an_update_that_always_fails_is_dropped_after_one_attempt(tmp_path):
    bot = Bot(message(1))
    seen = Recorder(refuse={1})
    s = channel(tmp_path, bot, handler=seen)
    await s.ch.start()
    try:
        await settled(s, 2)                                 # it is the last one: nobody moves the offset for it
        bot.updates.append(message(2))
        await settled(s, 3)
    finally:
        await stopped(s)
    assert [c["update_id"] for c in seen.calls] == [1, 2]    # not fetched again and again


async def test_when_no_updates_can_be_fetched_it_waits_and_tries_again_saying_only_what_happened(tmp_path, caplog):
    bot = Bot(message(9)).failing("get_updates", RuntimeError(f"{URL_WITH_TOKEN} said: secret detail"))
    s = channel(tmp_path, bot, handler=Recorder(), error_backoff=0.2)
    await s.ch.start()
    try:
        with caplog.at_level(logging.WARNING, logger="assistantd.channels.telegram"):
            await asyncio.sleep(0.3)                       # all attempts refused: with the pause, there are few
            attempts = len(bot.offsets)
            assert MetaRepo(s.db).get("telegram_offset") is None
            del bot.fails["get_updates"]
            await settled(s, 10)
    finally:
        await stopped(s)
    assert "RuntimeError" in caplog.text and "again in 0.2 s" in caplog.text
    assert 1 <= attempts <= 4                              # it waits between the attempts, it does not hammer
    for secret in (TOKEN, "secret detail", "api.telegram.org"):
        assert secret not in caplog.text


async def test_updates_with_nobody_to_answer_are_passed_over_and_still_counted(tmp_path, caplog):
    edits_only = SimpleNamespace(update_id=1, message=None, edited_message=message(1), callback_query=None)
    channel_post = SimpleNamespace(update_id=2, callback_query=None, message=SimpleNamespace(
        text="post", chat=SimpleNamespace(id=-1, type="channel"), from_user=None))
    orphan_press = SimpleNamespace(update_id=3, message=None, callback_query=SimpleNamespace(
        id="q", data="d", from_user=SimpleNamespace(id=1), message=None))
    bot = Bot(edits_only, channel_post, orphan_press, message(4))
    seen = Recorder()
    s = channel(tmp_path, bot, handler=seen)
    await s.ch.start()
    try:
        with caplog.at_level(logging.ERROR, logger="assistantd.channels.telegram"):
            await settled(s, 5)
    finally:
        await stopped(s)
    assert [c["update_id"] for c in seen.calls] == [4]
    assert "could not be handled" not in caplog.text        # nothing strange, just nothing to do
    assert bot.acks == ["q"]                               # the press is acknowledged all the same: it stops the spinner


async def test_a_pressed_button_is_acknowledged_as_good_as_it_gets(tmp_path, caplog):
    bot = Bot(press(1, "reminder:done:5")).failing("answer_callback_query", RuntimeError("secret detail"))
    seen = Recorder()
    s = channel(tmp_path, bot, handler=seen)
    await s.ch.start()
    try:
        with caplog.at_level(logging.DEBUG, logger="assistantd.channels.telegram"):
            await settled(s, 2)
    finally:
        await stopped(s)
    assert [c["callback_data"] for c in seen.calls] == ["reminder:done:5"]
    assert "RuntimeError" in caplog.text and "secret detail" not in caplog.text


async def test_a_channel_without_a_handler_only_takes_the_updates(tmp_path, caplog):
    bot = Bot(message(1), message(2))
    s = channel(tmp_path, bot, handler=None)
    await s.ch.start()
    try:
        with caplog.at_level(logging.ERROR, logger="assistantd.channels.telegram"):
            await settled(s, 3)
    finally:
        await stopped(s)
    assert bot.offsets[0] is None
    assert "could not be handled" not in caplog.text        # nothing to hand over is not a failure


async def test_stop_is_safe_at_any_time_and_the_channel_polls_again_after_it(tmp_path):
    bot = Bot()
    s = channel(tmp_path, bot, handler=Recorder())
    await stopped(s)                                       # never started: the session is not ours to close
    assert bot.closed == 0
    await s.ch.start()
    await inside_call(bot)
    await stopped(s)
    await stopped(s)                                       # twice
    assert bot.closed == 1 and not still_polling()         # and nothing is left to wait for
    await s.ch.start()                                     # and again from where it stopped
    bot.updates.append(message(1))
    try:
        await settled(s, 2)
    finally:
        await stopped(s)


async def test_a_stop_that_is_cancelled_itself_is_not_swallowed(tmp_path):
    bot = Bot()
    s = channel(tmp_path, bot, handler=Recorder())
    await s.ch.start()
    await inside_call(bot)
    stopping = asyncio.create_task(s.ch.stop())
    await asyncio.sleep(0)
    stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping


async def test_the_channel_cannot_be_started_twice(tmp_path):
    s = channel(tmp_path, Bot(), handler=Recorder())
    await s.ch.start()
    try:
        with pytest.raises(RuntimeError, match="already polling"):
            await s.ch.start()
    finally:
        await stopped(s)


async def test_a_message_is_cut_to_what_telegram_takes_counting_units_not_characters(tmp_path):
    bot = Bot()
    s = channel(tmp_path, bot, handler=None)
    await s.ch.send({"text": "x" * 5000, "chat_id": 1})
    assert bot.sent[0]["text"] == "x" * (MAX_MESSAGE_UNITS - 1) + "…"
    await s.ch.send({"text": "😀" * 3000, "chat_id": 1})   # 3000 characters, 6000 units
    cut = bot.sent[1]["text"]
    assert cut.endswith("…") and _units(cut) <= MAX_MESSAGE_UNITS
    assert cut.encode("utf-16-le").decode("utf-16-le") == cut        # no emoji was cut in half
    assert cut.count("😀") == 2047
    await s.ch.send({"text": "коротко", "chat_id": 1})
    assert bot.sent[2]["text"] == "коротко"


async def test_the_keyboard_is_sent_as_telegram_wants_it_or_not_at_all(tmp_path):
    bot = Bot()
    s = channel(tmp_path, bot, handler=None)
    rows = [[{"text": "OK", "callback_data": "c:1"}], [{"text": "Позже", "callback_data": "c:2"}]]
    for payload in ({"text": "a"}, {"text": "b", "inline_keyboard": []}, {"text": "c", "inline_keyboard": rows}):
        await s.ch.send({**payload, "chat_id": 1})
    assert [m["reply_markup"] for m in bot.sent[:2]] == [None, None]
    markup = bot.sent[2]["reply_markup"]
    assert isinstance(markup, InlineKeyboardMarkup)
    assert [[(button.text, button.callback_data) for button in row] for row in markup.inline_keyboard] == [
        [("OK", "c:1")], [("Позже", "c:2")]]


@pytest.mark.parametrize("payload, allowed, expected", [
    ({}, (1,), "needs a text"),
    ({"text": "   "}, (1,), "needs a text"),
    ({"text": 5}, (1,), "needs a text"),
    ({"text": "a"}, (), "nobody to send to"),
])
async def test_what_cannot_be_sent_is_refused_for_good(tmp_path, payload, allowed, expected):
    bot = Bot()
    s = channel(tmp_path, bot, handler=None, allowed=allowed)
    with pytest.raises(PermanentDeliveryError, match=expected):
        await s.ch.send(payload)
    assert bot.sent == []


async def test_a_message_to_a_chat_goes_to_that_chat_and_to_nobody_else(tmp_path):
    bot = Bot()
    s = channel(tmp_path, bot, handler=None, allowed={1, 2, 3})
    await s.ch.send({"text": "тебе", "chat_id": 55})
    assert [m["chat_id"] for m in bot.sent] == [55]         # whoever it is, allowed or not: the message says so


async def test_a_message_without_a_chat_goes_to_every_allowed_user_and_the_users_are_the_channel_s_own(tmp_path):
    allowed = {1}
    bot = Bot()
    s = channel(tmp_path, bot, handler=None, allowed=allowed)
    allowed.add(2)                                         # the caller's set is not the channel's
    await s.ch.send({"text": "a"})
    s.ch.allowed_user_ids = {3, 7}                         # what the daemon does when the config is reloaded
    await s.ch.send({"text": "b"})
    assert [m["chat_id"] for m in bot.sent] == [1, 3, 7]    # and in a fixed order


@pytest.mark.parametrize("raised, retryable, retry_after, expected", [
    (TelegramRetryAfter(method="sendMessage", message="Flood control exceeded. Retry in 12 seconds", retry_after=12),
     True, 12.0, "Flood control exceeded. Retry in 12 seconds"),
    (TelegramServerError(method="sendMessage", message="Internal Server Error"), True, None, "telegram: TelegramServerError"),
    (TelegramNetworkError(method="sendMessage", message=f"ClientResponseError: 400, url='{URL_WITH_TOKEN}'"),
     True, None, NOT_REACHABLE),
    (TelegramUnauthorizedError(method="sendMessage", message="Unauthorized"), False, None, "Unauthorized"),
    (TelegramForbiddenError(method="sendMessage", message="Forbidden: bot was blocked by the user"),
     False, None, "bot was blocked by the user"),
    (TelegramBadRequest(method="sendMessage", message="Bad Request: chat not found"), False, None, "chat not found"),
    (TelegramEntityTooLarge(method="sendMessage", message="Request Entity Too Large"), False, None, "Request Entity Too Large"),
    (TelegramMigrateToChat(method="sendMessage", message="The group chat was upgraded", migrate_to_chat_id=-1),
     False, None, "upgraded"),
    (TelegramConflictError(method="getUpdates", message="terminated by other getUpdates request"), False, None,
     "terminated by other getUpdates request"),
    (RuntimeError(f"secret detail {URL_WITH_TOKEN}"), True, None, "telegram: RuntimeError"),
])
async def test_what_telegram_answers_becomes_a_delivery_error_that_keeps_no_secret(
        tmp_path, raised, retryable, retry_after, expected):
    bot = Bot().failing("send_message", raised)
    s = channel(tmp_path, bot, handler=None)
    with pytest.raises(DeliveryError) as caught:
        await s.ch.send({"text": "x", "chat_id": 1})
    error = caught.value
    assert (type(error) is PermanentDeliveryError) is (not retryable)
    assert (error.retryable, error.retry_after) == (retryable, retry_after)
    assert expected in str(error)
    assert TOKEN not in str(error) and "secret detail" not in str(error)
    assert error.__cause__ is None and error.__suppress_context__     # a traceback would print the chained one


async def test_a_broadcast_stops_at_the_first_refusal_and_says_what_telegram_said(tmp_path):
    bot = Bot()
    s = channel(tmp_path, bot, handler=None, allowed={1, 2, 3})

    async def refuse(**what):
        bot.sent.append(what)
        if what["chat_id"] == 2:
            raise TelegramForbiddenError(method="sendMessage", message="Forbidden: bot was blocked by the user")

    bot.send_message = refuse
    with pytest.raises(PermanentDeliveryError, match="blocked"):
        await s.ch.send({"text": "всем"})
    assert [m["chat_id"] for m in bot.sent] == [1, 2]


async def test_messages_go_out_no_faster_than_the_limit_of_the_spec(tmp_path):
    bot = Bot()
    s = channel(tmp_path, bot, handler=None)
    for number in range(4):
        await s.ch.send({"text": str(number), "chat_id": 1})
    gaps = [after - before for before, after in zip(bot.moments, bot.moments[1:])]
    assert 0.045 <= min(gaps) <= 0.3                        # about twenty a second: neither a burst nor a crawl


@pytest.mark.parametrize("raised, expected", [
    (TelegramUnauthorizedError(method="getMe", message="Unauthorized"), "TelegramUnauthorizedError: Unauthorized"),
    (TelegramNetworkError(method="getMe", message=f"url='{URL_WITH_TOKEN}'"), "TelegramNetworkError"),
    (RuntimeError("secret detail"), "RuntimeError"),
])
async def test_check_says_what_telegram_answered_and_nothing_else(tmp_path, raised, expected):
    bot = Bot().failing("get_me", raised)
    s = channel(tmp_path, bot, handler=None)
    with pytest.raises(DeliveryError) as caught:
        await s.ch.check()
    assert str(caught.value) == expected


async def test_the_bot_is_made_when_it_is_first_needed_and_only_once(tmp_path, monkeypatch):
    made = []

    class SpyBot(Bot):
        def __init__(self, *, token):
            super().__init__()
            made.append(token)

    monkeypatch.setattr(telegram_module, "Bot", SpyBot)
    db = Database(tmp_path / "s.db")
    db.open()
    apply_migrations(db.conn)
    ch = TelegramChannel(token=TOKEN, allowed_user_ids={1}, handler=None, meta=MetaRepo(db))
    assert made == []                                      # to build the channel is to touch nothing
    assert await ch.check() == "assistant_bot"
    await ch.send({"text": "a", "chat_id": 1})
    assert made == [TOKEN]
    assert TOKEN not in repr(ch)

async def test_access_code_message_is_deleted_even_if_handling_fails(tmp_path):
    db = Database(tmp_path / 's.db'); db.open()
    class Handler:
        def otp_enabled(self): return True
        async def handle_update(self, **kw): raise RuntimeError('failure')
    class DeleteBot(FakeBot):
        def __init__(self): super().__init__(); self.deleted = []
        async def delete_message(self, **kw): self.deleted.append(kw)
    bot = DeleteBot()
    ch = TelegramChannel(token='t', allowed_user_ids={1}, handler=Handler(), meta=MetaRepo(db), bot=bot)
    update = message(1, '/sh ABCD-EFGH-JKLM-NPQR uptime')
    update.message.message_id = 42
    with pytest.raises(RuntimeError):
        await ch._take(update)
    assert bot.deleted == [{'chat_id': 1, 'message_id': 42}]
