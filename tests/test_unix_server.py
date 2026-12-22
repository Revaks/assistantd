"""Unix-socket control server (plan Task 8): the plan's test verbatim, then the failure modes of the spec."""

import asyncio
import json
import logging
import os
import socket
import stat

import pytest

from assistantd.channels import unix_server
from assistantd.channels.unix_server import UnixRpcServer
from assistantd.rpc import RpcDispatcher


# --- tests from the plan ---------------------------------------------------
# Verbatim, except that every wait is bounded by five seconds: a server that never answers
# must fail this test, not hang the whole run.


async def test_unix_server_serves_multiple_requests_and_permissions(tmp_path):
    d = RpcDispatcher(); d.register("ping", lambda p: {"pong": p.get("n", 0)})
    sock = tmp_path / "run/control.sock"
    srv = UnixRpcServer(sock, d); await srv.start()
    assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
    r, w = await asyncio.open_unix_connection(str(sock))
    w.write(b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"n":1}}\n')
    w.write(b'{"jsonrpc":"2.0","id":2,"method":"ping","params":{"n":2}}\n'); await w.drain()
    assert json.loads(await asyncio.wait_for(r.readline(), 5.0))["result"] == {"pong": 1}
    assert json.loads(await asyncio.wait_for(r.readline(), 5.0))["result"] == {"pong": 2}
    w.close(); await w.wait_closed()
    # oversized line closes only that connection; server still serves next client
    r2, w2 = await asyncio.open_unix_connection(str(sock))
    try:
        w2.write(b"x" * (2 * 1024 * 1024) + b"\n"); await w2.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    try:
        await asyncio.wait_for(r2.read(), 5.0)
    except (BrokenPipeError, ConnectionResetError):
        pass
    w2.close()
    r3, w3 = await asyncio.open_unix_connection(str(sock))
    w3.write(b'{"jsonrpc":"2.0","id":3,"method":"ping","params":{}}\n'); await w3.drain()
    assert json.loads(await asyncio.wait_for(r3.readline(), 5.0))["result"] == {"pong": 0}
    w3.close(); await w3.wait_closed(); await srv.stop()
    assert not sock.exists()


# --- own tests -------------------------------------------------------------


PING = RpcDispatcher()
PING.register("ping", lambda p: {"pong": p.get("n", 0)})


def call(method, request_id=1, **params):
    """One request as the CLI sends it, newline included."""
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}).encode() + b"\n"


async def connect(sock):
    return await asyncio.open_unix_connection(str(sock))


async def answered(reader):
    return json.loads(await asyncio.wait_for(reader.readline(), 5.0))


async def gone(reader):
    """The server ended the connection without saying anything."""
    try:
        assert await asyncio.wait_for(reader.read(), 5.0) == b""
    except ConnectionResetError:
        pass          # closed while bytes of ours were still unread: the kernel reports that as a reset


async def closed(writer):
    writer.close()
    try:
        await writer.wait_closed()
    except ConnectionError:
        pass


def leftover_socket(sock):
    """What an unclean shutdown leaves behind: a socket file nobody listens on."""
    old = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old.bind(str(sock))
    old.close()


async def test_the_socket_directories_are_created_for_the_owner_only(tmp_path):
    sock = tmp_path / "run/deeper/control.sock"
    srv = UnixRpcServer(sock, PING)
    await srv.start()
    try:
        assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
        for directory in (sock.parent, sock.parent.parent):
            assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700
    finally:
        await srv.stop()


@pytest.mark.parametrize("mode", [0o770, 0o755, 0o777, 0o711, 0o701, 0o1777])
async def test_a_directory_that_is_not_for_the_owner_alone_refuses_the_start_and_is_left_as_it_is(tmp_path, mode):
    directory = tmp_path / "run"
    directory.mkdir()
    os.chmod(directory, mode)               # somebody made it, and not for the owner alone (spec: the directory is 0700)
    srv = UnixRpcServer(directory / "control.sock", PING)
    with pytest.raises(RuntimeError, match="not private"):
        await srv.start()
    assert stat.S_IMODE(os.stat(directory).st_mode) == mode      # not ours to change
    assert not (directory / "control.sock").exists()


@pytest.mark.parametrize("mode", [0o700, 0o1700])
async def test_a_directory_that_is_already_private_is_used_as_it_is(tmp_path, mode):
    directory = tmp_path / "run"
    directory.mkdir()
    os.chmod(directory, mode)
    srv = UnixRpcServer(directory / "control.sock", PING)
    await srv.start()
    try:
        assert stat.S_IMODE(os.stat(directory).st_mode) == mode
    finally:
        await srv.stop()


async def test_a_stale_socket_is_replaced_but_nothing_else_at_the_path_is_touched(tmp_path):
    sock = tmp_path / "control.sock"
    leftover_socket(sock)
    srv = UnixRpcServer(sock, PING)
    await srv.start()
    r, w = await connect(sock)
    w.write(call("ping")); await w.drain()
    assert (await answered(r))["result"] == {"pong": 0}
    await closed(w)
    await srv.stop()
    intruders = (lambda: sock.write_text("mine"),                   # a file
                 lambda: os.symlink(tmp_path / "elsewhere", sock),   # a symlink
                 lambda: sock.mkdir())                              # a directory
    for make in intruders:
        make()
        with pytest.raises(RuntimeError, match="is not a socket"):
            await UnixRpcServer(sock, PING).start()
        if sock.is_symlink():
            sock.unlink()
        elif sock.is_dir():
            sock.rmdir()
        else:
            assert sock.read_text() == "mine"
            sock.unlink()


async def test_a_connection_of_another_user_is_closed_without_an_answer(tmp_path, monkeypatch, caplog):
    sock = tmp_path / "control.sock"
    srv = UnixRpcServer(sock, PING)
    await srv.start()
    try:
        real_uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)     # the daemon now expects somebody else
        with caplog.at_level(logging.WARNING, logger="assistantd.channels.unix_server"):
            r, w = await connect(sock)
            w.write(call("ping")); await w.drain()
            await gone(r)
        await closed(w)
        assert f"connection from uid {real_uid} was refused" in caplog.text
        monkeypatch.undo()
        r, w = await connect(sock)                                   # the same client, the daemon itself again
        w.write(call("ping")); await w.drain()
        assert (await answered(r))["result"] == {"pong": 0}
        await closed(w)
    finally:
        await srv.stop()


async def test_the_peer_uid_is_read_from_the_connection(tmp_path):
    sock = tmp_path / "control.sock"
    srv = UnixRpcServer(sock, PING)
    await srv.start()
    try:
        r, w = await connect(sock)
        assert unix_server.peer_uid(w) == os.getuid()        # the process at the other end is this one
        await closed(w)
    finally:
        await srv.stop()


async def test_a_line_over_the_limit_closes_that_connection_and_no_other(tmp_path, caplog):
    sock = tmp_path / "control.sock"
    srv = UnixRpcServer(sock, PING, max_line_bytes=1024)
    await srv.start()
    try:
        with caplog.at_level(logging.WARNING, logger="assistantd.channels.unix_server"):
            r, w = await connect(sock)
            w.write(call("ping")[:-2] + b"," + b" " * 100_000 + b'"pad":0}\n'); await w.drain()
            await gone(r)
        await closed(w)
        assert "a request over 1024 bytes" in caplog.text
        r, w = await connect(sock)
        w.write(call("ping")[:-2] + b"," + b" " * 900 + b'"pad":0}\n'); await w.drain()
        assert (await answered(r))["result"] == {"pong": 0}   # just under the limit is served
        await closed(w)
    finally:
        await srv.stop()


async def test_blank_lines_are_ignored_and_a_last_line_without_a_newline_is_answered(tmp_path):
    sock = tmp_path / "control.sock"
    srv = UnixRpcServer(sock, PING)
    await srv.start()
    try:
        r, w = await connect(sock)
        w.write(b"\n\n  \n" + call("ping", n=4)[:-1])        # the last line has no newline
        await w.drain()
        w.write_eof()
        assert (await answered(r))["result"] == {"pong": 4}
        await gone(r)                                        # and nothing more: three blank lines, one answer
        await closed(w)
    finally:
        await srv.stop()


async def test_connections_are_served_at_the_same_time_and_each_one_in_order(tmp_path):
    release = asyncio.Event()
    order = []

    async def slow(p):
        await release.wait()
        order.append("slow")
        return "slow"

    async def fast(p):
        order.append("fast")
        return "fast"

    d = RpcDispatcher()
    d.register("slow", slow)
    d.register("fast", fast)
    sock = tmp_path / "control.sock"
    srv = UnixRpcServer(sock, d)
    await srv.start()
    try:
        first = await connect(sock)
        second = await connect(sock)
        first[1].write(call("slow") + call("fast")); await first[1].drain()
        second[1].write(call("fast", 2)); await second[1].drain()
        assert (await answered(second[0]))["result"] == "fast"     # the waiting connection holds nobody back
        release.set()
        assert [(await answered(first[0]))["result"], (await answered(first[0]))["result"]] == ["slow", "fast"]
        assert order == ["fast", "slow", "fast"]
        await closed(first[1])
        await closed(second[1])
    finally:
        await srv.stop()


async def test_stop_ends_the_open_connections_and_leaves_no_socket_behind(tmp_path):
    sock = tmp_path / "control.sock"
    never = asyncio.Event()
    waiting = RpcDispatcher()
    waiting.register("wait", lambda p: never.wait())          # a method that has not answered yet
    srv = UnixRpcServer(sock, waiting)
    await srv.start()
    idle = await connect(sock)                                # connected and says nothing
    busy = await connect(sock)
    busy[1].write(call("wait")); await busy[1].drain()
    await asyncio.sleep(0.01)
    await asyncio.wait_for(srv.stop(), 5.0)                   # it does not wait for the answer that never comes
    for reader in (idle[0], busy[0]):
        await gone(reader)
    for writer in (idle[1], busy[1]):
        await closed(writer)
    assert not sock.exists()
    assert not [task for task in asyncio.all_tasks() if task.get_coro().__qualname__.endswith("UnixRpcServer._serve")]
    await asyncio.wait_for(srv.stop(), 5.0)                   # a second stop changes nothing


async def test_a_connection_that_came_a_moment_before_the_stop_is_closed_and_not_served(tmp_path):
    calls = []
    d = RpcDispatcher()
    d.register("ping", lambda p: calls.append(p) or {"pong": 0})
    sock = tmp_path / "control.sock"
    srv = UnixRpcServer(sock, d)
    srv._stopping = True                              # what stop() says before anything else
    ours, theirs = socket.socketpair()
    theirs.settimeout(5.0)
    theirs.sendall(call("ping"))                     # the request is already on its way
    try:
        reader, writer = await asyncio.open_connection(sock=ours)
        await asyncio.wait_for(srv._serve(reader, writer), 5.0)   # it does not wait for a request to end
        await asyncio.wait_for(writer.wait_closed(), 5.0)          # and the close has reached the kernel by now
        try:
            ended = theirs.recv(1)                   # the connection was closed
        except ConnectionResetError:
            ended = b""                              # with our request unread: the kernel says so with a reset
        assert ended == b""
        assert calls == []                            # and nothing in it was read
    finally:
        theirs.close()
    await srv.start()                                 # the stop is forgotten by the next start, said by every stop
    assert srv._stopping is False
    await srv.stop()
    assert srv._stopping is True
    await srv.start()
    try:
        r, w = await connect(sock)
        w.write(call("ping")); await w.drain()
        assert (await answered(r))["result"] == {"pong": 0}
        await closed(w)
    finally:
        await srv.stop()


async def test_a_server_that_never_started_stops_without_touching_what_is_there(tmp_path):
    sock = tmp_path / "control.sock"
    leftover_socket(sock)
    await UnixRpcServer(sock, PING).stop()
    assert sock.exists()                                      # not ours: left for the real server to replace


async def test_the_server_cannot_be_started_twice(tmp_path):
    sock = tmp_path / "control.sock"
    srv = UnixRpcServer(sock, PING)
    await srv.start()
    try:
        with pytest.raises(RuntimeError, match="already running"):
            await srv.start()
    finally:
        await srv.stop()
    assert not sock.exists()


async def test_a_dispatcher_that_raises_ends_its_own_connection_only(tmp_path, caplog):
    class Raising:
        async def handle_line(self, line):
            if b"explode" in line:
                raise RuntimeError("boom")                    # the dispatcher promised it would not
            return await PING.handle_line(line)

    sock = tmp_path / "control.sock"
    srv = UnixRpcServer(sock, Raising())
    await srv.start()
    try:
        with caplog.at_level(logging.ERROR, logger="assistantd.channels.unix_server"):
            unlucky = await connect(sock)
            unlucky[1].write(b'{"jsonrpc":"2.0","id":1,"method":"explode"}\n'); await unlucky[1].drain()
            await gone(unlucky[0])
        await closed(unlucky[1])
        assert "could not be served" in caplog.text
        lucky = await connect(sock)
        lucky[1].write(call("ping")); await lucky[1].drain()
        assert (await answered(lucky[0]))["result"] == {"pong": 0}
        await closed(lucky[1])
    finally:
        await srv.stop()
