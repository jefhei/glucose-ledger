"""M4-T1 — ``metrics_daily``: one row per local day, computed from the live series only.

BUILD_PLAN M4-T1, PRD F6 and §Data Contracts. This module is the first place the mirror
produces a *number* rather than a copy, so every rule about what a number is allowed to
mean is stated here rather than left to a reader's assumptions.

Definitions, fixed so two days cannot be computed two ways:

* **The series.** Readings of ``type = 'sgv'`` with a non-NULL ``sgv``, read through
  ``v_live_entries`` — the mirror's only live read path. ``imports_raw`` is a different
  device's offline export and is never joined in (PRD: an offline CSV must not be able to
  inflate coverage or time-in-range). A test imports a full CSV day over a live hole and
  asserts the hole survives.
* **The day** is ``America/Chicago`` local, named explicitly and never the host default
  (PRD §Closed-World Invariants). Every boundary — including the DST changes — comes from
  ``zoneinfo``, not from arithmetic on offsets.
* **``n``** is the number of readings whose *values* enter the statistics. It is not
  ``count(*)`` of the table: meter rows (``mbg``) and calibration rows (``cal``) are not
  sensor readings and do not belong in a time-in-range denominator, and readings inside a
  warmup window or a compression-suspect episode are left out by
  :mod:`glucoseledger.flags` (M4-T2) — an artefactual low is not a measurement of the day.
* **``n_excluded``** is the number of readings *present* on the day that the flag rules kept
  out of ``n``. ``n + n_excluded`` is the day's presence count, which is what coverage is
  computed from, so a reader can reconcile the two without trusting a comment.
* **``coverage_pct``** is ``100 * present / 288``, 288 being a 5-minute day. Presence, not
  analysis: a reading that exists is coverage whatever its value, so a warmup or a
  compression dip cannot lower the coverage number, and a hole cannot be hidden by one. It
  is capped at 100: two uploads carrying the same instant under different ``_id``s are still
  one moment of data, and a coverage above 100 % would be a claim the day cannot support.
* **``gap_count``** counts pauses longer than :data:`GAP_THRESHOLD_MS` in the *whole* series
  that begin on that local day — the day of the last reading before the hole. A hole is
  measured between the two readings that bracket it; nothing is interpolated, forward-filled
  or zero-filled to close it, and the missing readings are simply absent from ``n``.
* **TIR / TBR / TAR** are percentages of ``n``: in range is 70–180 mg/dL inclusive, below is
  ``< 70``, above is ``> 180``. Each is rounded independently, so the three may sum to 99.9
  or 100.1; the printed numbers are the honest ones, not a forced 100.
* **``mean``** is the arithmetic mean in mg/dL, one decimal.
* **``cv_pct``** is the sample standard deviation over the mean, ``100 * sd / mean``. Sample
  (``n-1``) rather than population, so a hand check against a spreadsheet's ``STDEV`` agrees.
* **``gmi_pct``** is the published transform of the mean, ``3.31 + 0.02392 * mean`` (GMI,
  Bergenstal et al. 2018). It is a deterministic function of the readings in this day — a
  descriptive statistic, not a lab measurement and not an estimate of an A1c.
* **The data gate.** Below ``coverage_pct < 70`` or ``n < :data:`MIN_N``` no metric is
  emitted at all: the row carries ``insufficient_data = 1``, ``n`` and ``coverage_pct``, and
  NULL for every metric column. The decision — including *which* half failed, reported as
  ``coverage_below_min`` / ``n_below_min`` — comes from :mod:`glucoseledger.gate` (M4-T3),
  the one function that may answer it, and the refusal is also a CHECK constraint in the
  schema (migration v3), so a later caller cannot decide otherwise.

What is deliberately *not* here: any judgement. The exclusion set says which readings
do not enter a statistic; it never says a reading was wrong, never deletes one, and never
turns a flag into a rating. :mod:`glucoseledger.flags` owns the four rules (warmup, gap,
compression-suspect, sensor-change) and this module consumes its exclusion set — computed in
memory from the raw layer on every run, never read back from the flags table, so a stale
table cannot silently change a number. A gap excludes nothing because the missing readings
already do not exist; a seam excludes nothing because both sides are honest measurements of
different sensors.

Days with no readings at all inside the series are still emitted, with ``n = 0`` and
``insufficient_data = 1``: a dark day between two live ones is the most important thing the
coverage column can say, and skipping it would hide it.

Nothing here reads a clock, a random source or the environment. Rows are ordered by local
date, the arithmetic is over a fixed list of ints, and the output is a fixed-key dict, so
rebuilding twice over the same mirror produces the same rows and byte-identical JSON. The
code version is stamped on every row (PRD: "the code version stamped in the output").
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
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from glucoseledger import gate, store

if TYPE_CHECKING:  # pragma: no cover - typing only
    from glucoseledger.flags import FlagSet

__all__ = [
    "DAILY_COLUMNS",
    "EXPECTED_CADENCE_MINUTES",
    "EXPECTED_READINGS_PER_DAY",
    "GAP_THRESHOLD_MS",
    "LOCAL_TZ",
    "LOCAL_TZ_NAME",
    "MIN_N",
    "DailyMetrics",
    "Reading",
    "compute_daily",
    "main",
    "rebuild_daily",
    "render_text",
    "summarise",
    "write_daily",
]

#: Local rendering is pinned here. PRD: never the system default zone.
#: Also imported by :mod:`glucoseledger.cli`, so ``status`` and the metrics cannot disagree
#: about which zone a "day" is measured in.
LOCAL_TZ_NAME = "America/Chicago"
LOCAL_TZ = ZoneInfo(LOCAL_TZ_NAME)

#: The sensor's nominal cadence, and the denominator of the coverage percentage.
EXPECTED_CADENCE_MINUTES = 5
EXPECTED_READINGS_PER_DAY = 24 * 60 // EXPECTED_CADENCE_MINUTES  # 288

#: A pause longer than this is a gap, not a slow upload. Strictly greater than: a reading
#: exactly 30 minutes after the previous one is late, not missing.
GAP_THRESHOLD_MS = 30 * 60 * 1000

#: The ``min_n`` half of the data gate: one hour of readings at a 5-minute cadence. Below it
#: a mean and a CV describe a handful of minutes wearing a day's date, and the schema refuses
#: the row that would claim otherwise. Defined in :mod:`glucoseledger.store` (the DDL formats
#: it) and re-exported here for the callers that already read it from this module.
MIN_N = gate.MIN_N

#: mg/dL thresholds of PRD F6. In range is inclusive on both ends.
RANGE_LOW = 70
RANGE_HIGH = 180

#: GMI coefficients (Bergenstal et al., 2018). Named here so the formula is auditable.
GMI_INTERCEPT = 3.31
GMI_SLOPE = 0.02392

#: Column order for the INSERT, matching the DDL in :mod:`glucoseledger.store`.
DAILY_COLUMNS = (
    "date_local",
    "n",
    "n_excluded",
    "coverage_pct",
    "gap_count",
    "mean",
    "tir_pct",
    "below_pct",
    "above_pct",
    "cv_pct",
    "gmi_pct",
    "insufficient_data",
    "code_version",
)

_INSERT_SQL = (
    f"INSERT INTO metrics_daily ({', '.join(DAILY_COLUMNS)}) "
    f"VALUES ({', '.join(':' + column for column in DAILY_COLUMNS)})"
)


@dataclass(frozen=True)
class Reading:
    """One live sensor reading: its ``_id``, epoch ms UTC, mg/dL as delivered."""

    entry_id: str
    date: int
    sgv: int


@dataclass(frozen=True)
class DailyMetrics:
    """One local day's row. ``insufficient_data`` means every metric column is NULL."""

    date_local: str
    n: int
    coverage_pct: float
    gap_count: int
    n_excluded: int = 0
    mean: float | None = None
    tir_pct: float | None = None
    below_pct: float | None = None
    above_pct: float | None = None
    cv_pct: float | None = None
    gmi_pct: float | None = None
    insufficient_data: bool = False
    #: Resolved when a row is built, not frozen at import, so a row and the CLI payload
    #: that carries it can never quote two different code versions.
    code_version: str = field(default_factory=lambda: store.CODE_VERSION)

    @property
    def gate_decision(self) -> gate.GateDecision:
        """The M4-T3 decision behind ``insufficient_data``, from this row's own counts.

        Recomputed rather than stored: the gate is a pure function of ``(n, coverage_pct)``,
        so the row cannot carry a stale reason, and the thresholds are recorded next to the
        observation in the JSON instead of being left to a comment.
        """
        return gate.evaluate(n=self.n, coverage_pct=self.coverage_pct)

    def as_json(self) -> dict[str, Any]:
        return {
            "date_local": self.date_local,
            "n": self.n,
            "n_excluded": self.n_excluded,
            "coverage_pct": self.coverage_pct,
            "gap_count": self.gap_count,
            "mean": self.mean,
            "tir_pct": self.tir_pct,
            "below_pct": self.below_pct,
            "above_pct": self.above_pct,
            "cv_pct": self.cv_pct,
            "gmi_pct": self.gmi_pct,
            "insufficient_data": self.insufficient_data,
            "insufficient_reasons": list(self.gate_decision.reasons),
            "code_version": self.code_version,
        }

    def params(self) -> dict[str, Any]:
        """The row as SQLite parameters, with the boolean as the schema's integer."""
        row = self.as_json() | {"insufficient_data": int(self.insufficient_data)}
        return {column: row[column] for column in DAILY_COLUMNS}


# --- reading the live series --------------------------------------------------------


def _readings(conn: sqlite3.Connection) -> list[Reading]:
    """The live ``sgv`` series, oldest first.

    ``v_live_entries`` is the mirror's only live read path, and ``imports_raw`` is not in
    it. Ties on ``date`` are broken by ``_id`` so the order — and therefore the gap list —
    does not depend on SQLite's row order.
    """
    rows = conn.execute(
        "SELECT _id, date, sgv FROM v_live_entries "
        "WHERE type = 'sgv' AND sgv IS NOT NULL ORDER BY date, _id"
    )
    return [Reading(str(row[0]), int(row[1]), int(row[2])) for row in rows]


def _local_date(ms: int) -> Date:
    """The ``America/Chicago`` calendar date of an epoch-ms instant."""
    return datetime.fromtimestamp(ms / 1000, tz=LOCAL_TZ).date()


def _gap_starts(readings: Sequence[Reading]) -> dict[Date, int]:
    """Count gaps per day, attributed to the day of the last reading before the hole."""
    counts: dict[Date, int] = {}
    for earlier, later in zip(readings, readings[1:], strict=False):
        if later.date - earlier.date <= GAP_THRESHOLD_MS:
            continue
        day = _local_date(earlier.date)
        counts[day] = counts.get(day, 0) + 1
    return counts


def _bucket(readings: Sequence[Reading]) -> dict[Date, list[Reading]]:
    buckets: dict[Date, list[Reading]] = {}
    for reading in readings:
        buckets.setdefault(_local_date(reading.date), []).append(reading)
    return buckets


def _percent(part: int | float, whole: int | float) -> float:
    return round(100.0 * part / whole, 1)


def summarise(
    *,
    date_local: str,
    values: Sequence[int],
    present: int,
    gap_count: int,
) -> DailyMetrics:
    """One local day's row from an explicit value list — the module's one formula.

    ``values`` are the readings whose values enter the statistics; ``present`` is how many
    readings exist on the day (presence drives coverage, so a flagged reading still counts
    there). Both live metrics (:func:`compute_daily`) and the import-scoped view
    (:mod:`glucoseledger.importmetrics`, M6-T2) call this, so the two can never define a
    mean, a TIR or the gate two different ways while staying separate series.

    The data gate is asked exactly once, with the rounded coverage that will be printed.
    """
    n = len(values)
    n_excluded = present - n
    coverage_pct = round(min(100.0, _percent(present, EXPECTED_READINGS_PER_DAY)), 1)

    if gate.evaluate(n=n, coverage_pct=coverage_pct).insufficient_data:
        return DailyMetrics(
            date_local=date_local,
            n=n,
            coverage_pct=coverage_pct,
            gap_count=gap_count,
            n_excluded=n_excluded,
            insufficient_data=True,
        )

    mean = math.fsum(values) / n
    below = sum(1 for value in values if value < RANGE_LOW)
    above = sum(1 for value in values if value > RANGE_HIGH)
    in_range = n - below - above

    return DailyMetrics(
        date_local=date_local,
        n=n,
        coverage_pct=coverage_pct,
        gap_count=gap_count,
        n_excluded=n_excluded,
        mean=round(mean, 1),
        tir_pct=_percent(in_range, n),
        below_pct=_percent(below, n),
        above_pct=_percent(above, n),
        cv_pct=round(100.0 * statistics.stdev(values) / mean, 1),
        gmi_pct=round(GMI_INTERCEPT + GMI_SLOPE * mean, 1),
        insufficient_data=False,
    )


def _metrics_for(
    day: Date,
    readings: Sequence[Reading],
    *,
    gap_count: int,
    excluded: frozenset[str],
) -> DailyMetrics:
    """One day's numbers, or the explicit absence of them when the gate says no.

    ``readings`` is every live reading present on the day; ``excluded`` is the flag rules'
    exclusion set. Presence drives coverage, the analysed set drives the statistics, and the
    difference is written down as ``n_excluded`` rather than left for a reader to guess.
    """
    present = len(readings)
    values = [reading.sgv for reading in readings if reading.entry_id not in excluded]
    return summarise(
        date_local=day.isoformat(),
        values=values,
        present=present,
        gap_count=gap_count,
    )


def compute_daily(
    conn: sqlite3.Connection, *, flag_set: FlagSet | None = None
) -> tuple[DailyMetrics, ...]:
    """Every local day from the first reading to the last, in date order.

    Reads the mirror and returns rows; writes nothing. An empty series yields no rows — a
    database with no data has no days to describe, which is different from a day that exists
    and is dark.

    ``flag_set`` lets a caller that has already computed the flags hand them in; otherwise the
    rules are evaluated here, from the raw layer. Either way they are *computed*, never read
    back from ``quality_flags``: a stale table must not be able to change a number.
    """
    from glucoseledger import flags as quality  # imported here: flags imports this module

    store.require_schema(conn)
    readings = _readings(conn)
    if not readings:
        return ()
    if flag_set is None:
        flag_set = quality.compute(conn)

    buckets = _bucket(readings)
    gaps = _gap_starts(readings)
    first = min(buckets)
    last = max(buckets)

    days: list[DailyMetrics] = []
    offset = 0
    while True:
        day = first + timedelta(days=offset)
        days.append(
            _metrics_for(
                day,
                buckets.get(day, ()),
                gap_count=gaps.get(day, 0),
                excluded=flag_set.excluded,
            )
        )
        if day >= last:
            break
        offset += 1
    return tuple(days)


def write_daily(conn: sqlite3.Connection, rows: Sequence[DailyMetrics]) -> int:
    """Replace ``metrics_daily`` with ``rows`` in one transaction; return the count.

    The table is derived, so a rebuild is a DELETE and an INSERT inside the same
    ``BEGIN IMMEDIATE``: a half-written day cannot survive a crash between them, and the
    schema's CHECK refuses any row that claims a number the gate does not allow.
    """
    store.require_schema(conn)
    if conn.in_transaction:
        raise RuntimeError("a transaction is already open; the writer owns its own boundary")

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM metrics_daily")
        conn.executemany(_INSERT_SQL, [row.params() for row in rows])
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return len(rows)


def rebuild_daily(conn: sqlite3.Connection) -> tuple[DailyMetrics, ...]:
    """Compute the whole series and store it: the pipeline's one metrics step.

    Also rebuilds ``quality_flags`` from the same flag computation, so the two derived tables
    are written together and cannot disagree about which readings were left out.
    """
    from glucoseledger import flags as quality

    flag_set = quality.compute(conn)
    rows = compute_daily(conn, flag_set=flag_set)
    write_daily(conn, rows)
    quality.write(conn, flag_set.flags)
    return rows


# --- rendering ------------------------------------------------------------------------


def render_text(rows: Sequence[DailyMetrics]) -> str:
    """The rows as plain text, one line per day. Descriptive only: no rating, no advice."""
    if not rows:
        return "metrics_daily: no readings in the mirror, so no days to describe"

    lines = [
        f"metrics_daily — {len(rows)} day(s), coverage of {EXPECTED_READINGS_PER_DAY} "
        f"readings/day, gaps > {GAP_THRESHOLD_MS // 60_000} min",
    ]
    for row in rows:
        header = (
            f"{row.date_local}  n={row.n:<4d} coverage={row.coverage_pct:5.1f}%  "
            f"gaps={row.gap_count}"
        )
        if row.n_excluded:
            header += f"  excluded={row.n_excluded}"
        if row.insufficient_data:
            reasons = row.gate_decision.explain()
            suffix = f" ({reasons})" if reasons else ""
            lines.append(f"{header}  insufficient_data: no metric emitted{suffix}")
            continue
        lines.append(
            f"{header}  mean={row.mean:.1f} mg/dL  TIR={row.tir_pct:.1f}%  "
            f"below={row.below_pct:.1f}%  above={row.above_pct:.1f}%  "
            f"CV={row.cv_pct:.1f}%  GMI={row.gmi_pct:.1f}%"
        )
    return "\n".join(lines)


# --- CLI ------------------------------------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m glucoseledger.metrics",
        description="Rebuild metrics_daily from the mirror's live series.",
    )
    parser.add_argument(
        "--db", default=None,
        help=f"database path (default: ${store.ENV_OVERRIDE} or ~/glucose/data/glucose.sqlite)",
    )
    parser.add_argument(
        "--write", action="store_true",
        help="store metrics_daily and quality_flags (default: compute and print only)",
    )
    parser.add_argument(
        "--format", choices=("json", "text"), default="json",
        help="json for a machine (default), text for a terminal",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Compute (and optionally store) the daily metrics. Exit 0 ok, 2 no usable mirror."""
    args = _parser().parse_args(argv)

    try:
        target = store.resolve_path(args.db)
        if not target.exists():
            raise store.SchemaError(f"no database at {target}; run `make db-init`")
        conn = store.connect(target, create_parents=False)
        try:
            if args.write:
                rows = rebuild_daily(conn)
                flags_written = int(
                    conn.execute("SELECT count(*) FROM quality_flags").fetchone()[0]
                )
            else:
                rows = compute_daily(conn)
                flags_written = 0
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
            "action": "metrics",
            "database": str(target),
            "code_version": store.CODE_VERSION,
            "written": len(rows) if args.write else 0,
            "flags_written": flags_written,
            "days": [row.as_json() for row in rows],
        }
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
