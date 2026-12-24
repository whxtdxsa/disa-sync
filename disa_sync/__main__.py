"""Allow running via `python -m disa_sync`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
