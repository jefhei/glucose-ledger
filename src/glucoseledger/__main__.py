"""``python -m glucoseledger`` — the same entry point the ``glucoseledger`` script installs.

Kept as a one-line delegation so the Makefile targets, the console script and a hand-run
``python -m`` are one code path and cannot drift apart.
"""

from __future__ import annotations

from glucoseledger.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
