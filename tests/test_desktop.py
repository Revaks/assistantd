import asyncio
import os

import pytest

from assistantd.channels.desktop import DesktopChannel
from assistantd.channels.base import DeliveryError, PermanentDeliveryError


# --- tests from the plan ---------------------------------------------------


async def test_desktop_command_and_urgency():
    calls = []
    async def runner(argv, env): calls.append((argv, env)); return 0
    ch = DesktopChannel(enabled=True, runner=runner, env={"XDG_RUNTIME_DIR": "/run/user/1"})
    await ch.send({"text": "hello", "severity": "critical"})
    argv, env = calls[0]
    assert argv[:3] == ["notify-send", "--app-name=assistantd", "--urgency"]
    assert argv[3] == "critical" and argv[4] == "hello"
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1/bus"

async def test_desktop_failure_raises_permanent():
    async def runner(argv, env): return 1
    ch = DesktopChannel(enabled=True, runner=runner)
    with pytest.raises(DeliveryError) as exc:
        await ch.send({"text": "x", "severity": "info"})
    assert exc.value.retryable is False


# --- helpers ---------------------------------------------------------------


def script(path, body):
    """A stand-in for notify-send: does as told, exits as told."""
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return str(path)


class Recorder:
    """Runner stand-in: records every call, then returns or raises what it was given."""
    def __init__(self, outcome=0): self.outcome, self.calls = outcome, []

    async def __call__(self, argv, env):
        self.calls.append((argv, env))
        if isinstance(self.outcome, BaseException): raise self.outcome
        return self.outcome


# --- arguments -------------------------------------------------------------


async def test_severity_becomes_urgency():
    runner = Recorder()
    ch = DesktopChannel(enabled=True, runner=runner, env={})
    for severity, urgency in (("info", "low"), ("warning", "normal"), ("critical", "critical")):
        await ch.send({"text": "t", "severity": severity})
        assert runner.calls[-1][0] == ["notify-send", "--app-name=assistantd", "--urgency", urgency, "t"]


@pytest.mark.parametrize("payload", [{"text": "t"}, {"text": "t", "severity": "loud"}])
async def test_a_missing_or_unknown_severity_is_an_ordinary_notification(payload):
    runner = Recorder()
    await DesktopChannel(enabled=True, runner=runner, env={}).send(payload)
    assert runner.calls[0][0] == ["notify-send", "--app-name=assistantd", "--urgency", "low", "t"]


async def test_the_binary_is_the_one_given():
    runner = Recorder()
    await DesktopChannel(enabled=True, binary="/opt/bin/my-notify", runner=runner, env={}).send({"text": "t"})
    assert runner.calls[0][0][0] == "/opt/bin/my-notify"


async def test_a_text_starting_with_a_dash_is_not_read_as_an_option():
    runner = Recorder()
    await DesktopChannel(enabled=True, runner=runner, env={}).send({"text": "-5 degrees outside"})
    assert runner.calls[0][0][-2:] == ["--", "-5 degrees outside"]


# --- environment -----------------------------------------------------------


async def test_an_existing_bus_address_is_kept_and_the_given_mapping_is_left_alone():
    runner = Recorder()
    given = {"XDG_RUNTIME_DIR": "/run/user/1000", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/custom"}
    await DesktopChannel(enabled=True, runner=runner, env=given).send({"text": "t"})
    assert runner.calls[0][1] == given
    runner = Recorder()
    bare = {"XDG_RUNTIME_DIR": "/run/user/1000"}
    await DesktopChannel(enabled=True, runner=runner, env=bare).send({"text": "t"})
    assert runner.calls[0][1] == {"XDG_RUNTIME_DIR": "/run/user/1000",
                                  "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"}
    assert bare == {"XDG_RUNTIME_DIR": "/run/user/1000"}


async def test_without_a_runtime_dir_no_bus_address_is_invented():
    runner = Recorder()
    await DesktopChannel(enabled=True, runner=runner, env={"USER": "u"}).send({"text": "t"})
    assert runner.calls[0][1] == {"USER": "u"}


async def test_without_a_given_environment_the_one_of_the_process_is_used(monkeypatch):
    monkeypatch.setenv("ASSISTANTD_TEST_MARKER", "yes")
    runner = Recorder()
    await DesktopChannel(enabled=True, runner=runner).send({"text": "t"})
    assert runner.calls[0][1]["ASSISTANTD_TEST_MARKER"] == "yes"


# --- failures --------------------------------------------------------------


async def test_a_disabled_channel_refuses_at_once_without_running_anything():
    runner = Recorder()
    with pytest.raises(PermanentDeliveryError):
        await DesktopChannel(enabled=False, runner=runner).send({"text": "t"})
    assert runner.calls == []


@pytest.mark.parametrize("outcome,quoted", [
    (FileNotFoundError(2, "No such file or directory", "notify-send"), "No such file or directory"),
    (PermissionError(13, "Permission denied", "notify-send"), "Permission denied"),
])
async def test_a_binary_that_cannot_be_started_is_a_permanent_error(outcome, quoted):
    with pytest.raises(PermanentDeliveryError) as exc:
        await DesktopChannel(enabled=True, runner=Recorder(outcome), env={}).send({"text": "t"})
    assert quoted in str(exc.value)


async def test_an_unexpected_error_of_the_runner_is_reported_by_its_type_only():
    with pytest.raises(PermanentDeliveryError) as exc:
        await DesktopChannel(enabled=True, runner=Recorder(RuntimeError("boom")), env={}).send({"text": "t"})
    assert "RuntimeError" in str(exc.value) and "boom" not in str(exc.value)


async def test_a_non_zero_exit_is_a_permanent_error_naming_the_status():
    with pytest.raises(PermanentDeliveryError) as exc:
        await DesktopChannel(enabled=True, runner=Recorder(2), env={}).send({"text": "my private note"})
    assert exc.value.retryable is False and "2" in str(exc.value)
    assert "my private note" not in str(exc.value)          # the text of a note is not an error message


@pytest.mark.parametrize("payload", [{}, {"severity": "info"}, {"text": "   "}, {"text": None}])
async def test_a_notification_without_text_is_refused_without_running_anything(payload):
    runner = Recorder()
    with pytest.raises(PermanentDeliveryError):
        await DesktopChannel(enabled=True, runner=runner, env={}).send(payload)
    assert runner.calls == []


# --- the real runner -------------------------------------------------------


async def test_the_real_runner_runs_the_binary(tmp_path):
    await DesktopChannel(enabled=True, binary=script(tmp_path / "quiet", "exit 0"), env={}).send({"text": "hello"})


async def test_the_real_runner_reports_the_status_and_what_the_binary_said(tmp_path):
    loud = script(tmp_path / "loud", "echo 'no session bus' >&2\nexit 3")
    with pytest.raises(PermanentDeliveryError) as exc:
        await DesktopChannel(enabled=True, binary=loud, env={}).send({"text": "hello"})
    assert "3" in str(exc.value) and "no session bus" in str(exc.value)


async def test_a_missing_binary_is_a_permanent_error(tmp_path):
    with pytest.raises(PermanentDeliveryError) as exc:
        await DesktopChannel(enabled=True, binary=str(tmp_path / "missing"), env={}).send({"text": "hello"})
    assert exc.value.retryable is False


async def test_the_real_runner_shows_a_text_starting_with_a_dash(tmp_path):
    seen = tmp_path / "seen"
    binary = script(tmp_path / "copycat", f'printf "%s" "$5" > "{seen}"\nexit 0')
    await DesktopChannel(enabled=True, binary=binary, env={}).send({"text": "-5 degrees outside"})
    assert seen.read_text() == "-5 degrees outside"


async def test_a_cancelled_wait_kills_the_binary_too(tmp_path):
    pid_file = tmp_path / "pid"
    sleepy = script(tmp_path / "sleepy", f'sleep 30 &\necho $! > "{pid_file}"\nwait')
    sending = asyncio.create_task(
        DesktopChannel(enabled=True, binary=sleepy, timeout=30.0, env={}).send({"text": "hello"}))
    for _ in range(200):
        if pid_file.exists():
            break
        await asyncio.sleep(0.01)
    pid = int(pid_file.read_text())
    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(sending, 5.0)        # bounded: a binary that is not killed must fail, not hang
    for _ in range(200):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError(f"the binary is still running as pid {pid}")


async def test_a_binary_that_does_not_answer_is_given_up_and_killed_with_what_it_started(tmp_path):
    pid_file = tmp_path / "pid"
    # The binary is a wrapper whose real work is a child of its own: both have to go.
    sleepy = script(tmp_path / "sleepy", f'sleep 30 &\necho $! > "{pid_file}"\nwait')
    with pytest.raises(PermanentDeliveryError) as exc:
        await asyncio.wait_for(
            DesktopChannel(enabled=True, binary=sleepy, timeout=0.05, env={}).send({"text": "hello"}), 5.0)
    assert "0.05" in str(exc.value)
    pid = int(pid_file.read_text())
    for _ in range(200):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError(f"what the binary started is still running as pid {pid}")
