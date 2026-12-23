"""Desktop notifications through notify-send (spec §11.3)."""

import asyncio
import os
import signal
from collections.abc import Awaitable, Callable, Mapping

from .base import PermanentDeliveryError

APP_NAME = "assistantd"
URGENCY = {"info": "low", "warning": "normal", "critical": "critical"}


def _kill(process: asyncio.subprocess.Process) -> None:
    """The binary and anything it started: a wrapper script must not leave its child behind."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass                                   # already gone


async def _run(argv: list[str], env: dict[str, str], timeout: float) -> tuple[int, str]:
    """Start the binary and wait for it; returns its exit status and what it said on stderr.

    A binary that has not answered within `timeout` seconds is killed: a hung one must not hold
    the event loop.
    """
    process = await asyncio.create_subprocess_exec(
        *argv, env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE, start_new_session=True)
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        _kill(process)
        await process.wait()
        raise PermanentDeliveryError(f"{argv[0]} did not answer within {timeout:g} s and was killed") from None
    except BaseException:
        # The wait was cancelled (the daemon is stopping) or failed: the binary must not outlive it.
        _kill(process)
        await process.wait()
        raise
    return process.returncode, stderr.decode(errors="replace").strip()[:200]


class DesktopChannel:
    """A notification is shown once or given up: a late popup is of no use, so nothing is retried."""

    def __init__(
        self,
        *,
        enabled: bool,
        binary: str = "notify-send",
        runner: Callable[[list[str], dict[str, str]], Awaitable[int]] | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = 10.0,
    ) -> None:
        self._enabled = enabled
        self._binary = binary
        self._runner = runner
        self._env = dict(os.environ if env is None else env)
        self._timeout = timeout

    async def send(self, payload: dict) -> None:
        if not self._enabled:
            raise PermanentDeliveryError("desktop notifications are disabled")
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise PermanentDeliveryError("a desktop notification needs a text")
        urgency = URGENCY.get(payload.get("severity", "info"), URGENCY["info"])
        # notify-send reads anything that starts with a dash as an option unless "--" comes first.
        argv = [self._binary, f"--app-name={APP_NAME}", "--urgency", urgency]
        if text.startswith("-"):
            argv.append("--")
        argv.append(text)
        env = dict(self._env)
        if "DBUS_SESSION_BUS_ADDRESS" not in env and env.get("XDG_RUNTIME_DIR"):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={env['XDG_RUNTIME_DIR']}/bus"
        said = ""
        try:
            if self._runner is None:
                code, said = await _run(argv, env, self._timeout)
            else:
                code = await self._runner(argv, env)
        except PermanentDeliveryError:
            raise
        except OSError as exc:
            raise PermanentDeliveryError(f"{self._binary} could not be started: "
                                         f"{exc.strerror or type(exc).__name__}") from exc
        except Exception as exc:
            # Not an error of the binary: its text is not known to be free of secrets, keep the type.
            raise PermanentDeliveryError(f"{self._binary} could not be run ({type(exc).__name__})") from exc
        if code != 0:
            raise PermanentDeliveryError(f"{self._binary} exited with status {code}" + (f": {said}" if said else ""))
