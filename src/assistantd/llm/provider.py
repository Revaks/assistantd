"""The Ollama provider (spec §13.1): one `/api/chat` call with tools, bounded by the policy timeout.

The provider only talks HTTP; it knows nothing about tools, confirmations or the database. An
unreachable Ollama becomes `LlmUnavailableError` with a message a person can read in the chat.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

import httpx

from ..audit import redact_text
from ..timeutil import parse_duration

log = logging.getLogger(__name__)


class LlmError(Exception):
    """The model was reached but did not produce a usable answer."""


class LlmUnavailableError(LlmError):
    """Ollama (or the configured LLM endpoint) is not reachable: a clear refusal, not a crash."""


class LlmProvider(Protocol):
    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> dict[str, Any]:
        """Send one chat request and return the decoded JSON response."""
        ...


class OllamaProvider:
    """`POST {base_url}/api/chat` with `stream: false`, temperature 0, tools as given."""

    def __init__(self, base_url: str, model: str, timeout: str | float, *, client: httpx.AsyncClient | None = None,
                 think: bool | None = None, num_ctx: int | None = None, num_predict: int | None = None) -> None:
        self._url = base_url.rstrip("/") + "/api/chat"
        self._model = model
        self._timeout = parse_duration(timeout).total_seconds() if isinstance(timeout, str) else float(timeout)
        self._client = client          # tests may hand in a client over a MockTransport
        self._think = think
        self._options = {"temperature": 0}
        if num_ctx is not None:
            self._options["num_ctx"] = num_ctx
        if num_predict is not None:
            self._options["num_predict"] = num_predict

    @property
    def model(self) -> str:
        return self._model

    @property
    def base_url(self) -> str:
        return self._url[: -len("/api/chat")]

    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "stream": False,
            "options": dict(self._options),
        }
        if self._think is not None:
            payload["think"] = self._think
        if tools:
            payload["tools"] = tools
        try:
            if self._client is not None:
                response = await self._client.post(self._url, json=payload)
            else:
                async with httpx.AsyncClient(timeout=httpx.Timeout(self._timeout)) as client:
                    response = await client.post(self._url, json=payload)
        except httpx.TimeoutException:
            raise LlmUnavailableError(
                f"Ollama не ответил за {int(self._timeout)} с ({self._url})") from None
        except httpx.HTTPError as exc:
            raise LlmUnavailableError(
                redact_text(f"Ollama недоступен ({self._url}): {type(exc).__name__}")) from None
        if response.status_code != 200:
            detail = redact_text(response.text[:200].strip())
            raise LlmUnavailableError(
                f"Ollama вернул HTTP {response.status_code}" + (f": {detail}" if detail else ""))
        try:
            decoded = response.json()
        except ValueError:
            raise LlmError("Ollama вернул не-JSON ответ") from None
        if not isinstance(decoded, dict):
            raise LlmError("Ollama вернул неожиданный ответ")
        return decoded
