"""What every delivery channel promises to the outbox sender (spec §10.4, §11.3)."""

from typing import Protocol


class DeliveryError(Exception):
    """A message was not delivered.

    `retryable` says whether a later attempt may succeed; `retry_after` is the pause in seconds
    the receiver asked for, if any. The text is kept in the database, the audit log and the
    journal, so it must not quote anything secret, a URL with a token in it for one.
    """

    def __init__(self, message: str = "delivery failed", *, retryable: bool = True,
                 retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


class PermanentDeliveryError(DeliveryError):
    """No later attempt can succeed."""

    def __init__(self, message: str = "delivery failed permanently") -> None:
        super().__init__(message, retryable=False)


class OutboxTransport(Protocol):
    async def send(self, payload: dict) -> None: ...
