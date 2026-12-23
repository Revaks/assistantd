"""HTTP JSON-RPC server (plan Task 9): the plan's tests verbatim, then the failure modes of the spec."""

import asyncio
import ipaddress
import json
import logging
import socket
import time
from types import SimpleNamespace

import pytest
from aiohttp import ClientConnectionError, ClientConnectorError, ClientSession, TCPConnector

from assistantd.audit import AuditLogger
from assistantd.channels.http_server import MAX_BODY_BYTES, AuthRateLimiter, HttpRpcServer, _peer_address
from assistantd.rpc import RpcDispatcher
from assistantd.store.db import Database
from assistantd.store.migrations import apply_migrations


# --- tests from the plan ---------------------------------------------------


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

async def test_http_auth_cidr_and_rate_limit(tmp_path):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    d = RpcDispatcher(); d.register("ping", lambda p: {"ok": True})
    token = "a" * 48; port = free_port()
    srv = HttpRpcServer(host="127.0.0.1", port=port, dispatcher=d, token=token,
                        allowed_cidrs=["127.0.0.1/32"], audit=AuditLogger(db))
    await srv.start()
    body = '{"jsonrpc":"2.0","id":1,"method":"ping","params":{}}'
    url = f"http://127.0.0.1:{port}/rpc"
    async with ClientSession() as s:
        async with s.post(url, data=body) as r: assert r.status == 401
        async with s.post(url, data=body, headers={"Authorization": "Bearer " + token}) as r:
            assert r.status == 200 and (await r.json())["result"] == {"ok": True}
        for _ in range(10):
            await s.post(url, data=body, headers={"Authorization": "Bearer wrong"})
        async with s.post(url, data=body, headers={"Authorization": "Bearer " + token}) as r:
            assert r.status == 429
    rows = db.conn.execute("SELECT action, detail, args_redacted_json FROM audit_log WHERE action='http.auth_failed'").fetchall()
    assert len(rows) >= 1 and all(token not in str(dict(r)) for r in rows)
    await srv.stop()

async def test_http_rejects_ip_outside_cidrs_and_oversized_body(tmp_path):
    db = Database(tmp_path / "s.db"); db.open(); apply_migrations(db.conn)
    d = RpcDispatcher(); port = free_port()
    srv = HttpRpcServer(host="127.0.0.1", port=port, dispatcher=d, token="b" * 48,
                        allowed_cidrs=["10.0.0.0/8"], audit=AuditLogger(db))
    await srv.start()
    async with ClientSession() as s:
        async with s.post(f"http://127.0.0.1:{port}/rpc", data="{}",
                          headers={"Authorization": "Bearer " + "b" * 48}) as r:
            assert r.status == 403
    await srv.stop()
    port2 = free_port()
    srv2 = HttpRpcServer(host="127.0.0.1", port=port2, dispatcher=d, token="b" * 48,
                         allowed_cidrs=["127.0.0.1/32"])
    await srv2.start()
    async with ClientSession() as s:
        async with s.post(f"http://127.0.0.1:{port2}/rpc", data=b"x" * (1_200_000),
                          headers={"Authorization": "Bearer " + "b" * 48}) as r:
            assert r.status == 413
    await srv2.stop()

def test_rate_limiter_window_resets():
    t = {"v": 0.0}
    rl = AuthRateLimiter(limit=2, window_seconds=60, monotonic=lambda: t["v"])
    rl.record_failure("ip"); rl.record_failure("ip")
    assert rl.is_limited("ip") is True
    t["v"] = 61.0
    assert rl.is_limited("ip") is False


# --- own tests -------------------------------------------------------------


TOKEN = "t" * 48
BEARER = {"Authorization": "Bearer " + TOKEN}
BODY = '{"jsonrpc":"2.0","id":1,"method":"ping","params":{}}'


def ping():
    d = RpcDispatcher()
    d.register("ping", lambda p: {"ok": True})
    return d


async def opened(tmp_path, **options):
    """A running server on a free port, its database and its URL; `stop` ends it."""
    db = Database(tmp_path / "s.db")
    db.open()
    apply_migrations(db.conn)
    port = free_port()
    options = {"dispatcher": ping(), "token": TOKEN, "allowed_cidrs": ["127.0.0.1/32"], "audit": AuditLogger(db),
               **options}
    server = HttpRpcServer(host="127.0.0.1", port=port, **options)
    await server.start()
    return SimpleNamespace(server=server, db=db, url=f"http://127.0.0.1:{port}/rpc")


async def post(url, body=BODY, headers=None, **session_options):
    """One request: its status, its headers and its text."""
    async with ClientSession(**session_options) as session:
        async with session.post(url, data=body, headers=headers) as response:
            return response.status, response.headers, await response.text()


def audit_rows(db):
    return [tuple(row) for row in db.conn.execute(
        "SELECT actor, action, target, result, detail, args_redacted_json FROM audit_log ORDER BY id")]


async def test_forwarded_headers_are_not_believed_the_connection_is_the_source(tmp_path):
    s = await opened(tmp_path, allowed_cidrs=["10.0.0.0/8"])
    try:
        status, _, _ = await post(s.url, headers={**BEARER, "X-Forwarded-For": "10.1.2.3", "X-Real-IP": "10.1.2.3"})
        assert status == 403
        assert audit_rows(s.db) == []                     # a stranger is refused, not recorded as a failure
    finally:
        await s.server.stop()


async def test_a_refused_token_reaches_no_log_no_audit_row_and_no_answer(tmp_path, caplog):
    s = await opened(tmp_path)
    try:
        with caplog.at_level(logging.INFO, logger="assistantd.channels.http_server"):
            wrong = "wrong-secret-1"
            attempts = [{}, {"Authorization": "Bearer " + wrong}, {"Authorization": "bearer " + TOKEN},
                        {"Authorization": "Basic abc"}, {"Authorization": "Bearer " + TOKEN + "x"}]
            for headers in attempts:
                status, answer_headers, text = await post(s.url, headers=headers)
                assert status == 401 and answer_headers["WWW-Authenticate"] == "Bearer"
                assert wrong not in text and TOKEN not in text
    finally:
        await s.server.stop()
    assert wrong not in caplog.text and TOKEN not in caplog.text
    assert "without a valid bearer token was refused" in caplog.text
    assert audit_rows(s.db) == [("system", "http.auth_failed", "127.0.0.1", "denied", "invalid bearer token", "{}")] * 5


async def test_from_the_limit_on_it_is_429_with_retry_after_and_nothing_more_is_recorded(tmp_path):
    s = await opened(tmp_path)
    try:
        for _ in range(10):
            assert (await post(s.url, headers={"Authorization": "Bearer wrong"}))[0] == 401
        for headers in ({"Authorization": "Bearer wrong"}, BEARER):
            status, answer_headers, text = await post(s.url, headers=headers)
            assert status == 429 and answer_headers["Retry-After"] == "60" and TOKEN not in text
        assert len(audit_rows(s.db)) == 10               # the refused 429s are not failures of the token
    finally:
        await s.server.stop()


async def test_the_limit_is_per_source_and_ends_with_the_window(tmp_path):
    clock = {"t": 0.0}
    limiter = AuthRateLimiter(limit=2, window_seconds=60, monotonic=lambda: clock["t"])
    s = await opened(tmp_path, allowed_cidrs=["127.0.0.0/8"], rate_limiter=limiter)
    elsewhere = {"connector": TCPConnector(local_addr=("127.0.0.2", 0))}   # another address of this machine
    try:
        for _ in range(2):
            assert (await post(s.url, headers={"Authorization": "Bearer wrong"}))[0] == 401
        assert (await post(s.url, headers=BEARER))[0] == 429
        assert (await post(s.url, headers=BEARER, **elsewhere))[0] == 200     # that source failed nobody
        clock["t"] = 60.0
        assert (await post(s.url, headers=BEARER))[0] == 200                  # a failure one window old does not count
    finally:
        await s.server.stop()


async def test_post_rpc_is_the_only_way_in(tmp_path):
    s = await opened(tmp_path)
    try:
        async with ClientSession() as session:
            for headers in (BEARER, {}):
                async with session.get(s.url, headers=headers) as response:
                    assert response.status == 405
                async with session.post(s.url.rsplit("/", 1)[0] + "/other", data=BODY, headers=headers) as response:
                    assert response.status == 404
    finally:
        await s.server.stop()


async def test_what_a_method_reports_is_the_body_of_a_200(tmp_path):
    s = await opened(tmp_path)
    try:
        status, headers, text = await post(s.url, body='{"jsonrpc":"2.0","id":1,"method":"nope"}', headers=BEARER)
        assert status == 200 and headers["Content-Type"].startswith("application/json")
        assert json.loads(text)["error"]["code"] == -32601
        status, _, text = await post(s.url, body="not json", headers=BEARER)
        assert status == 200 and json.loads(text)["error"]["code"] == -32700
    finally:
        await s.server.stop()


async def test_a_body_is_served_up_to_the_limit_and_refused_one_byte_over_it(tmp_path):
    s = await opened(tmp_path)
    try:
        head, tail = BODY[:-1].encode() + b",", b'"pad":0}'
        fits = head + b" " * (MAX_BODY_BYTES - len(head) - len(tail)) + tail
        assert len(fits) == MAX_BODY_BYTES
        status, _, text = await post(s.url, body=fits, headers=BEARER)
        assert status == 200 and json.loads(text)["result"] == {"ok": True}
        status, headers, text = await post(s.url, body=b" " + fits, headers=BEARER)
        assert status == 413 and headers["Content-Type"].startswith("application/json")
        assert json.loads(text) == {"error": "too large"}
    finally:
        await s.server.stop()


async def test_a_token_that_is_not_ascii_is_refused_and_does_not_crash(tmp_path):
    s = await opened(tmp_path)
    try:
        status, _, text = await post(s.url, headers={"Authorization": "Bearer t\u00e9" + TOKEN})
        assert status == 401 and TOKEN not in text
    finally:
        await s.server.stop()


async def test_without_an_audit_logger_a_failure_is_still_refused_and_limited(tmp_path):
    s = await opened(tmp_path, audit=None)
    try:
        for _ in range(10):
            assert (await post(s.url))[0] == 401
        assert (await post(s.url))[0] == 429
    finally:
        await s.server.stop()


async def test_a_dispatcher_that_raises_is_a_500_that_tells_nothing(tmp_path, caplog):
    class Raising:
        async def handle_line(self, data): raise RuntimeError("secret detail")

    s = await opened(tmp_path, dispatcher=Raising())
    try:
        with caplog.at_level(logging.ERROR, logger="assistantd.channels.http_server"):
            status, _, text = await post(s.url, headers=BEARER)
    finally:
        await s.server.stop()
    assert status == 500 and json.loads(text) == {"error": "internal error"}
    assert "secret detail" not in text and "could not be served" in caplog.text


async def test_stop_is_safe_at_any_time_and_the_port_is_free_after_it(tmp_path):
    port = free_port()
    server = HttpRpcServer(host="127.0.0.1", port=port, dispatcher=ping(), token=TOKEN,
                           allowed_cidrs=["127.0.0.1/32"])
    await server.stop()                                    # never started
    await server.start()
    await server.stop()
    await server.stop()                                    # twice
    with pytest.raises(ClientConnectorError):
        await post(f"http://127.0.0.1:{port}/rpc", headers=BEARER)


async def test_stop_lets_a_request_in_flight_finish_only_as_long_as_it_was_told(tmp_path):
    never = asyncio.Event()
    waiting = RpcDispatcher()
    waiting.register("wait", lambda p: never.wait())        # a method that has not answered yet
    s = await opened(tmp_path, dispatcher=waiting, shutdown_timeout=0.2)
    session = ClientSession()
    pending = asyncio.create_task(session.post(s.url, data=BODY.replace("ping", "wait"), headers=BEARER))
    await asyncio.sleep(0.05)                               # the server is inside the method by now
    started = time.monotonic()
    try:
        await asyncio.wait_for(s.server.stop(), 5.0)       # not the minute aiohttp waits on its own
        taken = time.monotonic() - started
        with pytest.raises(ClientConnectionError):
            await asyncio.wait_for(pending, 5.0)           # the request that was not answered is cut off
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await session.close()
    assert 0.15 <= taken <= 4.0


async def test_the_same_server_can_serve_again_after_a_stop(tmp_path):
    port = free_port()
    server = HttpRpcServer(host="127.0.0.1", port=port, dispatcher=ping(), token=TOKEN,
                           allowed_cidrs=["127.0.0.1/32"])
    await server.start()
    status, _, _ = await post(f"http://127.0.0.1:{port}/rpc", headers=BEARER)
    assert status == 200
    await server.stop()
    await server.start()
    try:
        status, _, _ = await post(f"http://127.0.0.1:{port}/rpc", headers=BEARER)
        assert status == 200
    finally:
        await server.stop()
    with pytest.raises(ClientConnectorError):
        await post(f"http://127.0.0.1:{port}/rpc", headers=BEARER)


async def test_the_server_cannot_be_started_twice(tmp_path):
    s = await opened(tmp_path)
    try:
        with pytest.raises(RuntimeError, match="already running"):
            await s.server.start()
    finally:
        await s.server.stop()


def test_an_empty_token_or_a_network_that_is_not_one_refuses_construction():
    with pytest.raises(ValueError, match="empty"):
        HttpRpcServer(host="127.0.0.1", port=1, dispatcher=ping(), token="", allowed_cidrs=["127.0.0.1/32"])
    with pytest.raises(ValueError):
        HttpRpcServer(host="127.0.0.1", port=1, dispatcher=ping(), token=TOKEN, allowed_cidrs=["127.0.0.1/33"])


@pytest.mark.parametrize("remote, expected", [
    ("127.0.0.1", "127.0.0.1"),
    ("::1", "::1"),
    ("::ffff:127.0.0.1", "127.0.0.1"),                    # IPv4 client of an IPv6 socket
    ("garbage", None), ("", None), (None, None),
])
def test_the_source_address_is_read_from_the_connection(remote, expected):
    assert _peer_address(remote) == (None if expected is None else ipaddress.ip_address(expected))


def test_the_limiter_keeps_only_what_counts():
    clock = {"t": 100.0}
    rl = AuthRateLimiter(limit=3, window_seconds=60, monotonic=lambda: clock["t"])
    for _ in range(50):
        rl.record_failure("ip")
    assert len(rl._failures["ip"]) == rl.limit             # a failure more than the limit says nothing new
    clock["t"] += 60.0
    assert rl.is_limited("ip") is False
    assert "ip" not in rl._failures                       # nothing left to count: nothing is kept
    assert rl.is_limited("never-seen") is False


def test_a_failure_that_comes_after_the_window_counts_again():
    clock = {"t": 0.0}
    rl = AuthRateLimiter(limit=1, window_seconds=60, monotonic=lambda: clock["t"])
    rl.record_failure("ip")
    assert rl.is_limited("ip") is True
    clock["t"] = 61.0
    rl.record_failure("ip")                               # the old failure has aged out, the new one counts
    assert rl.is_limited("ip") is True
