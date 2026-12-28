"""JSON-RPC 2.0 dispatcher (spec §10.1, §10.5): one request object per line, never a leaked internal."""

import inspect
import json
import logging
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

log = logging.getLogger(__name__)

JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603
APP_ERR_NOT_FOUND = -32001
APP_ERR_INVALID_STATE = -32002
APP_ERR_CONFIG = -32003

INTERNAL_ERROR_MESSAGE = "Internal error"
# json.JSONDecodeError and UnicodeDecodeError are ValueErrors. Keep RecursionError as
# a guard for Python versions with a recursive parser.
MAX_JSON_DEPTH = 128
_PARSE_ERRORS = (ValueError, RecursionError)
_SCALARS = (str, int, float)


def _bounded_json(raw: bytes | str) -> Any:
    """Reject excessive nesting before decoding, independent of Python's JSON parser.

    Both RPC transports use UTF-8. Quoted and escaped brackets are ordinary
    string content, not structure. json.loads still validates the JSON syntax.
    """
    text = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
    depth = 0
    in_string = escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise ValueError("JSON nesting limit exceeded")
        elif char in "]}":
            depth -= 1
    return json.loads(text)


class RpcError(Exception):
    """An error meant for the caller: its code, message and data are sent exactly as given."""

    def __init__(self, code: int, message: str, data: Any | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def _validation_message(exc: ValidationError) -> str:
    """Field and rule only: pydantic's full text quotes the input value."""
    parts = []
    for error in exc.errors():
        field = ".".join(str(part) for part in error["loc"])
        rule = error["msg"].removeprefix("Value error, ")       # a rule of the model itself: said as it is
        parts.append(f"{field}: {rule}" if field else rule)
    return "; ".join(parts)


def _is_id(value: Any) -> bool:
    # A bool is an int in Python but is not a JSON number; a list or an object is no id at all.
    return value is None or (isinstance(value, _SCALARS) and not isinstance(value, bool))


def _line(request_id: Any, *, result: Any = None, error: dict[str, Any] | None = None) -> bytes:
    response: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
    if error is None:
        response["result"] = result
    else:
        response["error"] = error
    return json.dumps(response, ensure_ascii=False, allow_nan=False).encode("utf-8")


def _error(code: int, message: str, data: Any | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return error


class RpcDispatcher:
    def __init__(self) -> None:
        self._handlers: dict[str, Callable[[dict], Any]] = {}

    def methods(self) -> list[str]:
        """Registered method names in registration order (for `system.methods`)."""
        return list(self._handlers)

    def register(self, method: str, handler: Callable[[dict], Any]) -> None:
        """Add the handler of one method: sync or async, taking the params object.

        A second registration of the same name is refused: it would silently replace
        a method, and nothing would point at the wiring mistake.
        """
        if method in self._handlers:
            raise ValueError(f"rpc method {method} is already registered")
        self._handlers[method] = handler

    async def dispatch(self, method: str, params: dict) -> Any:
        """Call the handler of `method`; what it cannot answer becomes an `RpcError`.

        Only `RpcError` passes as it is. Anything else is reported by its fixed message
        and its traceback goes to the log: the text of an unexpected exception may
        quote a path, a token or a row, and the caller gets the code alone.
        """
        handler = self._handlers.get(method)
        if handler is None:
            raise RpcError(JSONRPC_METHOD_NOT_FOUND, "Method not found")
        try:
            result = handler(params)
            if inspect.isawaitable(result):
                result = await result
        except RpcError:
            raise
        except ValidationError as exc:
            raise RpcError(JSONRPC_INVALID_PARAMS, _validation_message(exc)) from None
        except Exception:
            log.exception("rpc method %s failed", method)
            raise RpcError(JSONRPC_INTERNAL_ERROR, INTERNAL_ERROR_MESSAGE) from None
        return result

    async def handle_line(self, raw: bytes | str) -> bytes:
        """One request object in, one response object out, both as a single UTF-8 line."""
        request_id = None
        try:
            request = _bounded_json(raw)
        except _PARSE_ERRORS:
            return _line(None, error=_error(JSONRPC_PARSE_ERROR, "Parse error"))
        if isinstance(request, dict):
            # Kept for an Invalid Request when the id itself is well-formed, as JSON-RPC asks.
            has_id = "id" in request and _is_id(request["id"])
            if has_id:
                request_id = request["id"]
            valid = (
                has_id
                and request.get("jsonrpc") == "2.0"
                and isinstance(request.get("method"), str)
                and ("params" not in request or isinstance(request["params"], dict))
            )
            if valid:
                try:
                    result = await self.dispatch(request["method"], request.get("params") or {})
                except RpcError as exc:
                    return _line(request_id, error=_error(exc.code, exc.message, exc.data))
                try:
                    return _line(request_id, result=result)
                except (TypeError, ValueError):
                    # A handler returned what is not JSON: a programming error, reported like one.
                    log.exception("rpc method %s returned a value that is not JSON", request["method"])
                    return _line(request_id, error=_error(JSONRPC_INTERNAL_ERROR, INTERNAL_ERROR_MESSAGE))
        return _line(request_id, error=_error(JSONRPC_INVALID_REQUEST, "Invalid Request"))
