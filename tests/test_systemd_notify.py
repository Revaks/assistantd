"""sd_notify (plan Task 14): the plan's test verbatim, then the failure modes of the notification socket."""

import logging
import socket
import uuid

from assistantd.systemd_notify import sd_notify


def test_sd_notify_sends_datagram(tmp_path):
    path = tmp_path / "notify.sock"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM); s.bind(str(path)); s.settimeout(1)
    sd_notify("READY=1", notify_socket=str(path))
    assert s.recv(1024) == b"READY=1"
    s.close()
    sd_notify("WATCHDOG=1", notify_socket=str(tmp_path / "missing.sock"))  # no exception


# --- own tests -------------------------------------------------------------


def a_receiver(path):
    receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    receiver.bind(str(path))
    receiver.settimeout(1.0)
    return receiver


def test_the_socket_of_the_environment_is_used_when_none_is_given(tmp_path, monkeypatch):
    path = tmp_path / "notify.sock"
    receiver = a_receiver(path)
    try:
        monkeypatch.setenv("NOTIFY_SOCKET", str(path))
        sd_notify("STOPPING=1")
        assert receiver.recv(1024) == b"STOPPING=1"
    finally:
        receiver.close()


def test_without_a_socket_nothing_happens(monkeypatch):
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    sd_notify("READY=1")                                # no exception: nobody asked to be told


def test_an_abstract_socket_is_addressed_with_a_zero_byte():
    name = f"assistantd-test-{uuid.uuid4().hex}"       # a fresh name every run: abstract sockets stay named
    receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    receiver.bind("\0" + name)
    receiver.settimeout(1.0)
    try:
        sd_notify("READY=1", notify_socket="@" + name)
        assert receiver.recv(1024) == b"READY=1"
    finally:
        receiver.close()


def test_the_state_is_sent_as_utf8(tmp_path):
    path = tmp_path / "notify.sock"
    receiver = a_receiver(path)
    try:
        sd_notify("STATUS=привет", notify_socket=str(path))
        assert receiver.recv(1024) == "STATUS=привет".encode("utf-8")
    finally:
        receiver.close()


def test_a_socket_that_cannot_be_reached_is_only_a_debug_line(tmp_path, caplog, monkeypatch):
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    with caplog.at_level(logging.DEBUG, logger="assistantd.systemd_notify"):
        sd_notify("READY=1", notify_socket=str(tmp_path / "missing.sock"))
    assert any("READY=1" in record.getMessage() for record in caplog.records)


def test_a_socket_of_the_wrong_kind_is_swallowed_too(tmp_path):
    path = tmp_path / "stream.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(1)
    try:
        sd_notify("READY=1", notify_socket=str(path))   # a datagram to a stream socket is refused by the kernel
    finally:
        listener.close()
