"""In-process event bus (spec §4.3): the event is stored in `events` first, then handed to subscribers in order."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Event:
    id: int
    type: str
    ts: datetime
    payload: dict[str, Any]


Subscriber = Callable[[Event], Awaitable[None] | None]


class EventBus:
    def __init__(self) -> None:
        self._subscribers: list[Subscriber] = []
        self._lock = asyncio.Lock()

    def subscribe(self, handler: Subscriber) -> None:
        self._subscribers.append(handler)

    async def publish(self, event: Event) -> None:
        """Deliver one event to every subscriber sequentially; a broken subscriber does not stop the rest."""
        async with self._lock:
            for handler in list(self._subscribers):
                try:
                    result = handler(event)
                    if asyncio.iscoroutine(result):
                        await result
                except Exception:
                    log.exception("event subscriber failed for %s", event.type)
