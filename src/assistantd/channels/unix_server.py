"""Control socket (spec §10.1, §11.2): JSON-RPC over a Unix socket that only its owner may use."""

import asyncio
import logging
import os
import socket
import stat
import struct
from pathlib import Path

from ..rpc import RpcDispatcher

log = logging.getLogger(__name__)


def peer_uid(writer: asyncio.StreamWriter) -> int:
    """The UID of the process at the other end, as the kernel saw it when the connection was made."""
    credentials = writer.get_extra_info("socket").getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", credentials)
    return uid


def _private_directory(directory: Path) -> None:
    """Create the directory, with whatever parents it lacks, for the owner only.

    An existing directory is not touched, only checked: the owner alone may use it (0700, spec §10.1).
    One that others can enter would show them the socket; one they can write into could hold
    a socket of their own under our name.
    """
    missing: list[Path] = []
    level = directory
    while not level.exists():
        missing.append(level)
        level = level.parent
    for level in reversed(missing):
        level.mkdir(mode=0o700)                # nothing in it for the umask to take away
    if directory.stat().st_mode & 0o077:
        raise RuntimeError(f"{directory} is not private: group or others may use it (expected 0700)")


class UnixRpcServer:
    def __init__(
        self, socket_path: Path, dispatcher: RpcDispatcher, *, max_line_bytes: int = 1_048_576,
    ) -> None:
        self._path = Path(socket_path)
        self._dispatcher = dispatcher
        self._max_line_bytes = max_line_bytes
        self._server: asyncio.AbstractServer | None = None
        self._connections: set[asyncio.Task[None]] = set()
        self._stopping = False                         # said by stop(): what comes after it is not served

    @property
    def listening(self) -> bool:
        return self._server is not None and self._server.is_serving()

    async def start(self) -> None:
        """Listen on the socket; a leftover socket of an earlier run is replaced.

        Anything else found at the path (a file, a directory, a symlink) is left alone and
        refuses the start: it was not ours to remove.
        """
        if self._server is not None:
            raise RuntimeError("the control server is already running")
        self._stopping = False
        _private_directory(self._path.parent)
        try:
            found = self._path.lstat()
        except FileNotFoundError:
            found = None
        if found is not None:
            if not stat.S_ISSOCK(found.st_mode):
                raise RuntimeError(f"{self._path} exists and is not a socket")
            self._path.unlink()
        self._server = await asyncio.start_unix_server(
            self._serve, path=str(self._path), limit=self._max_line_bytes)
        # Until then the socket had what the umask left (0755 under the usual one). Nothing of ours runs
        # between the two lines, and a stranger who connects in that moment is refused by the uid check.
        os.chmod(self._path, 0o600)

    async def stop(self) -> None:
        """Stop listening, end every open connection and remove the socket. Safe to call twice.

        A request that is still being answered is abandoned: the loop's own `wait_closed()`
        knows nothing of the tasks serving the connections, so they are ended here.
        """
        server, self._server = self._server, None
        if server is None:
            return                                   # never started: nothing here is ours
        self._stopping = True                        # before anything else: a task that starts later reads it
        server.close()
        here = asyncio.current_task()
        serving = [task for task in self._connections if task is not here]
        for task in serving:
            task.cancel()
        await server.wait_closed()                    # and with it the tasks that were cancelled above
        try:
            self._path.unlink()
        except FileNotFoundError:
            pass

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """One connection: requests are answered one after another, in the order they came."""
        task = asyncio.current_task()
        self._connections.add(task)
        try:
            if self._stopping:
                return                               # accepted a moment before stop(): closed, not served
            uid = peer_uid(writer)
            if uid != os.getuid():
                log.warning("control socket: a connection from uid %d was refused", uid)
                return
            # The iterator ends at EOF, with a last line that has no newline included, so a client
            # that goes away can never leave this loop spinning.
            try:
                async for line in reader:
                    if line.strip():                   # blank lines are ignored
                        response = await self._dispatcher.handle_line(line)
                        writer.write(response + b"\n")
                        await writer.drain()
            except (ValueError, asyncio.LimitOverrunError):
                log.warning("control socket: a request over %d bytes; that connection is closed",
                            self._max_line_bytes)
        except ConnectionError:
            pass                                      # the client went away while it was served
        except Exception:
            log.exception("control socket: a connection could not be served")
        finally:
            self._connections.discard(task)
            writer.close()
