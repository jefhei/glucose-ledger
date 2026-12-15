"""M4-T6 — postprandial response: 2-h iAUC and peak delta around a logged meal.

BUILD_PLAN M4-T6, PRD F10. A meal is a ``treatments_raw`` row whose ``eventType`` is a meal
event (``Meal Bolus`` or ``Carb Correction``, matched case-insensitively); a ``Note`` or a
``Sensor Start`` is not a meal and produces no row. The helper reads the live series through
``v_live_entries`` only — ``imports_raw`` is a different device's offline export and is never
joined in.

Every definition is fixed here so two runs cannot compute two answers:

* **Baseline window.** The 15 minutes *before* the meal: readings with
  ``meal_ms - 15 min <= date < meal_ms``. A reading exactly at the meal instant is
  postprandial and not baseline. ``baseline_mean`` is the arithmetic mean of the live
  ``sgv`` readings in that window, excluding readings the flag rules kept out (warmup,
  compression), rounded to one decimal. **That rounded mean is the baseline** used for both
  iAUC and peak delta, so a hand check against the printed number reproduces the result.
  At least one non-excluded baseline reading is required (:data:`BASELINE_MISSING`).
* **Response window.** The 2 hours after the meal, closed: readings with
  ``meal_ms <= date <= meal_ms + 120 min``. That is 25 expected five-minute samples (24
  intervals = 120 min). ``window_coverage_pct`` is ``100 * present / 25``, capped at 100,
  rounded to one decimal — presence, not analysis, exactly as in ``metrics_daily``.
  ``window_n`` counts the readings whose values enter the numbers (presence minus excluded).
* **iAUC (mg/dL · min).** Incremental area above the baseline by the trapezoid rule over
  consecutive *analysed* readings inside the response window: each pair contributes
  ``0.5 * (max(a - baseline, 0) + max(b - baseline, 0)) * (b.date - a.date) / 60000``.
  Area below the baseline is ignored (increments are clamped at zero); nothing is
  extrapolated to the window edges before the first or beyond the last present reading.
* **Peak delta (mg/dL).** The largest analysed reading inside the response window minus the
  baseline; the first reading at that maximum is reported as the peak (earliest on a tie).
* **Gaps are gaps.** A pause longer than :data:`metrics.GAP_THRESHOLD_MS` between two
  consecutive live readings that overlaps the evaluation span (baseline start through
  window end), or a first/last response reading more than the same threshold away from the
  meal/window end, sets :data:`GAP_IN_WINDOW` and no metric is emitted: a line drawn across
  the hole would fabricate the response being measured. The same holds for any reading the
  flag rules exclude — excluded readings are left out, never deleted, and never
  interpolated over.
* **The data gate.** The analysis must pass :func:`glucoseledger.gate.evaluate` with
  ``n = window_n`` and the window's own coverage: below 70 % coverage or fewer than 12
  analysed readings, ``insufficient_data`` is true and every numeric field is NULL, with
  the machine-readable reasons in a fixed order (gate reasons first, then
  :data:`BASELINE_MISSING`, then :data:`GAP_IN_WINDOW`).

Rows are ordered by ``(meal date, treatment _id)``, output keys are fixed, and nothing here
reads a clock, a random source or the environment — two runs over the same mirror produce
byte-identical JSON, stamped with :data:`store.CODE_VERSION`.

What is deliberately not here: any judgement about a meal. No "spike", no "good/bad", no
advice, no dosing. iAUC and peak delta are descriptive statistics of a series around a
logged event.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from glucoseledger import gate, metrics, store

if TYPE_CHECKING:  # pragma: no cover - typing only
    from glucoseledger.flags import FlagSet

__all__ = [
    "BASELINE_MISSING",
    "BASELINE_WINDOW_MINUTES",
    "BASELINE_WINDOW_MS",
    "EXPECTED_RESPONSE_READINGS",
    "GAP_IN_WINDOW",
    "MEAL_EVENT_TYPES",
    "RESPONSE_WINDOW_MINUTES",
    "RESPONSE_WINDOW_MS",
    "MealEvent",
    "MealResult",
    "compute",
    "main",
    "render_text",
]

#: The 15-minute pre-meal baseline and the 2-hour post-meal response window, fixed by
#: BUILD_PLAN M4-T6 / PRD F10. Baseline is half-open before the meal; response is closed.
BASELINE_WINDOW_MINUTES = 15
BASELINE_WINDOW_MS = BASELINE_WINDOW_MINUTES * 60 * 1000
RESPONSE_WINDOW_MINUTES = 120
RESPONSE_WINDOW_MS = RESPONSE_WINDOW_MINUTES * 60 * 1000

#: 25 five-minute vertices covering 0..120 min inclusive (24 intervals = 2 hours).
EXPECTED_RESPONSE_READINGS = (
    RESPONSE_WINDOW_MS // (metrics.EXPECTED_CADENCE_MINUTES * 60 * 1000) + 1
)

#: Treatment types that are a logged meal. Matched case-insensitively on trimmed text,
#: because Nightscout is not consistent about capitalisation.
MEAL_EVENT_TYPES = ("meal bolus", "carb correction")

#: Machine-readable refusal reasons beyond the gate's own two.
BASELINE_MISSING = "baseline_missing"
GAP_IN_WINDOW = "gap_in_window"

BASELINE_DEFINITION = (
    "mean of the live sgv readings in the 15 min before the meal, "
    "excluding flagged readings"
)
IAUC_METHOD = (
    "trapezoidal area above baseline over consecutive analysed readings in the "
    "2-h window; increments clamped at zero; no extrapolation"
)

LOCAL_TZ = metrics.LOCAL_TZ
GAP_THRESHOLD_MS = metrics.GAP_THRESHOLD_MS


@dataclass(frozen=True)
class MealEvent:
    """One logged meal treatment: identity, instant, label fields."""

    treatment_id: str
    date: int
    event_type: str
    carbs: float | None
    notes: str


@dataclass(frozen=True)
class MealResult:
    """One meal's postprandial row. ``insufficient_data`` means every number is NULL."""

    treatment_id: str
    event_type: str
    meal_utc_ms: int
    meal_local: str
    carbs: float | None
    notes: str
    baseline_n: int
    window_present: int
    window_n: int
    window_coverage_pct: float
    insufficient_data: bool
    reasons: tuple[str, ...] = ()
    baseline_mean: float | None = None
    iauc_mgdl_min: float | None = None
    peak_delta: float | None = None
    peak_sgv: int | None = None
    peak_utc_ms: int | None = None
    peak_local: str | None = None
    #: Resolved when a row is built, not frozen at import, so a row and the CLI payload
    #: that carries it can never quote two different code versions.
    code_version: str = field(default_factory=lambda: store.CODE_VERSION)

    def as_json(self) -> dict[str, Any]:
        return {
            "treatment_id": self.treatment_id,
            "event_type": self.event_type,
            "meal_utc_ms": self.meal_utc_ms,
            "meal_local": self.meal_local,
            "carbs": self.carbs,
            "notes": self.notes,
            "baseline_n": self.baseline_n,
            "baseline_mean": self.baseline_mean,
            "window_present": self.window_present,
            "window_n": self.window_n,
            "window_coverage_pct": self.window_coverage_pct,
            "insufficient_data": self.insufficient_data,
            "reasons": list(self.reasons),
            "iauc_mgdl_min": self.iauc_mgdl_min,
            "peak_delta": self.peak_delta,
            "peak_sgv": self.peak_sgv,
            "peak_utc_ms": self.peak_utc_ms,
            "peak_local": self.peak_local,
            "code_version": self.code_version,
        }


# --- reading the mirror -------------------------------------------------------------


def _local_stamp(ms: int) -> str:
    """``YYYY-MM-DDTHH:MM`` in ``America/Chicago``, explicitly — never the host zone."""
    return datetime.fromtimestamp(ms / 1000, tz=LOCAL_TZ).strftime("%Y-%m-%dT%H:%M")


def _readings(conn: sqlite3.Connection) -> list[metrics.Reading]:
    """The live ``sgv`` series, oldest first, ties broken by ``_id``."""
    rows = conn.execute(
        "SELECT _id, date, sgv FROM v_live_entries "
        "WHERE type = 'sgv' AND sgv IS NOT NULL ORDER BY date, _id"
    )
    return [metrics.Reading(str(row[0]), int(row[1]), int(row[2])) for row in rows]


def _meals(conn: sqlite3.Connection) -> list[MealEvent]:
    """Every meal treatment, oldest first, ties broken by ``_id``."""
    placeholders = ", ".join("?" for _ in MEAL_EVENT_TYPES)
    rows = conn.execute(
        f"SELECT _id, date, eventType, carbs, notes FROM treatments_raw "
        f"WHERE lower(trim(eventType)) IN ({placeholders}) ORDER BY date, _id",
        MEAL_EVENT_TYPES,
    )
    return [
        MealEvent(
            treatment_id=str(row[0]),
            date=int(row[1]),
            event_type=str(row[2] or ""),
            carbs=None if row[3] is None else float(row[3]),
            notes=str(row[4] or ""),
        )
        for row in rows
    ]


# --- pure calculation ---------------------------------------------------------------


def _gap_in_window(readings: Sequence[metrics.Reading], meal: MealEvent) -> bool:
    """Is there a pause longer than the gap threshold touching the evaluation span?

    Span is ``[meal - 15 min, meal + 120 min]``. A pair of consecutive live readings whose
    open interval overlaps the span is a hole inside (or across the edge of) what would be
    integrated; so is a response window whose first or last present reading is more than
    the threshold from the meal instant / window end. Either means a trapezoid would draw
    a line across missing time.
    """
    span_start = meal.date - BASELINE_WINDOW_MS
    span_end = meal.date + RESPONSE_WINDOW_MS

    for earlier, later in zip(readings, readings[1:], strict=False):
        if later.date - earlier.date <= GAP_THRESHOLD_MS:
            continue
        if later.date > span_start and earlier.date < span_end:
            return True

    window = [r for r in readings if meal.date <= r.date <= span_end]
    if window:
        if window[0].date - meal.date > GAP_THRESHOLD_MS:
            return True
        if span_end - window[-1].date > GAP_THRESHOLD_MS:
            return True
    return False


def evaluate(
    readings: Sequence[metrics.Reading],
    meal: MealEvent,
    *,
    excluded: frozenset[str] = frozenset(),
) -> MealResult:
    """One meal's postprandial row from the live series (pure; no database, no clock)."""
    span_start = meal.date - BASELINE_WINDOW_MS
    span_end = meal.date + RESPONSE_WINDOW_MS

    baseline = [r for r in readings if span_start <= r.date < meal.date]
    window = [r for r in readings if meal.date <= r.date <= span_end]
    analysed_baseline = [r for r in baseline if r.entry_id not in excluded]
    analysed_window = [r for r in window if r.entry_id not in excluded]

    present = len(window)
    coverage_pct = min(
        100.0, round(100.0 * present / EXPECTED_RESPONSE_READINGS, 1)
    )
    decision = gate.evaluate(n=len(analysed_window), coverage_pct=coverage_pct)

    reasons = list(decision.reasons)
    if not analysed_baseline:
        reasons.append(BASELINE_MISSING)
    if _gap_in_window(readings, meal):
        reasons.append(GAP_IN_WINDOW)

    base: dict[str, Any] = {
        "treatment_id": meal.treatment_id,
        "event_type": meal.event_type,
        "meal_utc_ms": meal.date,
        "meal_local": _local_stamp(meal.date),
        "carbs": meal.carbs,
        "notes": meal.notes,
        "baseline_n": len(analysed_baseline),
        "window_present": present,
        "window_n": len(analysed_window),
        "window_coverage_pct": coverage_pct,
    }

    if reasons:
        return MealResult(
            **base,
            insufficient_data=True,
            reasons=tuple(reasons),
        )

    baseline_mean = round(
        math.fsum(r.sgv for r in analysed_baseline) / len(analysed_baseline), 1
    )

    iauc = 0.0
    for first, second in zip(analysed_window, analysed_window[1:], strict=False):
        minutes = (second.date - first.date) / 60_000.0
        iauc += (
            0.5
            * (max(first.sgv - baseline_mean, 0.0) + max(second.sgv - baseline_mean, 0.0))
            * minutes
        )

    peak = analysed_window[0]
    for reading in analysed_window[1:]:
        if reading.sgv > peak.sgv:
            peak = reading

    return MealResult(
        **base,
        insufficient_data=False,
        reasons=(),
        baseline_mean=baseline_mean,
        iauc_mgdl_min=round(iauc, 1),
        peak_delta=round(peak.sgv - baseline_mean, 1),
        peak_sgv=peak.sgv,
        peak_utc_ms=peak.date,
        peak_local=_local_stamp(peak.date),
    )


def compute(
    conn: sqlite3.Connection, *, flag_set: FlagSet | None = None
) -> tuple[MealResult, ...]:
    """Every meal's postprandial row, in (meal time, treatment id) order. Writes nothing.

    ``flag_set`` lets a caller that already computed the flags pass them in; otherwise the
    rules are computed here from the raw layer. Either way the exclusion set comes from
    the same M4-T2 rules, never from a stale ``quality_flags`` table.
    """
    from glucoseledger import flags as quality

    store.require_schema(conn)
    meals = _meals(conn)
    if not meals:
        return ()
    if flag_set is None:
        flag_set = quality.compute(conn)
    readings = _readings(conn)
    excluded = flag_set.excluded
    return tuple(evaluate(readings, meal, excluded=excluded) for meal in meals)


# --- rendering ----------------------------------------------------------------------


def render_text(rows: Sequence[MealResult]) -> str:
    """Plain text, one meal per block. Descriptive only: no rating, no advice."""
    if not rows:
        return "postprandial: no meal treatments in the mirror, so no meals to describe"

    lines = [
        f"postprandial — {len(rows)} meal(s); baseline = {BASELINE_DEFINITION}; "
        f"response window {RESPONSE_WINDOW_MINUTES} min "
        f"({EXPECTED_RESPONSE_READINGS} expected readings)",
    ]
    for row in rows:
        head = (
            f"{row.meal_local}  {row.event_type}  carbs="
            f"{'none' if row.carbs is None else f'{row.carbs:g} g'}  "
            f"id={row.treatment_id}"
        )
        if row.insufficient_data:
            reasons = ", ".join(row.reasons)
            lines.append(
                f"{head}  baseline_n={row.baseline_n}  window present={row.window_present} "
                f"n={row.window_n}  coverage={row.window_coverage_pct:.1f}%  "
                f"insufficient_data: no metric emitted ({reasons})"
            )
            continue
        lines.append(
            f"{head}  baseline={row.baseline_mean:.1f} (n={row.baseline_n})  "
            f"window n={row.window_n} present={row.window_present} "
            f"coverage={row.window_coverage_pct:.1f}%  "
            f"iAUC={row.iauc_mgdl_min:.1f} mg/dL*min  "
            f"peak delta={row.peak_delta:+.1f} mg/dL (peak {row.peak_sgv} at {row.peak_local})"
        )
    return "\n".join(lines)


# --- CLI ----------------------------------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m glucoseledger.postprandial",
        description="Postprandial 2-h iAUC and peak delta around each logged meal.",
    )
    parser.add_argument(
        "--db", default=None,
        help=f"database path (default: ${store.ENV_OVERRIDE} or ~/glucose/data/glucose.sqlite)",
    )
    parser.add_argument(
        "--format", choices=("json", "text"), default="json",
        help="json for a machine (default), text for a terminal",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Compute the postprandial rows. Exit 0 ok, 2 no usable mirror."""
    args = _parser().parse_args(argv)

    try:
        target = store.resolve_path(args.db)
        if not target.exists():
            raise store.SchemaError(f"no database at {target}; run `make db-init`")
        conn = store.connect(target, create_parents=False)
        try:
            rows = compute(conn)
        finally:
            conn.close()
    except store.SchemaError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    if args.format == "text":
        sys.stdout.write(render_text(rows) + "\n")
        return 0

    _emit(
        {
            "action": "postprandial",
            "database": str(target),
            "code_version": store.CODE_VERSION,
            "baseline": {
                "window_minutes": BASELINE_WINDOW_MINUTES,
                "definition": BASELINE_DEFINITION,
            },
            "response": {
                "window_minutes": RESPONSE_WINDOW_MINUTES,
                "expected_readings": EXPECTED_RESPONSE_READINGS,
                "cadence_minutes": metrics.EXPECTED_CADENCE_MINUTES,
                "iauc_method": IAUC_METHOD,
            },
            "min_n": gate.MIN_N,
            "min_coverage_pct": gate.MIN_COVERAGE_PCT,
            "gap_threshold_minutes": GAP_THRESHOLD_MS // 60_000,
            "meal_event_types": list(MEAL_EVENT_TYPES),
            "meals": [row.as_json() for row in rows],
        }
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
