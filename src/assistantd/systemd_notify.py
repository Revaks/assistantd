"""sd_notify(3): tell systemd how the daemon is doing (spec §4.2)."""

import logging
import os
import socket

log = logging.getLogger(__name__)


def sd_notify(state: str, *, notify_socket: str | None = None) -> None:
    """Send one state datagram to the socket of systemd; silently do nothing when there is none.

    `notify_socket` names the socket; without it the NOTIFY_SOCKET of the environment is used.
    An abstract socket is written with a leading "@" and is sent to with a leading NUL byte.
    A socket that cannot be reached is not an error: the daemon must work without systemd too.
    """
    target = notify_socket if notify_socket is not None else os.environ.get("NOTIFY_SOCKET")
    if not target:
        return
    if target.startswith("@"):
        target = "\0" + target[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(state.encode("utf-8"), target)
    except OSError as exc:
        log.debug("sd_notify could not send %r: %s", state, exc)
