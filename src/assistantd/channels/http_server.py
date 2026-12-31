"""HTTP JSON-RPC server (spec §10.5, §11.2): bearer token, source filter, limit on failed attempts."""

import asyncio
import hmac
import ipaddress
import logging
import math
import time
from collections import deque
from collections.abc import Callable, Sequence
from contextvars import ContextVar

from aiohttp import web

from ..audit import AuditLogger
from ..rpc import RpcDispatcher

log = logging.getLogger(__name__)

# The server whose handler the current task is running in; a reload coming through HTTP must
# not stop that server from inside its own request.
CURRENT_SERVER: ContextVar["HttpRpcServer | None"] = ContextVar("assistantd_http_server", default=None)

MAX_BODY_BYTES = 1_048_576
AUTH_FAILED = "http.auth_failed"
AUTH_FAILED_DETAIL = "invalid bearer token"


class AuthRateLimiter:
    """Counts the failures of a key; from `limit` within `window_seconds` the key is limited.

    Time is monotonic, so a jump of the wall clock changes nothing.
    """

    def __init__(
        self, *, limit: int = 10, window_seconds: float = 60.0, monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self._monotonic = monotonic
        self._failures: dict[str, deque[float]] = {}

    def is_limited(self, key: str) -> bool:
        failures = self._failures.get(key)
        if failures is None:
            return False
        if not self._still_counting(failures):
            del self._failures[key]                # nothing left to count: nothing is kept
            return False
        return len(failures) >= self.limit

    def record_failure(self, key: str) -> None:
        failures = self._still_counting(self._failures.setdefault(key, deque()))
        if len(failures) < self.limit:
            failures.append(self._monotonic())     # a failure more than `limit` says nothing new

    def _still_counting(self, failures: deque[float]) -> deque[float]:
        """Drop the failures that are older than the window."""
        oldest = self._monotonic() - self.window_seconds
        while failures and failures[0] <= oldest:
            failures.popleft()
        return failures


def _peer_address(remote: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The address of the TCP connection itself; no proxy header is ever consulted."""
    try:
        address = ipaddress.ip_address(remote)
    except ValueError:
        return None
    # A client of an IPv6 socket that speaks IPv4 shows up as ::ffff:a.b.c.d.
    return getattr(address, "ipv4_mapped", None) or address


class HttpRpcServer:
    """The same JSON-RPC as the control socket, for the network (spec §10.5).

    `POST /rpc` is the only route. A request is answered 403 when its source is outside
    `allowed_cidrs`, 429 when that source has failed too often, 401 without the bearer token,
    413 with a body over 1 MiB. What a method reports, including its errors, is the body of a 200.
    """

    def __init__(
        self,
        *,
        host: str,
        port: int,
        dispatcher: RpcDispatcher,
        token: str,
        allowed_cidrs: Sequence[str],
        audit: AuditLogger | None = None,
        rate_limiter: AuthRateLimiter | None = None,
        shutdown_timeout: float = 5.0,
    ) -> None:
        if not token:
            raise ValueError("the HTTP API needs a token: an empty one would let everyone in")
        self._host = host
        self._port = port
        self._dispatcher = dispatcher
        self._expected = f"Bearer {token}".encode("utf-8")
        self._networks = [ipaddress.ip_network(cidr, strict=False) for cidr in allowed_cidrs]
        self._audit = audit
        self._rate_limiter = rate_limiter if rate_limiter is not None else AuthRateLimiter()
        self._shutdown_timeout = shutdown_timeout
        self._runner: web.AppRunner | None = None
        self._stop_task: asyncio.Task[None] | None = None

    @property
    def listening(self) -> bool:
        return self._runner is not None and bool(self._runner.addresses)

    async def start(self) -> None:
        if self._runner is not None:
            raise RuntimeError("the HTTP server is already running")
        if self._stop_task is not None:
            if not self._stop_task.done():
                raise RuntimeError("the HTTP server is still stopping")
            self._stop_task = None                        # a finished stop: the object may serve again
        app = web.Application(client_max_size=MAX_BODY_BYTES)
        app.router.add_post("/rpc", self._handle)
        # The access log would keep the line of every request, the refused ones included.
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=self._shutdown_timeout)
        await runner.setup()
        try:
            await web.TCPSite(runner, self._host, self._port).start()
        except BaseException:
            await runner.cleanup()
            raise
        self._runner = runner

    async def stop(self) -> None:
        """Stop listening and end the open connections. Safe to call twice and from a cancelled caller.

        A request that is being answered gets `shutdown_timeout` to finish (aiohttp would give
        it a minute); after that it is cut off, the way the other channels cut theirs off at once.
        The cleanup runs in a task of its own: a caller cut short (a deferred restart cancelled by
        the daemon's stop) leaves the server stopping rather than half-stopped, and a second
        caller waits for the same end.
        """
        if self._runner is None and self._stop_task is None:
            return
        if self._stop_task is None:
            self._stop_task = asyncio.ensure_future(self._stop())
        await asyncio.shield(self._stop_task)

    async def _stop(self) -> None:
        runner, self._runner = self._runner, None
        if runner is not None:
            await runner.cleanup()

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        token = CURRENT_SERVER.set(self)
        try:
            return await self._answer(request)
        except Exception:
            log.exception("http rpc: a request could not be served")
            return web.json_response({"error": "internal error"}, status=500)
        finally:
            CURRENT_SERVER.reset(token)

    async def _answer(self, request: web.Request) -> web.StreamResponse:
        peer = _peer_address(request.remote)
        if peer is None or not any(peer in network for network in self._networks):
            log.info("http rpc: a request from %s is outside the allowed networks", request.remote)
            return web.json_response({"error": "forbidden"}, status=403)
        source = str(peer)
        if self._rate_limiter.is_limited(source):
            retry_after = max(1, math.ceil(self._rate_limiter.window_seconds))
            return web.json_response({"error": "too many failed attempts"}, status=429,
                                      headers={"Retry-After": str(retry_after)})
        # Compared as bytes: a header may carry anything, and a str that is not ASCII would raise.
        supplied = request.headers.get("Authorization", "").encode("utf-8", "surrogateescape")
        if not hmac.compare_digest(supplied, self._expected):
            self._rate_limiter.record_failure(source)
            log.warning("http rpc: a request from %s without a valid bearer token was refused", source)
            if self._audit is not None:
                self._audit.write(actor="system", action=AUTH_FAILED, target=source, result="denied",
                                  detail=AUTH_FAILED_DETAIL)
            return web.json_response({"error": "unauthorized"}, status=401,
                                      headers={"WWW-Authenticate": "Bearer"})
        try:
            data = await request.read()
        except web.HTTPRequestEntityTooLarge:
            return web.json_response({"error": "too large"}, status=413)
        return web.Response(body=await self._dispatcher.handle_line(data), content_type="application/json")
