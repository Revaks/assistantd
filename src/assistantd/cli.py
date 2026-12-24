"""The thin control client (plan Task 15, spec §10.1): JSON-RPC over the Unix socket, for a person at a terminal."""

import argparse
import json
import socket
import sys
from pathlib import Path
from typing import Any

from .paths import default_paths


class RpcCallError(Exception):
    """The daemon answered with a JSON-RPC error."""

    def __init__(self, code: int, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


class ControlClient:
    def __init__(self, socket_path: Path) -> None:
        self._socket_path = Path(socket_path)

    def call(self, method: str, params: dict | None = None, *, timeout: float = 10.0) -> Any:
        """One request, one answer: the result, or `RpcCallError` when the daemon refused it."""
        request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(self._socket_path))
            sock.sendall(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
            with sock.makefile("rb") as lines:
                raw = lines.readline()
        if not raw:
            raise ConnectionError("the daemon closed the connection without answering")
        try:
            answer = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ConnectionError("the daemon answered with something that is not JSON") from None
        if not isinstance(answer, dict):
            raise ConnectionError("the daemon answered with something that is not a JSON-RPC response")
        if "error" in answer:
            error = answer["error"]
            if not isinstance(error, dict):
                raise ConnectionError("the daemon answered with something that is not a JSON-RPC error object")
            raise RpcCallError(error.get("code", 0), error.get("message", ""))
        if "result" not in answer:
            raise ConnectionError("the daemon answered without a result")
        return answer["result"]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="assistant", description="Control the assistantd daemon.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="show the state of the daemon")
    remind = commands.add_parser("remind", help="add a reminder")
    remind.add_argument("text")
    when = remind.add_mutually_exclusive_group(required=True)
    when.add_argument("--in", dest="in_", metavar="DURATION")
    when.add_argument("--at", metavar="TIMESTAMP")
    reminders = commands.add_parser("reminders", help="list and change reminders")
    sub = reminders.add_subparsers(dest="reminders_command", required=True)
    listing = sub.add_parser("list", help="show reminders")
    listing.add_argument("--status")
    for name in ("done", "cancel"):
        item = sub.add_parser(name)
        item.add_argument("id", type=int)
    snooze = sub.add_parser("snooze")
    snooze.add_argument("id", type=int)
    snooze.add_argument("minutes", type=int)
    commands.add_parser("monitors", help="show monitor states")
    commands.add_parser("reload", help="reload the configuration")
    commands.add_parser("doctor", help="check every part of the daemon")
    return parser


def _status(client: Any) -> int:
    status = client.call("system.status")
    print(f"assistantd {status.get('version', '?')}")
    print(f"uptime: {status.get('uptime_seconds', 0)} s")
    for name, count in status.get("counts", {}).items():
        print(f"{name}: {count}")
    channels = status.get("channels") or {}
    if channels:
        print("channels: " + ", ".join(f"{name}={'on' if enabled else 'off'}" for name, enabled in channels.items()))
    return 0


def _remind(args: argparse.Namespace, client: Any) -> int:
    if args.in_ is not None:
        params = {"text": args.text, "in": args.in_}
    else:
        params = {"text": args.text, "at": args.at}
    reminder = client.call("reminders.add", params)
    print(f"#{reminder['id']} {reminder['due_at']}")
    return 0


def _reminders(args: argparse.Namespace, client: Any) -> int:
    if args.reminders_command == "list":
        params = {"status": args.status} if args.status else {}
        reminders = client.call("reminders.list", params)
        if not reminders:
            print("no reminders")
            return 0
        for item in reminders:
            print(f"#{item['id']} [{item['status']}] {item['due_at']} {item['text']}")
        return 0
    if args.reminders_command == "snooze":
        client.call("reminders.snooze", {"id": args.id, "minutes": args.minutes})
    else:
        client.call(f"reminders.{args.reminders_command}", {"id": args.id})
    print("ok")
    return 0


def _monitors(client: Any) -> int:
    monitors = client.call("monitors.list")
    if not monitors:
        print("no monitors")
        return 0
    for item in monitors:
        line = f"{item.get('id', '?')} [{item.get('status', 'unknown')}]"
        if item.get("value") is not None:
            line += f" value={item['value']}"
        if item.get("last_error"):
            line += f" error={item['last_error']}"
        print(line)
    return 0


def _doctor(client: Any) -> int:
    checks = client.call("doctor").get("checks", [])
    for check in checks:
        mark = "OK" if check.get("ok") else "FAIL"
        print(f"{mark} {check.get('name')}: {check.get('detail', '')}")
    return 0 if all(check.get("ok") for check in checks) else 1


def main(argv: list[str] | None = None, *, client_factory: Any = None) -> int:
    """Run one command; the return code is the answer: 0 done, 1 refused or unreachable, 2 bad arguments."""
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:                            # argparse ends with SystemExit: here it is a return code
        return exc.code if isinstance(exc.code, int) else 0
    make = client_factory if client_factory is not None else (lambda: ControlClient(default_paths().socket_path))
    try:
        client = make()
        if args.command == "status":
            return _status(client)
        if args.command == "remind":
            return _remind(args, client)
        if args.command == "reminders":
            return _reminders(args, client)
        if args.command == "monitors":
            return _monitors(client)
        if args.command == "reload":
            print(client.call("config.reload").get("config_hash", ""))
            return 0
        if args.command == "doctor":
            return _doctor(client)
        return 2
    except RpcCallError as exc:
        print(f"assistantd: {exc.message} (code {exc.code})", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"assistantd: cannot reach the daemon ({exc})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
