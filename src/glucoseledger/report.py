"""M5-T1 — ``report.py``: the report contract and its markdown rendering.

BUILD_PLAN M5-T1, PRD F7 and §Data Contracts ("Report contract"). The report is the one
artifact a human reads, so its shape is fixed here rather than left to whichever section
happened to be written first: **coverage first, then metrics, then flags**. Coverage leads
because a number computed over a half-missing week is a different claim than the same
number over a complete one, and a reader must be able to see the completeness before the
statistics.

Every field of the PRD contract is present, with the same names where the PRD names one:

* **The window.** ``window_days`` local days ending at the last live reading's
  ``America/Chicago`` date (or an explicit ``end_date``). Days with no readings are part
  of the window: a dark day is the most important thing coverage can report, and dropping
  it from the denominator would inflate coverage. 288 expected five-minute readings per
  day.
* **Coverage.** ``n_entries`` is presence — every live ``sgv`` reading whose local date is
  in the window. ``coverage_pct`` is ``100 * present / (window_days * 288)``, capped at
  100. ``n_analysed`` is presence minus readings the flag rules kept out (warmup,
  compression-suspect) and ``n_excluded`` is the difference, so a reader can reconcile the
  two. ``gap_count`` counts pauses longer than :data:`metrics.GAP_THRESHOLD_MS` whose last
  reading before the hole falls in the window — the same attribution as ``metrics_daily``.
* **Metrics.** Mean, TIR/TBR/TAR, CV% and GMI are computed over all analysed readings in
  the window, with the exact definitions of :mod:`glucoseledger.metrics` (range 70–180
  inclusive, sample CV, the published GMI transform). Behind the same data gate
  (:func:`glucoseledger.gate.evaluate`): below 70 % coverage or under 12 analysed readings,
  ``insufficient_data`` is true, every metric field is NULL, and the reasons say which
  half failed. A number is never printed beside a failed gate.
* **Meals.** ``meals_logged`` counts meal treatments (``Meal Bolus`` / ``Carb Correction``)
  dated inside the window; ``meals_analysed`` counts the ones whose postprandial result
  (M4-T6) was not ``insufficient_data``. A ``Note`` is not a meal.
* **Flags.** The window's flag annotations, formatted ``flag:detail`` (e.g.
  ``gap:2026-11-11T01:55/08:00``), de-duplicated in the flag set's deterministic order
  (reading time, flag name, entry id). Flags annotate; the list is how the flagged parts
  of the week stay visible even when their readings were excluded from a statistic.
* **The versioned caveat block (M5-T2).** After the flags, the report closes with the
  caveat block: the statements a reader needs in order to read the numbers and the flags
  correctly. It is rendered from the contract's own fields (:func:`render_caveats`) rather
  than pasted from the README, so it cannot drift from what the report measured — the
  window and its coverage, which state the data gate was in, and how many readings were
  excluded are all read off the same contract the markdown was built from. The same lines
  are carried in the JSON output as ``caveats``, stamped with
  :data:`CAVEAT_VERSION` (the version of this text) and :data:`store.CODE_VERSION`. A
  change to the wording must bump ``CAVEAT_VERSION``: the version identifies the exact
  text a human signed off (PRD §Closed-World Invariants, `[review]`), and a test pins
  both the version and the lines.

``imports_raw`` is never read: the report reads ``v_live_entries`` through the same live
path as the metrics and flags layers, so an offline CSV cannot change the window, the
coverage or a flag.

Nothing here reads a clock, a random source or the environment, and nothing depends on
SQLite row order: the window is derived from the fixture timestamps, rows are ordered by
``(date, _id)``, flags in their fixed order, and the markdown is assembled line by line.
Two runs over the same mirror produce byte-identical JSON and markdown, stamped with
:data:`store.CODE_VERSION`.

What is deliberately not here: any judgement or advice. No "you should", no dosing, no
diagnosis, no good/bad labels — descriptive statistics of a series, and the gaps and
flags that qualify them.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date as Date
from datetime import datetime, timedelta
from typing import Any

from glucoseledger import gate, metrics, postprandial, store

__all__ = [
    "CAVEAT_VERSION",
    "DEFAULT_WINDOW_DAYS",
    "ReportContract",
    "compute_report",
    "main",
    "render_caveats",
    "render_markdown",
]

#: The weekly report window, in local days. A caller may ask for another width.
DEFAULT_WINDOW_DAYS = 7

#: Version of the caveat text. The block is carried in the contract, the JSON output and
#: the rendered markdown; bump this whenever the wording below changes, because the version
#: identifies the exact text a human signs off (PRD F7, `[review]` invariant).
CAVEAT_VERSION = "2026-11-24"

LOCAL_TZ = metrics.LOCAL_TZ
GAP_THRESHOLD_MS = metrics.GAP_THRESHOLD_MS


def render_caveats(contract: ReportContract) -> tuple[str, ...]:
    """The versioned caveat block, rendered from the contract's own fields (M5-T2).

    Every line that states a number reads it off ``contract`` — the window, the coverage,
    which state the data gate was in, how many readings were excluded, and the caveat and
    code versions — so the block cannot describe a report it did not come from and needs
    no copy of the text in the README. The remaining lines are the standing rules of the
    series (gaps stay gaps, imports never join live numbers, descriptive only). Fixed
    order, no clock, no branching on anything but the contract.
    """
    lines: list[str] = [
        f"Caveat block version {contract.caveat_version}; "
        f"code version {contract.code_version}.",
    ]

    if contract.window_start is None or contract.window_end is None:
        lines.append(
            "Window: no readings in the mirror, so there is no window to describe and no "
            "reading is invented to fill one."
        )
    else:
        expected = contract.window_days * metrics.EXPECTED_READINGS_PER_DAY
        lines.append(
            f"Window: {contract.window_days} local day(s) ending {contract.window_end} "
            f"({LOCAL_TZ}); {contract.coverage_pct:.1f}% coverage, {contract.n_entries} of "
            f"{expected} expected {metrics.EXPECTED_CADENCE_MINUTES}-minute readings present."
        )

    thresholds = (
        f"thresholds {gate.MIN_COVERAGE_PCT:.1f}% coverage and {gate.MIN_N} analysed readings"
    )
    if contract.insufficient_data:
        reasons = ", ".join(contract.reasons)
        lines.append(
            f"Data gate: closed at {contract.coverage_pct:.1f}% coverage and "
            f"{contract.n_analysed} analysed readings ({thresholds}; reasons: {reasons}); "
            "no metric is emitted."
        )
    else:
        lines.append(
            f"Data gate: open at {contract.coverage_pct:.1f}% coverage and "
            f"{contract.n_analysed} analysed readings ({thresholds})."
        )

    lines.extend(
        [
            f"Flags: {contract.n_excluded} of {contract.n_entries} present readings were "
            "excluded from the statistics; every flagged reading stays in the flag list and "
            "no reading is deleted.",
            "Gaps: a gap is reported as a gap; no value is interpolated, forward-filled or "
            "zero-filled.",
            "Imports: offline CSV rows (imports_raw) are never joined into these live numbers.",
            "Scope: descriptive statistics of the stored series only; not a medical device, "
            "and not a basis for a treatment decision.",
        ]
    )
    return tuple(lines)


@dataclass(frozen=True)
class ReportContract:
    """The report's numbers, fixed-key so the JSON and the markdown cannot drift apart."""

    window_days: int
    window_start: str | None
    window_end: str | None
    n_entries: int
    n_analysed: int
    n_excluded: int
    coverage_pct: float
    gap_count: int
    mean: float | None
    tir_pct: float | None
    below_pct: float | None
    above_pct: float | None
    cv_pct: float | None
    gmi_pct: float | None
    meals_logged: int
    meals_analysed: int
    flags: tuple[str, ...]
    insufficient_data: bool
    reasons: tuple[str, ...]
    caveat_version: str = CAVEAT_VERSION
    code_version: str = field(default_factory=lambda: store.CODE_VERSION)

    def caveats(self) -> tuple[str, ...]:
        """The versioned caveat block, rendered from this contract's own fields (M5-T2)."""
        return render_caveats(self)

    def as_json(self) -> dict[str, Any]:
        return {
            "window_days": self.window_days,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "n_entries": self.n_entries,
            "n_analysed": self.n_analysed,
            "n_excluded": self.n_excluded,
            "coverage_pct": self.coverage_pct,
            "gap_count": self.gap_count,
            "mean": self.mean,
            "tir_pct": self.tir_pct,
            "below_pct": self.below_pct,
            "above_pct": self.above_pct,
            "cv_pct": self.cv_pct,
            "gmi_pct": self.gmi_pct,
            "meals_logged": self.meals_logged,
            "meals_analysed": self.meals_analysed,
            "flags": list(self.flags),
            "insufficient_data": self.insufficient_data,
            "reasons": list(self.reasons),
            "caveat_version": self.caveat_version,
            "caveats": list(self.caveats()),
            "code_version": self.code_version,
        }


# --- reading the mirror -------------------------------------------------------------


def _local_date(ms: int) -> Date:
    """The ``America/Chicago`` calendar date of an epoch-ms instant."""
    return datetime.fromtimestamp(ms / 1000, tz=LOCAL_TZ).date()


def _readings(conn: sqlite3.Connection) -> list[metrics.Reading]:
    """The live ``sgv`` series, oldest first, ties broken by ``_id``.

    The only read path is ``v_live_entries``: ``imports_raw`` is never joined in.
    """
    rows = conn.execute(
        "SELECT _id, date, sgv FROM v_live_entries "
        "WHERE type = 'sgv' AND sgv IS NOT NULL ORDER BY date, _id"
    )
    return [metrics.Reading(str(row[0]), int(row[1]), int(row[2])) for row in rows]


def _gap_starts(readings: Sequence[metrics.Reading]) -> dict[Date, int]:
    """Count gaps per day, attributed to the day of the last reading before the hole."""
    counts: dict[Date, int] = {}
    for earlier, later in zip(readings, readings[1:], strict=False):
        if later.date - earlier.date <= GAP_THRESHOLD_MS:
            continue
        day = _local_date(earlier.date)
        counts[day] = counts.get(day, 0) + 1
    return counts


def _percent(part: int | float, whole: int | float) -> float:
    return round(100.0 * part / whole, 1)


def _parse_end_date(value: str | Date | None) -> Date | None:
    if value is None or isinstance(value, Date):
        return value
    try:
        return Date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"end_date must be YYYY-MM-DD, got {value!r}") from exc


def _window_dates(start: Date, window_days: int) -> list[Date]:
    return [start + timedelta(days=offset) for offset in range(window_days)]


def _window_flags(
    flag_set_flags: Sequence[Any],
    entry_days: dict[str, Date],
    days: set[Date],
) -> tuple[str, ...]:
    """The window's flags as ``flag:detail`` strings, unique, in the flag set's order."""
    seen: set[str] = set()
    found: list[str] = []
    for flag in flag_set_flags:
        day = entry_days.get(flag.entry_id)
        if day not in days:
            continue
        label = f"{flag.flag}:{flag.detail}" if flag.detail else flag.flag
        if label in seen:
            continue
        seen.add(label)
        found.append(label)
    return tuple(found)


def compute_report(
    conn: sqlite3.Connection,
    *,
    window_days: int = DEFAULT_WINDOW_DAYS,
    end_date: str | Date | None = None,
) -> ReportContract:
    """The report contract for the last ``window_days`` local days of the live series.

    Reads the mirror and computes the flags, metrics and meal analyses in memory (never
    from a stale derived table); writes nothing.
    """
    if not isinstance(window_days, int) or isinstance(window_days, bool) or window_days < 1:
        raise ValueError(f"window_days must be a positive integer, got {window_days!r}")
    explicit_end = _parse_end_date(end_date)

    from glucoseledger import flags as quality

    store.require_schema(conn)
    readings = _readings(conn)
    flag_set = quality.compute(conn)
    excluded = flag_set.excluded

    if readings:
        last_day = _local_date(readings[-1].date)
    else:
        last_day = explicit_end
    if explicit_end is not None:
        end = explicit_end
    else:
        end = last_day

    meals = postprandial.compute(conn, flag_set=flag_set)

    if end is None:
        # No readings and no explicit end date: there is no day to anchor a window on.
        # Nothing is invented; the contract says so with zero counts and the gate closed.
        decision = gate.evaluate(n=0, coverage_pct=0.0)
        return ReportContract(
            window_days=window_days,
            window_start=None,
            window_end=None,
            n_entries=0,
            n_analysed=0,
            n_excluded=0,
            coverage_pct=0.0,
            gap_count=0,
            mean=None,
            tir_pct=None,
            below_pct=None,
            above_pct=None,
            cv_pct=None,
            gmi_pct=None,
            meals_logged=0,
            meals_analysed=0,
            flags=(),
            insufficient_data=True,
            reasons=decision.reasons,
        )

    start = end - timedelta(days=window_days - 1)
    days = set(_window_dates(start, window_days))

    window_readings = [r for r in readings if _local_date(r.date) in days]
    present = len(window_readings)
    values = [r.sgv for r in window_readings if r.entry_id not in excluded]
    n = len(values)
    n_excluded = present - n

    expected = window_days * metrics.EXPECTED_READINGS_PER_DAY
    coverage_pct = round(min(100.0, _percent(present, expected)), 1)
    decision = gate.evaluate(n=n, coverage_pct=coverage_pct)

    gaps = _gap_starts(readings)
    gap_count = sum(gaps.get(day, 0) for day in days)

    entry_days = {r.entry_id: _local_date(r.date) for r in readings}
    window_flags = _window_flags(flag_set.flags, entry_days, days)

    window_meals = [row for row in meals if Date.fromisoformat(row.meal_local[:10]) in days]
    meals_logged = len(window_meals)
    meals_analysed = sum(1 for row in window_meals if not row.insufficient_data)

    if decision.insufficient_data:
        return ReportContract(
            window_days=window_days,
            window_start=start.isoformat(),
            window_end=end.isoformat(),
            n_entries=present,
            n_analysed=n,
            n_excluded=n_excluded,
            coverage_pct=coverage_pct,
            gap_count=gap_count,
            mean=None,
            tir_pct=None,
            below_pct=None,
            above_pct=None,
            cv_pct=None,
            gmi_pct=None,
            meals_logged=meals_logged,
            meals_analysed=meals_analysed,
            flags=window_flags,
            insufficient_data=True,
            reasons=decision.reasons,
        )

    mean = math.fsum(values) / n
    below = sum(1 for value in values if value < metrics.RANGE_LOW)
    above = sum(1 for value in values if value > metrics.RANGE_HIGH)
    in_range = n - below - above

    return ReportContract(
        window_days=window_days,
        window_start=start.isoformat(),
        window_end=end.isoformat(),
        n_entries=present,
        n_analysed=n,
        n_excluded=n_excluded,
        coverage_pct=coverage_pct,
        gap_count=gap_count,
        mean=round(mean, 1),
        tir_pct=_percent(in_range, n),
        below_pct=_percent(below, n),
        above_pct=_percent(above, n),
        cv_pct=round(100.0 * statistics.stdev(values) / mean, 1),
        gmi_pct=round(metrics.GMI_INTERCEPT + metrics.GMI_SLOPE * mean, 1),
        meals_logged=meals_logged,
        meals_analysed=meals_analysed,
        flags=window_flags,
        insufficient_data=False,
        reasons=(),
    )


# --- rendering ----------------------------------------------------------------------


def render_markdown(contract: ReportContract) -> str:
    """The contract as markdown: coverage first, then metrics, then flags, then caveats.

    Descriptive only: measured values, the window they describe, the flags that qualify
    them, and the versioned caveat block (:func:`render_caveats`) that says how to read
    them. No rating, no recommendation, no advice.
    """
    if contract.window_start is None or contract.window_end is None:
        span = "no readings in the mirror, so no window to describe"
    else:
        span = (
            f"{contract.window_start} to {contract.window_end} "
            f"({contract.window_days} day(s), America/Chicago)"
        )

    lines: list[str] = [
        "# GlucoseLedger report",
        "",
        f"Window: {span}",
        "",
        "## Coverage",
        f"- Coverage: {contract.coverage_pct:.1f}% "
        f"({contract.n_entries} of "
        f"{contract.window_days * metrics.EXPECTED_READINGS_PER_DAY} expected "
        f"{metrics.EXPECTED_CADENCE_MINUTES}-minute readings present)",
        f"- Readings present: {contract.n_entries} "
        f"(analysed: {contract.n_analysed}, excluded by flags: {contract.n_excluded})",
        f"- Gaps > {GAP_THRESHOLD_MS // 60_000} min: {contract.gap_count}",
        "",
        "## Metrics",
    ]

    if contract.insufficient_data:
        reasons = ", ".join(contract.reasons)
        lines.append(
            f"insufficient_data: no metric emitted for this window ({reasons})"
        )
    else:
        lines.extend(
            [
                f"- Mean: {contract.mean:.1f} mg/dL",
                f"- Time in range (70-180 mg/dL): {contract.tir_pct:.1f}%",
                f"- Below 70 mg/dL: {contract.below_pct:.1f}%",
                f"- Above 180 mg/dL: {contract.above_pct:.1f}%",
                f"- CV: {contract.cv_pct:.1f}%",
                f"- GMI: {contract.gmi_pct:.1f}%",
            ]
        )
    lines.append(
        f"- Meals logged: {contract.meals_logged} (analysed: {contract.meals_analysed})"
    )

    lines.extend(["", "## Flags"])
    if contract.flags:
        lines.extend(f"- {flag}" for flag in contract.flags)
    else:
        lines.append("No flags in this window.")

    lines.extend(["", "## Caveats"])
    lines.extend(f"- {caveat}" for caveat in contract.caveats())

    return "\n".join(lines)


# --- CLI ----------------------------------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m glucoseledger.report",
        description="Render the report contract for the last N local days of the mirror.",
    )
    parser.add_argument(
        "--db", default=None,
        help=f"database path (default: ${store.ENV_OVERRIDE} or ~/glucose/data/glucose.sqlite)",
    )
    parser.add_argument(
        "--window-days", type=int, default=DEFAULT_WINDOW_DAYS,
        help=f"window width in local days (default: {DEFAULT_WINDOW_DAYS})",
    )
    parser.add_argument(
        "--end-date", default=None,
        help="last local day of the window, YYYY-MM-DD (default: last live reading's day)",
    )
    parser.add_argument(
        "--format", choices=("markdown", "json"), default="markdown",
        help="markdown for a human (default), json for the contract",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Render the report. Exit 0 ok, 2 no usable mirror or bad arguments."""
    args = _parser().parse_args(argv)

    try:
        target = store.resolve_path(args.db)
        if not target.exists():
            raise store.SchemaError(f"no database at {target}; run `make db-init`")
        conn = store.connect(target, create_parents=False)
        try:
            contract = compute_report(
                conn, window_days=args.window_days, end_date=args.end_date
            )
        finally:
            conn.close()
    except (store.SchemaError, ValueError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    if args.format == "markdown":
        sys.stdout.write(render_markdown(contract) + "\n")
        return 0

    _emit(
        {
            "action": "report",
            "database": str(target),
            "code_version": store.CODE_VERSION,
            "report": contract.as_json(),
        }
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
