"""Module entrypoint (`python -m tradegate`)."""

from __future__ import annotations

from tradegate.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
