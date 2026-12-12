"""M4-T3 — the data gate: the one place that decides whether a number may be printed.

BUILD_PLAN M4-T3, PRD F6/F7 and §Closed-World Invariants. PRD F7 says a report prints
"insufficient data" *instead of a number* when coverage or N is under threshold, and the
invariant is absolute: no metric is emitted for a window below the gate. A rule that absolute
belongs in one function with one signature, not in a comparison copy-pasted into each caller
that grows a number — so every emitter (:mod:`glucoseledger.metrics` today, the window and
report layers later) asks this module, and the schema refuses the row that ignores the answer.

Two halves, deliberately separate:

* **``coverage_pct``** is presence — of 288 expected five-minute readings, how many arrived.
  It says nothing about whether what arrived is analysable.
* **``n``** is the count whose *values* enter the statistics — presence minus the readings the
  flag rules kept out (M4-T2). A day of 288 warmup readings is 100 % coverage and has no
  measurable series at all, which is exactly the case the ``n`` half exists for.

Both halves must pass. Below ``coverage_pct < 70`` or ``n < 12`` the decision carries
``insufficient_data = True`` and the caller emits no metric.

Boundaries are exact and inclusive: 70.0 % coverage with n = 12 is above the gate, 69.9 % or
n = 11 is below it. The comparison uses the numbers that will be *printed* (the caller passes
its rounded coverage), so a report cannot show "coverage 69.9 %" beside a mean.

**The floor cannot be moved down.** 70 % and 12 are PRD thresholds, so ``evaluate`` accepts a
tighter call — a report for a 90 % window, say — and refuses a looser one with
``ValueError``. That is what stops a future caller from making a quiet number possible; the
schema enforces the same floor independently in ``metrics_daily`` and ``metrics_windows``
(migration v3), so relaxing this module alone would hit a CHECK constraint rather than ship.

No clock, no randomness, no environment: the decision is a pure function of its arguments.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from glucoseledger import store

__all__ = [
    "COVERAGE_REASON",
    "MIN_COVERAGE_PCT",
    "MIN_N",
    "N_REASON",
    "GateDecision",
    "evaluate",
    "main",
]

#: The PRD floors, one definition each — the DDL in :mod:`glucoseledger.store` formats the same
#: constants into its CHECK constraints, so the code and the schema cannot drift apart.
MIN_COVERAGE_PCT = store.MIN_COVERAGE_PCT
MIN_N = store.MIN_N

#: Machine-readable reasons, in the fixed order they are reported (coverage first: it is the
#: number the report prints before anything else).
COVERAGE_REASON = "coverage_below_min"
N_REASON = "n_below_min"


@dataclass(frozen=True)
class GateDecision:
    """What the gate says about one day or window, and why.

    ``n`` and ``coverage_pct`` are recorded alongside the thresholds so the refusal explains
    itself: a reader of the JSON can see *which* half failed without recomputing anything.
    """

    n: int
    coverage_pct: float
    min_n: int = MIN_N
    min_coverage_pct: float = MIN_COVERAGE_PCT

    @property
    def reasons(self) -> tuple[str, ...]:
        """The failed halves, coverage first; empty means the gate is open."""
        found: list[str] = []
        if self.coverage_pct < self.min_coverage_pct:
            found.append(COVERAGE_REASON)
        if self.n < self.min_n:
            found.append(N_REASON)
        return tuple(found)

    @property
    def insufficient_data(self) -> bool:
        """``True`` when no metric may be emitted. Named for the output field it produces."""
        return bool(self.reasons)

    @property
    def details(self) -> tuple[str, ...]:
        """The reasons as descriptive text, e.g. ``coverage 42.0% < 70.0%``.

        Descriptive only: no judgement, no advice, and no rounding beyond the printed value.
        """
        found: list[str] = []
        if self.coverage_pct < self.min_coverage_pct:
            found.append(
                f"coverage {self.coverage_pct:.1f}% < {self.min_coverage_pct:.1f}%"
            )
        if self.n < self.min_n:
            found.append(f"n {self.n} < {self.min_n}")
        return tuple(found)

    def explain(self) -> str:
        """The details joined for a single line of text; empty string when the gate is open."""
        return "; ".join(self.details)

    def as_json(self) -> dict[str, Any]:
        """Fixed keys, fixed order — the same decision always serialises the same way."""
        return {
            "n": self.n,
            "coverage_pct": self.coverage_pct,
            "min_n": self.min_n,
            "min_coverage_pct": self.min_coverage_pct,
            "insufficient_data": self.insufficient_data,
            "reasons": list(self.reasons),
            "details": list(self.details),
        }


def evaluate(
    n: int,
    coverage_pct: float,
    *,
    min_n: int = MIN_N,
    min_coverage_pct: float = MIN_COVERAGE_PCT,
) -> GateDecision:
    """Decide whether a metric may be emitted for ``n`` readings at ``coverage_pct``.

    ``min_n`` and ``min_coverage_pct`` let a caller ask for *more* data than the PRD floor
    (a weekly window that wants 90 %), never less: a threshold under the floor raises
    ``ValueError`` rather than returning a decision the invariant forbids.
    """
    if min_coverage_pct < MIN_COVERAGE_PCT:
        raise ValueError(
            f"min_coverage_pct {min_coverage_pct} is below the PRD floor {MIN_COVERAGE_PCT}; "
            "the gate may be tightened, never relaxed"
        )
    if min_n < MIN_N:
        raise ValueError(
            f"min_n {min_n} is below the PRD floor {MIN_N}; "
            "the gate may be tightened, never relaxed"
        )
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        raise ValueError(f"n must be a non-negative integer, got {n!r}")
    if not 0 <= coverage_pct <= 100:
        raise ValueError(f"coverage_pct must be within 0..100, got {coverage_pct!r}")

    return GateDecision(
        n=n,
        coverage_pct=float(coverage_pct),
        min_n=min_n,
        min_coverage_pct=float(min_coverage_pct),
    )


# --- CLI ----------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m glucoseledger.gate",
        description="Ask the data gate about one day or window: may a metric be emitted?",
    )
    parser.add_argument("--n", type=int, required=True, help="readings entering the statistics")
    parser.add_argument(
        "--coverage", type=float, required=True, help="presence coverage in percent (0..100)"
    )
    parser.add_argument("--min-n", type=int, default=MIN_N, help=f"default: {MIN_N}")
    parser.add_argument(
        "--min-coverage",
        type=float,
        default=MIN_COVERAGE_PCT,
        help=f"default: {MIN_COVERAGE_PCT} (the floor)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Print the decision as JSON. Exit 0 = sufficient, 1 = insufficient, 2 = bad input."""
    args = _parser().parse_args(argv)
    try:
        decision = evaluate(
            args.n, args.coverage, min_n=args.min_n, min_coverage_pct=args.min_coverage
        )
    except ValueError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    json.dump(decision.as_json(), sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 1 if decision.insufficient_data else 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
