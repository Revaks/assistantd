"""The daemon's own entry: `assistantd run` and `assistantd version` (plan Task 14)."""

import argparse
import asyncio
import sys

from . import __version__
from .daemon import run_daemon
from .paths import default_paths


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="assistantd", description="Local autonomous assistant daemon.")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("run", help="run the daemon")
    commands.add_parser("version", help="print the version")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:                            # argparse ends with SystemExit: here it is a return code
        return exc.code if isinstance(exc.code, int) else 0
    if args.command == "run":
        return asyncio.run(run_daemon(default_paths()))
    if args.command == "version":
        print(__version__)
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
