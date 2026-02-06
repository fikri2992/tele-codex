from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Sequence

from src.bootstrap.app import run as run_bot


def _resolve_cwd(raw: str | None) -> str:
    value = (raw or "").strip()
    base = Path(value) if value else Path.cwd()
    path = base.expanduser().resolve()
    if not path.exists():
        raise SystemExit(f"Invalid --cwd: path does not exist: {path}")
    if not path.is_dir():
        raise SystemExit(f"Invalid --cwd: not a directory: {path}")
    return str(path)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="telecodex",
        description="Run Tele-Codex Telegram bot from any working directory.",
    )
    parser.add_argument(
        "--cwd",
        dest="root_cwd",
        help="Repository/workspace directory to run Codex in (default: current directory).",
    )

    subparsers = parser.add_subparsers(dest="command")
    run_parser = subparsers.add_parser("run", help="Start the Telegram bot.")
    run_parser.add_argument(
        "--cwd",
        dest="run_cwd",
        help="Repository/workspace directory to run Codex in (default: current directory).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    command = args.command or "run"
    if command != "run":
        raise SystemExit(f"Unsupported command: {command}")

    run_cwd = getattr(args, "run_cwd", None)
    root_cwd = getattr(args, "root_cwd", None)
    command_cwd = run_cwd or root_cwd
    cwd = _resolve_cwd(command_cwd)
    os.environ["CODEX_CWD"] = cwd
    run_bot()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
