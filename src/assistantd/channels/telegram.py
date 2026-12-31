"""Telegram channel (spec §10.2, §10.4): long polling with aiogram, sending through the Bot API.

Nothing here keeps the text of a network error or of an exception that is not Telegram's own:
such a text may quote the request, and the request URL holds the bot token. What Telegram said
(`message` of its typed errors) is kept — "chat not found" is what a dead letter needs.
"""

import asyncio
import logging
import re
import os
import time
from typing import Any

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramConflictError,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ..store.meta import MetaRepo
from .base import DeliveryError, PermanentDeliveryError
from .telegram_commands import TelegramCommandHandler

log = logging.getLogger(__name__)

MAX_MESSAGE_UNITS = 4096                # Telegram measures a message in UTF-16 code units
MIN_SEND_INTERVAL = 0.05                # about twenty messages a second, as spec §10.4 asks
OFFSET_KEY = "telegram_offset"
NOT_REACHABLE = "telegram did not answer"
# What Telegram refused will be refused again.
_REFUSED = (TelegramUnauthorizedError, TelegramForbiddenError, TelegramBadRequest, TelegramConflictError,
            TelegramEntityTooLarge, TelegramMigrateToChat)


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _cut(text: str) -> str:
    """The text as Telegram takes it: at most 4096 units, the end marked with an ellipsis.

    An emoji outside the basic plane takes two units, so counting characters is not enough.
    """
    if _units(text) <= MAX_MESSAGE_UNITS:
        return text
    end, used = 0, 0
    for index, character in enumerate(text):
        size = 2 if ord(character) > 0xFFFF else 1
        if used + size >= MAX_MESSAGE_UNITS:       # one unit stays for the ellipsis
            break
        used += size
        end = index + 1
    return text[:end] + "…"


def _keyboard(rows: Any) -> InlineKeyboardMarkup | None:
    if not rows:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=button["text"], callback_data=button["callback_data"]) for button in row]
        for row in rows])


def _unheard(exc: BaseException) -> bool:
    """A failure on the way to Telegram. Its text is not Telegram's: it is the client's, and may quote the request."""
    return isinstance(exc, TelegramNetworkError) and not isinstance(exc, TelegramEntityTooLarge)


def _explain(exc: BaseException) -> str:
    """A text that may be kept: what Telegram said, or else only the type of what happened."""
    if _unheard(exc):
        return type(exc).__name__                     # its text may still quote the request
    said = getattr(exc, "message", None)
    return f"{type(exc).__name__}: {said}" if isinstance(said, str) else type(exc).__name__


class TelegramChannel:
    def __init__(
        self,
        *,
        token: str,
        allowed_user_ids: set[int],
        handler: TelegramCommandHandler | None,
        meta: MetaRepo,
        bot: Any | None = None,
        poll_timeout: int = 25,
        error_backoff: float = 5.0,
    ) -> None:
        self.handler = handler                         # may be None: a channel that only sends
        self.allowed_user_ids = set(allowed_user_ids)  # the daemon replaces it when the config is reloaded
        self._token = token
        self._meta = meta
        self._bot = bot
        self._poll_timeout = poll_timeout
        self._error_backoff = error_backoff
        self._polling: asyncio.Task[None] | None = None
        self._last_sent = float("-inf")

    async def start(self) -> None:
        """Poll from the update after the last one that was handled."""
        if self._polling is not None:
            raise RuntimeError("the Telegram channel is already polling")
        offset = self._meta.get(OFFSET_KEY)
        self._polling = asyncio.create_task(self._poll(int(offset) if offset else None))

    async def stop(self) -> None:
        """End the polling and close the session of the bot. Safe to call twice."""
        polling, self._polling = self._polling, None
        if polling is None:
            return                                     # never started: nothing here is ours
        polling.cancel()
        # The end of the task is what we came for. A cancellation of ourselves while we wait for it
        # is not: that one goes on to whoever called.
        await asyncio.gather(polling, return_exceptions=True)
        session = getattr(self._bot, "session", None)
        if session is not None and hasattr(session, "close"):
            await session.close()

    async def check(self) -> str:
        """The username of the bot; a `DeliveryError` says why it could not be had."""
        try:
            me = await self._client().get_me()
        except Exception as exc:
            raise DeliveryError(_explain(exc)) from None
        return me.username

    async def send(self, payload: dict) -> None:
        """Send one message: to the chat it names, otherwise to every allowed user."""
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise PermanentDeliveryError("a telegram message needs a text")
        markup = _keyboard(payload.get("inline_keyboard"))
        if "chat_id" in payload:
            targets = [payload["chat_id"]]
        else:
            targets = sorted(self.allowed_user_ids)
            if not targets:
                raise PermanentDeliveryError("nobody to send to: no chat in the message, no allowed users")
        for target in targets:
            await self._paced()
            try:
                await self._client().send_message(chat_id=target, text=_cut(text), reply_markup=markup)
            except DeliveryError:
                raise
            except TelegramRetryAfter as exc:
                raise DeliveryError(_explain(exc), retryable=True, retry_after=float(exc.retry_after)) from None
            except _REFUSED as exc:                   # before the network errors: one of them is among them
                raise PermanentDeliveryError(_explain(exc)) from None
            except TelegramNetworkError:
                raise DeliveryError(NOT_REACHABLE) from None
            except Exception as exc:
                raise DeliveryError(f"telegram: {type(exc).__name__}") from None

    def _client(self) -> Any:
        if self._bot is None:
            base = os.environ.get("ASSISTANTD_TELEGRAM_API_BASE", "").strip()
            if base:
                from aiogram.client.session.aiohttp import AiohttpSession
                from aiogram.client.telegram import TelegramAPIServer
                session = AiohttpSession(api=TelegramAPIServer.from_base(base))
                self._bot = Bot(token=self._token, session=session)
            else:
                self._bot = Bot(token=self._token)     # made here, not in the constructor: nothing starts early
        return self._bot

    async def _paced(self) -> None:
        """Not faster than the limit of spec §10.4."""
        wait = self._last_sent + MIN_SEND_INTERVAL - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_sent = time.monotonic()

    async def _poll(self, offset: int | None) -> None:
        while True:
            try:
                updates = await self._client().get_updates(offset=offset or None, timeout=self._poll_timeout)
            except Exception as exc:
                log.warning("telegram: no updates could be fetched (%s), again in %g s",
                            _explain(exc), self._error_backoff)
                await asyncio.sleep(self._error_backoff)
                continue
            for update in updates:
                try:
                    await self._take(update)
                except Exception:
                    # The handler rolled back whatever it did; the update is not fetched again, or one
                    # that always fails would stop every update after it.
                    log.exception("telegram: update %s could not be handled", getattr(update, "update_id", None))
                offset = update.update_id + 1
                try:
                    self._meta.set(OFFSET_KEY, str(offset))
                except Exception:
                    # Handled, but not remembered. To end here would stop the channel for good, without a
                    # word. The offset in hand goes on; what was not stored comes back after a restart to a
                    # handler that knows it has seen it already.
                    log.exception("telegram: the offset could not be stored, again in %g s", self._error_backoff)
                    await asyncio.sleep(self._error_backoff)
                    break

    async def _take(self, update: Any) -> None:
        """Hand to the handler what the update says, and acknowledge a pressed button."""
        message, query = getattr(update, "message", None), getattr(update, "callback_query", None)
        if query is not None:
            origin, sender = getattr(query, "message", None), getattr(query, "from_user", None)
            chat = getattr(origin, "chat", None) if origin is not None else None
            if sender is not None and chat is not None:
                await self._handle(update, user_id=sender.id, chat_id=chat.id, chat_type=chat.type,
                                   callback_data=getattr(query, "data", None))
            try:
                await self._client().answer_callback_query(query.id)
            except Exception as exc:
                log.debug("telegram: a pressed button could not be acknowledged (%s)", type(exc).__name__)
        elif message is not None:
            sender, chat = getattr(message, "from_user", None), getattr(message, "chat", None)
            if sender is not None and chat is not None:      # a post in a channel has no user to answer
                text = getattr(message, "text", None)
                if (self.handler is not None and getattr(self.handler, "otp_enabled", lambda: False)()
                        and chat.type == "private" and sender.id in self.allowed_user_ids
                        and isinstance(text, str) and re.match(r"^\s*/(?:sh|run)(?:@\w+)?(?:\s|$)", text, re.I)
                        and getattr(message, "message_id", None) is not None):
                    try:
                        await self._client().delete_message(chat_id=chat.id, message_id=message.message_id)
                    except Exception as exc:
                        log.warning("telegram: message could not be deleted (%s)", type(exc).__name__)
                await self._handle(update, user_id=sender.id, chat_id=chat.id, chat_type=chat.type,
                                   text=text)

    async def _handle(self, update: Any, **what: Any) -> None:
        if self.handler is not None:
            await self.handler.handle_update(update_id=update.update_id, **what)
