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
    rules = commands.add_parser("rules", help="list, enable or disable rules")
    rsub = rules.add_subparsers(dest="rules_command")
    rsub.add_parser("list", help="show rules")
    for name in ("enable", "disable"):
        item = rsub.add_parser(name)
        item.add_argument("id")
    jobs = commands.add_parser("jobs", help="list and run scheduled jobs")
    jsub = jobs.add_subparsers(dest="jobs_command")
    jsub.add_parser("list", help="show jobs")
    jrun = jsub.add_parser("run", help="run a job now")
    jrun.add_argument("id")
    ask = commands.add_parser("ask", help="ask the LLM (free-form request through its tools)")
    ask.add_argument("text", nargs="+")
    ask.add_argument("--chat-id", type=int, default=None,
                     help="Telegram chat id for confirmation buttons of mutating actions")
    runs = commands.add_parser("runs", help="show run history")
    runs.add_argument("id", nargs="?")
    runs.add_argument("--limit", type=int)
    audit = commands.add_parser("audit", help="show recent audit rows")
    audit.add_argument("--limit", type=int)
    otp = commands.add_parser("otp", help="manage manual access codes")
    osub = otp.add_subparsers(dest="otp_command", required=True)
    gen = osub.add_parser("generate")
    gen.add_argument("--count", type=int, default=1)
    gen.add_argument("--uses", type=int, default=30)
    gen.add_argument("--ttl", default="24h")
    gen.add_argument("--label", default="")
    osub.add_parser("list")
    osub.add_parser("status")
    revoke = osub.add_parser("revoke")
    revoke.add_argument("id", type=int)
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


def _rules(args: argparse.Namespace, client: Any) -> int:
    if args.rules_command in (None, "list"):
        rules = client.call("rules.list")
        if not rules:
            print("no rules")
            return 0
        for item in rules:
            if not item.get("enabled", True):
                status = "disabled(config)"
            elif item.get("disabled"):
                status = "disabled"
                if item.get("disabled_reason"):
                    status += f"({item['disabled_reason']})"
            else:
                status = "enabled"
            print(f"{item.get('id', '?')} [{status}] mode={item.get('mode')} "
                  f"failures={item.get('consecutive_failures', 0)}")
        return 0
    client.call(f"rules.{args.rules_command}", {"id": args.id})
    print("ok")
    return 0


def _runs(args: argparse.Namespace, client: Any) -> int:
    if args.id is not None:
        run = client.call("runs.get", {"id": args.id})
        print(f"{run['id']} [{run['status']}] {run['def_type']}:{run['def_id']} error={run.get('error')}")
        for step in run.get("steps", []):
            line = f"  #{step['step_index']} {step['name']} {step['tool']} [{step['status']}]"
            if step.get("exit_code") is not None:
                line += f" exit={step['exit_code']}"
            if step.get("error"):
                line += f" error={step['error']}"
            print(line)
        return 0
    params = {"limit": args.limit} if args.limit is not None else {}
    runs = client.call("runs.list", params)
    if not runs:
        print("no runs")
        return 0
    for item in runs:
        line = f"{item['id']} [{item['status']}] {item['def_type']}:{item['def_id']}"
        if item.get("error"):
            line += f" error={item['error']}"
        print(line)
    return 0


def _audit(args: argparse.Namespace, client: Any) -> int:
    params = {"limit": args.limit} if args.limit is not None else {}
    rows = client.call("audit.tail", params)
    if not rows:
        print("no audit rows")
        return 0
    for row in rows:
        line = (f"{row['ts']} {row['actor']} {row.get('actor_id') or '-'} {row['action']} "
                f"{row.get('target') or '-'} [{row['result']}]")
        if row.get("detail"):
            line += f" {row['detail']}"
        print(line)
    return 0


def _jobs(args: argparse.Namespace, client: Any) -> int:
    if args.jobs_command == "run":
        result = client.call("jobs.run", {"id": args.id})
        print(f"{result.get('job_id')} run {result.get('run_id')}")
        return 0
    jobs = client.call("jobs.list")
    if not jobs:
        print("no jobs")
        return 0
    for item in jobs:
        state = "disabled" if not item.get("enabled", True) else "enabled"
        line = (f"{item.get('id', '?')} [{state}] schedule={item.get('schedule')} "
                f"next={item.get('next_scheduled_at') or '-'}")
        if item.get("running"):
            line += f" running={item.get('active_run_id')}"
        elif item.get("last_run_status"):
            line += f" last={item['last_run_status']}"
        print(line)
    return 0


def _ask(args: argparse.Namespace, client: Any) -> int:
    params: dict[str, Any] = {"text": " ".join(args.text)}
    if args.chat_id is not None:
        params["chat_id"] = args.chat_id
    # A model call plus its tool rounds can outlast the default 10 s socket timeout.
    try:
        result = client.call("llm.ask", params, timeout=300.0)
    except TypeError:
        result = client.call("llm.ask", params)
    print(result.get("answer", ""))
    if result.get("pending_confirmation_id") is not None:
        print(f"pending confirmation: {result['pending_confirmation_id']} "
              "(approve it with the Telegram buttons)", file=sys.stderr)
    return 0


def _doctor(client: Any) -> int:
    checks = client.call("doctor", timeout=45.0).get("checks", [])
    for check in checks:
        mark = "OK" if check.get("ok") else "FAIL"
        print(f"{mark} {check.get('name')}: {check.get('detail', '')}")
    return 0 if checks and all(check.get("ok") for check in checks) else 1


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
        if args.command == "rules":
            return _rules(args, client)
        if args.command == "jobs":
            return _jobs(args, client)
        if args.command == "ask":
            return _ask(args, client)
        if args.command == "runs":
            return _runs(args, client)
        if args.command == "audit":
            return _audit(args, client)
        if args.command == "otp":
            if args.otp_command == "generate":
                from .timeutil import parse_duration
                try:
                    ttl = int(parse_duration(args.ttl).total_seconds())
                except ValueError as exc:
                    print(f"assistant: {exc}", file=sys.stderr)
                    return 2
                result = client.call("otp.generate", {"count": args.count, "uses": args.uses,
                                                       "ttl_seconds": ttl, "label": args.label})
                for code in result["codes"]:
                    print(code)
            elif args.otp_command == "revoke":
                client.call("otp.revoke", {"id": args.id})
                print("ok")
            else:
                print(json.dumps(client.call("otp." + args.otp_command), ensure_ascii=False, indent=2))
            return 0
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
