"""Executable entry point for Disa Sync (defaults to GUI when run without args)."""

from __future__ import annotations

import sys

from disa_sync.cli import main as cli_main


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        return cli_main(["gui"])
    return cli_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
