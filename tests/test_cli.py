"""The control CLI (plan Task 15): the plan's tests verbatim, then the failure modes of the client and the exit codes."""

import asyncio
import json
import os
import shutil
import socket
import threading

import pytest

from assistantd.cli import ControlClient, RpcCallError, main
from assistantd.daemon import Daemon
from assistantd.paths import default_paths


# --- tests from the plan ---------------------------------------------------


class FakeClient:
    def __init__(self): self.calls = []
    def call(self, method, params=None, **kw):
        self.calls.append((method, params))
        if method == "reminders.add": return {"id": 1, "text": params["text"], "due_at": "2026-12-19T09:30:00.000Z", "status": "pending"}
        if method == "doctor": return {"checks": [{"name": "db", "ok": True, "detail": "ok"}]}
        return {}

def test_cli_remind_and_methods(capsys):
    c = FakeClient()
    assert main(["remind", "tea", "--in", "30m"], client_factory=lambda: c) == 0
    assert c.calls[0][0] == "reminders.add" and c.calls[0][1] == {"text": "tea", "in": "30m"}
    assert main(["reminders", "snooze", "5", "10"], client_factory=lambda: c) == 0
    assert c.calls[-1] == ("reminders.snooze", {"id": 5, "minutes": 10})
    assert main(["doctor"], client_factory=lambda: c) == 0
    assert "db" in capsys.readouterr().out
    assert main(["remind", "tea"], client_factory=lambda: c) == 2  # missing --in/--at

async def test_cli_end_to_end_against_daemon(tmp_path, capsys):
    p = default_paths(env={"XDG_CONFIG_HOME": str(tmp_path / "c"), "XDG_DATA_HOME": str(tmp_path / "d"),
                           "XDG_RUNTIME_DIR": str(tmp_path / "r")}, home=tmp_path, uid=os.getuid())
    class T:
        async def send(self, payload): pass
    d = Daemon(p, outbox_transports={"desktop": T()}, notify=lambda s: None)
    await d.start()
    try:
        res = await asyncio.to_thread(main, ["status"], client_factory=lambda: ControlClient(p.socket_path))
        assert res == 0 and "0.1.0" in capsys.readouterr().out
    finally:
        await asyncio.wait_for(d.stop(), 5.0)             # bounded, as every wait in these tests


# --- own tests -------------------------------------------------------------


class ScriptedClient:
    """A client that answers from a table and remembers what it was asked."""

    def __init__(self, answers=None):
        self.calls, self.answers = [], answers or {}

    def call(self, method, params=None, **kw):
        self.calls.append((method, params))
        answer = self.answers.get(method, {})
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeTransport:
    def __init__(self):
        self.sent = []

    async def send(self, payload):
        self.sent.append(payload)


async def until(condition, seconds=5.0, what="the condition"):
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while not condition():
        if loop.time() > end:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.01)


def answering(answer):
    async def serve(reader, writer):
        try:
            try:
                line = await asyncio.wait_for(reader.readline(), 1.0)   # bounded: a request without its newline
            except TimeoutError:                                         # must not hang the server of a test
                return
            if line:
                writer.write(answer(line))
                await writer.drain()
        finally:
            writer.close()
    return serve


# the commands


def test_status_prints_version_counts_and_channels(capsys):
    c = ScriptedClient({"system.status": {
        "version": "0.1.0", "uptime_seconds": 125,
        "counts": {"pending_reminders": 2, "notified_reminders": 1, "outbox_pending": 0, "queued_runs": 0,
                   "active_alerts": 0},
        "channels": {"desktop": True, "telegram": False}}})
    assert main(["status"], client_factory=lambda: c) == 0
    out = capsys.readouterr().out
    assert "assistantd 0.1.0" in out and "pending_reminders: 2" in out
    assert "desktop=on" in out and "telegram=off" in out
    assert c.calls[0][0] == "system.status"


def test_remind_at_the_listing_changes_and_reload(capsys):
    c = ScriptedClient({
        "reminders.add": {"id": 7, "text": "tea", "due_at": "2026-12-19T10:00:00.000Z", "status": "pending"},
        "reminders.list": [{"id": 7, "text": "tea", "due_at": "2026-12-19T10:00:00.000Z", "status": "pending"}],
        "reminders.done": {"ok": True},
        "reminders.cancel": {"ok": True},
        "config.reload": {"reloaded": True, "config_hash": "abc123"},
    })
    assert main(["remind", "tea", "--at", "2026-12-19T10:00:00Z"], client_factory=lambda: c) == 0
    assert c.calls[-1] == ("reminders.add", {"text": "tea", "at": "2026-12-19T10:00:00Z"})
    assert "#7 2026-12-19T10:00:00.000Z" in capsys.readouterr().out
    assert main(["reminders", "list"], client_factory=lambda: c) == 0
    assert c.calls[-1] == ("reminders.list", {})
    out = capsys.readouterr().out
    assert "#7" in out and "pending" in out and "tea" in out
    assert main(["reminders", "list", "--status", "notified"], client_factory=lambda: c) == 0
    assert c.calls[-1] == ("reminders.list", {"status": "notified"})
    assert main(["reminders", "done", "7"], client_factory=lambda: c) == 0
    assert c.calls[-1] == ("reminders.done", {"id": 7})
    assert main(["reminders", "cancel", "8"], client_factory=lambda: c) == 0
    assert c.calls[-1] == ("reminders.cancel", {"id": 8})
    assert main(["reload"], client_factory=lambda: c) == 0
    assert "abc123" in capsys.readouterr().out


def test_an_empty_listing_says_so(capsys):
    c = ScriptedClient({"reminders.list": []})
    assert main(["reminders", "list"], client_factory=lambda: c) == 0
    assert "no reminders" in capsys.readouterr().out


def test_doctor_returns_one_when_a_check_fails_and_names_it(capsys):
    c = ScriptedClient({"doctor": {"checks": [{"name": "config", "ok": True, "detail": "h"},
                                               {"name": "desktop", "ok": False, "detail": "not found"}]}})
    assert main(["doctor"], client_factory=lambda: c) == 1
    out = capsys.readouterr().out
    assert "OK config: h" in out and "FAIL desktop: not found" in out


def test_an_error_of_the_daemon_goes_to_stderr_and_returns_one(capsys):
    c = ScriptedClient({"reminders.add": RpcCallError(-32602, "text: reminder text must not be empty")})
    assert main(["remind", " ", "--in", "5m"], client_factory=lambda: c) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "reminder text must not be empty" in captured.err


def test_a_daemon_that_cannot_be_reached_goes_to_stderr_and_returns_one(capsys):
    class Down:
        def call(self, method, params=None, **kw):
            raise ConnectionRefusedError(111, "Connection refused")

    assert main(["status"], client_factory=lambda: Down()) == 1
    assert "cannot reach the daemon" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [
    [], ["bogus"], ["remind", "tea"], ["remind", "tea", "--in", "5m", "--at", "2026-12-19T10:00:00Z"],
    ["remind", "tea", "--in", "5m", "extra"], ["reminders"], ["reminders", "list", "--nope"],
    ["reminders", "done", "abc"], ["reminders", "snooze", "5"], ["reminders", "snooze", "5", "ten"],
    ["reminders", "bogus"],
])
def test_bad_arguments_return_two_and_touch_no_daemon(argv, capsys):
    called = []

    def factory():
        called.append(1)
        return FakeClient()

    assert main(argv, client_factory=factory) == 2
    assert called == []
    capsys.readouterr()


def test_help_returns_zero(capsys):
    assert main(["--help"]) == 0
    assert "remind" in capsys.readouterr().out


# the control client


async def test_the_client_speaks_json_rpc_over_the_socket_and_returns_the_result(tmp_path):
    seen = []
    sock = tmp_path / "c.sock"

    def answer(line):
        request = json.loads(line)
        seen.append(request)
        return (json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {"pong": request["params"]}}) + "\n").encode()

    server = await asyncio.start_unix_server(answering(answer), path=str(sock))
    try:
        client = ControlClient(sock)
        assert await asyncio.to_thread(client.call, "ping", {"n": 3}) == {"pong": {"n": 3}}
        assert seen[0] == {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"n": 3}}
        assert await asyncio.to_thread(client.call, "status") == {"pong": {}}     # no params is an empty object
    finally:
        server.close()
        await server.wait_closed()


async def test_an_error_answer_raises_rpc_call_error(tmp_path):
    sock = tmp_path / "c.sock"
    error = json.dumps({"jsonrpc": "2.0", "id": 1,
                        "error": {"code": -32001, "message": "reminder 9 does not exist"}}).encode() + b"\n"
    server = await asyncio.start_unix_server(answering(lambda line: error), path=str(sock))
    try:
        with pytest.raises(RpcCallError) as caught:
            await asyncio.to_thread(ControlClient(sock).call, "reminders.done", {"id": 9})
    finally:
        server.close()
        await server.wait_closed()
    assert caught.value.code == -32001 and caught.value.message == "reminder 9 does not exist"
    assert str(caught.value) == "reminder 9 does not exist"


def test_a_socket_nobody_listens_on_is_an_os_error(tmp_path):
    with pytest.raises(OSError):
        ControlClient(tmp_path / "missing.sock").call("system.status")


@pytest.mark.parametrize("reply", [b"", b"not json\n", b"[]\n", b"null\n", b'{"jsonrpc": "2.0", "id": 1, "result": "x"',
                                     b'{"error": "boom"}\n', b'{"jsonrpc": "2.0", "id": 1}\n'])
async def test_a_broken_answer_is_a_transport_error_not_a_crash(tmp_path, capsys, reply):
    sock = tmp_path / "c.sock"
    server = await asyncio.start_unix_server(answering(lambda line: reply), path=str(sock))
    try:
        with pytest.raises(OSError):
            await asyncio.to_thread(ControlClient(sock).call, "system.status")
        code = await asyncio.to_thread(main, ["status"], client_factory=lambda: ControlClient(sock))
        assert code == 1
        assert "cannot reach the daemon" in capsys.readouterr().err
    finally:
        server.close()
        await server.wait_closed()


async def test_a_daemon_that_never_answers_times_out(tmp_path):
    sock = tmp_path / "c.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock))
    listener.listen(1)
    listener.settimeout(5.0)
    done = threading.Event()

    def silent():                       # a server in a thread of its own: the event loop stays free for the client
        conn, _address = listener.accept()
        with conn:
            done.wait(3.0)              # it says nothing; even a client without a timeout is let go after 3 s
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    server = threading.Thread(target=silent, daemon=True)
    server.start()
    try:
        with pytest.raises(TimeoutError):
            await asyncio.to_thread(ControlClient(sock).call, "system.status", timeout=0.1)
    finally:
        done.set()
        server.join(5.0)
        listener.close()
        assert not server.is_alive()


async def test_a_long_answer_is_read_whole(tmp_path):
    sock = tmp_path / "c.sock"
    big = "я" * 100_000

    def answer(line):
        return (json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"text": big}}) + "\n").encode()

    server = await asyncio.start_unix_server(answering(answer), path=str(sock))
    try:
        assert await asyncio.to_thread(ControlClient(sock).call, "big") == {"text": big}
    finally:
        server.close()
        await server.wait_closed()


# the CLI against a live daemon


async def test_the_cli_drives_a_live_daemon(tmp_path, capsys):
    p = default_paths(env={"XDG_CONFIG_HOME": str(tmp_path / "c"), "XDG_DATA_HOME": str(tmp_path / "d"),
                           "XDG_RUNTIME_DIR": str(tmp_path / "r")}, home=tmp_path, uid=os.getuid())
    tr = FakeTransport()
    d = Daemon(p, outbox_transports={"desktop": tr}, notify=lambda s: None)
    await d.start()
    factory = lambda: ControlClient(p.socket_path)

    async def run(*argv):
        return await asyncio.to_thread(main, list(argv), client_factory=factory)

    try:
        assert await run("remind", "tea", "--in", "0s") == 0
        assert "#1 " in capsys.readouterr().out
        await until(lambda: len(tr.sent) == 1, what="the reminder")
        assert await run("reminders", "list") == 0
        out = capsys.readouterr().out
        assert "tea" in out and "notified" in out
        assert await run("status") == 0
        assert "assistantd 0.1.0" in capsys.readouterr().out
        expected_hash = d.snapshot.config_hash
        assert await run("reload") == 0
        assert capsys.readouterr().out.strip() == expected_hash
        expected_code = 0 if shutil.which("notify-send") else 1
        assert await run("doctor") == expected_code
        assert "OK config:" in capsys.readouterr().out
        assert await run("reminders", "done", "1") == 0
        assert await run("reminders", "list", "--status", "done") == 0
        assert "done" in capsys.readouterr().out
        assert await run("reminders", "done", "1") == 1             # already finished: the daemon refused
        assert "already finished" in capsys.readouterr().err
        assert await run("reminders", "add", "x") == 2              # not a command: argparse says no
        capsys.readouterr()
    finally:
        await asyncio.wait_for(d.stop(), 5.0)
