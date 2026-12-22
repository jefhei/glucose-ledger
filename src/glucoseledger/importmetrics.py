"""M6-T2 — the import-scoped metrics view: the live definitions, on imported rows alone.

BUILD_PLAN M6-T2. :mod:`glucoseledger.normalise` (M6-T1) put ``imports_raw`` into the
mirror's entry vocabulary; this module computes the day's numbers over that projected series
and nothing else. It is a *view* in the logical sense — computed from the raw table on every
call, stored nowhere, and defined so the two scopes cannot meet:

* **Live data is not in this module's world.** The only rows it reads come from
  ``normalise`` (which reads ``imports_raw`` alone). No live table is named in this module's
  code (a test parses its string literals the way the M3-T5 and M6-T1 tests do), no SQL is
  issued here at all, and a mirror with live entries only produces an empty view. The
  mirror's schema deliberately has no SQL view over ``imports_raw`` — the existing store test
  asserts no view in the schema can name it — so "view" here is a computed projection, not a
  ``CREATE VIEW``.
* **The converse also holds.** The import view is byte-identical whether the live series is
  empty, a 6-hour hole, or a full day; importing a CSV cannot change a live metric and live
  data cannot change these numbers. The two series are reported side by side, never summed.
* **One file is one series, and files are never pooled.** ``normalise_all`` yields one
  series per ``source_file``; this module emits one series per file and never unions two
  files. Two exports covering the same day — even from two devices — are two series, each
  computed from its own readings. Pooling them would double-count overlapping instants and
  let one export raise another's coverage; the trap fixture (a full CSV day over a live
  6-hour hole) is handled the same way: it closes nothing.
* **The definitions are the live module's own.** :func:`glucoseledger.metrics.summarise` is
  called for every day, so mean, TIR/TBR/TAR (70–180 inclusive), sample CV%, GMI, coverage
  (presence / 288) and the data gate (``coverage_pct < 70`` or ``n < 12`` →
  ``insufficient_data``, every metric NULL) are the same formulas, not a parallel copy. The
  tag on every row is ``source = "import"``; the exporter stays visible in ``exporter`` and
  ``device`` (``import:lingo`` / ``import:clarity``).
* **No live flag rule is applied here.** The flag layer is defined over the live series and
  its treatment log; an import has no treatments to date a warmup or a sensor seam. Every
  present reading therefore enters ``n`` (``n_excluded = 0``), and a blank glucose cell is
  simply absent: it is counted in ``unvalued``, never zero-filled or interpolated. A pause
  longer than :data:`glucoseledger.metrics.GAP_THRESHOLD_MS` is counted as a gap on the day
  of the last reading before the hole, attributed exactly as the live series does it.
* **A day exists because the file covers it.** Every local day from the file's first valued
  reading to its last is emitted, including a dark day between two covered ones (``n = 0``,
  ``coverage_pct = 0.0``, ``insufficient_data`` true). A day under the gate is described —
  counts, coverage, the reasons — and carries no number.
* **Deterministic.** No clock, no random source, no environment; series ordered by
  ``source_file``, entries already ordered by ``(date, _id)``, days ascending, fixed keys and
  sorted serialisation, code version stamped in the payload. Two runs over the same mirror
  produce identical bytes.

Descriptive only: numbers and counts, no rating, no advice, no dosing.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date as Date
from datetime import datetime, timedelta
from typing import Any

from glucoseledger import metrics, normalise, store

__all__ = [
    "GAP_THRESHOLD_MS",
    "IMPORT_SOURCE",
    "LOCAL_TZ",
    "LOCAL_TZ_NAME",
    "ImportDayRow",
    "ImportSeriesMetrics",
    "compute",
    "compute_series",
    "main",
    "render_text",
]

LOCAL_TZ_NAME = metrics.LOCAL_TZ_NAME
LOCAL_TZ = metrics.LOCAL_TZ
GAP_THRESHOLD_MS = metrics.GAP_THRESHOLD_MS

#: The tag every row of this view carries. The exporter lives in ``exporter``/``device``.
IMPORT_SOURCE = normalise.IMPORT_SOURCE


@dataclass(frozen=True)
class ImportDayRow:
    """One local day of one imported file: the shared summary plus its import provenance."""

    source_file: str
    exporter: str
    device: str
    day: metrics.DailyMetrics

    @property
    def date_local(self) -> str:
        return self.day.date_local

    @property
    def n(self) -> int:
        return self.day.n

    @property
    def n_excluded(self) -> int:
        return self.day.n_excluded

    @property
    def coverage_pct(self) -> float:
        return self.day.coverage_pct

    @property
    def gap_count(self) -> int:
        return self.day.gap_count

    @property
    def mean(self) -> float | None:
        return self.day.mean

    @property
    def tir_pct(self) -> float | None:
        return self.day.tir_pct

    @property
    def below_pct(self) -> float | None:
        return self.day.below_pct

    @property
    def above_pct(self) -> float | None:
        return self.day.above_pct

    @property
    def cv_pct(self) -> float | None:
        return self.day.cv_pct

    @property
    def gmi_pct(self) -> float | None:
        return self.day.gmi_pct

    @property
    def insufficient_data(self) -> bool:
        return self.day.insufficient_data

    @property
    def gate_decision(self):
        return self.day.gate_decision

    def as_json(self) -> dict[str, Any]:
        summary = self.day.as_json()
        return {
            "source": IMPORT_SOURCE,
            "source_file": self.source_file,
            "exporter": self.exporter,
            "device": self.device,
            "date_local": summary["date_local"],
            "n": summary["n"],
            "n_excluded": summary["n_excluded"],
            "coverage_pct": summary["coverage_pct"],
            "gap_count": summary["gap_count"],
            "mean": summary["mean"],
            "tir_pct": summary["tir_pct"],
            "below_pct": summary["below_pct"],
            "above_pct": summary["above_pct"],
            "cv_pct": summary["cv_pct"],
            "gmi_pct": summary["gmi_pct"],
            "insufficient_data": summary["insufficient_data"],
            "insufficient_reasons": summary["insufficient_reasons"],
            "code_version": summary["code_version"],
        }


@dataclass(frozen=True)
class ImportSeriesMetrics:
    """One imported file's readings and its per-day rows. Never pooled with another file."""

    source_file: str
    exporter: str
    device: str
    rows_read: int
    readings: int
    unvalued: int
    first_ts_utc_ms: int | None
    last_ts_utc_ms: int | None
    days: tuple[ImportDayRow, ...]
    code_version: str = field(default_factory=lambda: store.CODE_VERSION)

    def as_json(self) -> dict[str, Any]:
        return {
            "source": IMPORT_SOURCE,
            "source_file": self.source_file,
            "exporter": self.exporter,
            "device": self.device,
            "rows_read": self.rows_read,
            "readings": self.readings,
            "unvalued": self.unvalued,
            "first_ts_utc_ms": self.first_ts_utc_ms,
            "last_ts_utc_ms": self.last_ts_utc_ms,
            "days": [row.as_json() for row in self.days],
            "code_version": self.code_version,
        }

    def to_json(self) -> str:
        """Fixed keys, sorted — identical input gives identical bytes."""
        return json.dumps(self.as_json(), indent=2, sort_keys=True)


# --- computing -------------------------------------------------------------------------


def _local_date(ms: int) -> Date:
    """The ``America/Chicago`` calendar date of an epoch-ms instant."""
    return datetime.fromtimestamp(ms / 1000, tz=LOCAL_TZ).date()


def _gap_starts(entries: Sequence[normalise.NormalisedEntry]) -> dict[Date, int]:
    """Gaps per day, attributed to the day of the last reading before the hole.

    The same rule as :mod:`glucoseledger.metrics`: strictly greater than
    ``GAP_THRESHOLD_MS`` between consecutive readings of *this* file. Nothing is
    interpolated; the missing readings simply are not present.
    """
    counts: dict[Date, int] = {}
    for earlier, later in zip(entries, entries[1:], strict=False):
        if later.date - earlier.date <= GAP_THRESHOLD_MS:
            continue
        day = _local_date(earlier.date)
        counts[day] = counts.get(day, 0) + 1
    return counts


def _buckets(
    entries: Sequence[normalise.NormalisedEntry],
) -> dict[Date, list[normalise.NormalisedEntry]]:
    buckets: dict[Date, list[normalise.NormalisedEntry]] = {}
    for entry in entries:
        buckets.setdefault(_local_date(entry.date), []).append(entry)
    return buckets


def compute_series(series: normalise.NormalisedSeries) -> ImportSeriesMetrics:
    """The import-scoped daily view of one normalised file. Pure: no clock, no database."""
    device = f"{IMPORT_SOURCE}:{series.source}"
    entries = series.entries

    if not entries:
        return ImportSeriesMetrics(
            source_file=series.source_file,
            exporter=series.source,
            device=device,
            rows_read=series.rows_read,
            readings=0,
            unvalued=series.unvalued,
            first_ts_utc_ms=None,
            last_ts_utc_ms=None,
            days=(),
        )

    buckets = _buckets(entries)
    gaps = _gap_starts(entries)
    first = min(buckets)
    last = max(buckets)

    days: list[ImportDayRow] = []
    offset = 0
    while True:
        day = first + timedelta(days=offset)
        day_entries = buckets.get(day, ())
        summary = metrics.summarise(
            date_local=day.isoformat(),
            values=[entry.sgv for entry in day_entries],
            present=len(day_entries),
            gap_count=gaps.get(day, 0),
        )
        days.append(
            ImportDayRow(
                source_file=series.source_file,
                exporter=series.source,
                device=device,
                day=summary,
            )
        )
        if day >= last:
            break
        offset += 1

    return ImportSeriesMetrics(
        source_file=series.source_file,
        exporter=series.source,
        device=device,
        rows_read=series.rows_read,
        readings=series.readings,
        unvalued=series.unvalued,
        first_ts_utc_ms=series.first_ts_utc_ms,
        last_ts_utc_ms=series.last_ts_utc_ms,
        days=tuple(days),
    )


def compute(
    conn: sqlite3.Connection, *, source_file: str | None = None
) -> tuple[ImportSeriesMetrics, ...]:
    """Every imported file's metrics, one file at a time; reads only, writes nothing.

    ``source_file`` narrows to one file (and raises :class:`normalise.NormaliseError` if the
    mirror has never seen it). The mirror's live series is never read, so its contents cannot
    move a number here.
    """
    store.require_schema(conn)
    if source_file is not None:
        series = (normalise.normalise_file(conn, source_file),)
    else:
        series = normalise.normalise_all(conn)
    return tuple(compute_series(item) for item in series)


# --- rendering -------------------------------------------------------------------------


def _stamp(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=LOCAL_TZ).strftime("%Y-%m-%d %H:%M")


def render_text(series: Sequence[ImportSeriesMetrics]) -> str:
    """The import view for a terminal: counts, coverage, then the numbers. No judgement."""
    lines = [
        f"import-scoped metrics — source={IMPORT_SOURCE}, one series per imported file, "
        "never joined with live data",
    ]
    if not series:
        lines.append("no imported files in imports_raw")
        return "\n".join(lines)

    for item in series:
        span = (
            f"{_stamp(item.first_ts_utc_ms)} -> {_stamp(item.last_ts_utc_ms)}"
            if item.first_ts_utc_ms is not None
            else "(no valued readings)"
        )
        lines.append(
            f"{item.source_file} ({item.device}): {item.readings} readings, "
            f"{item.unvalued} unvalued, {span}"
        )
        for row in item.days:
            day = row.day
            header = (
                f"  {day.date_local}  n={day.n:<4d} coverage={day.coverage_pct:5.1f}%  "
                f"gaps={day.gap_count}"
            )
            if day.insufficient_data:
                reasons = day.gate_decision.explain()
                suffix = f" ({reasons})" if reasons else ""
                lines.append(f"{header}  insufficient_data: no metric emitted{suffix}")
                continue
            lines.append(
                f"{header}  mean={day.mean:.1f} mg/dL  TIR={day.tir_pct:.1f}%  "
                f"below={day.below_pct:.1f}%  above={day.above_pct:.1f}%  "
                f"CV={day.cv_pct:.1f}%  GMI={day.gmi_pct:.1f}%"
            )
    return "\n".join(lines)


# --- CLI -------------------------------------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m glucoseledger.importmetrics",
        description="Import-scoped metrics: one series per imported file, computed with the "
        "live definitions and never mixed with live data. Reads only.",
    )
    parser.add_argument(
        "--db", default=None,
        help=f"database path (default: ${store.ENV_OVERRIDE} or ~/glucose/data/glucose.sqlite)",
    )
    parser.add_argument(
        "--source-file", default=None,
        help="one imported file (default: every file in imports_raw)",
    )
    parser.add_argument(
        "--format", choices=("json", "text"), default="json",
        help="json for a machine (default), text for a terminal",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m glucoseledger.importmetrics --db <mirror> [--source-file NAME]``."""
    args = _parser().parse_args(argv)
    try:
        target = store.resolve_path(args.db)
        if not target.exists():
            raise store.SchemaError(f"no database at {target}; run `make db-init`")
        conn = store.connect(target, create_parents=False)
        try:
            series = compute(conn, source_file=args.source_file)
            payload = {
                "action": "import_metrics",
                "database": str(target),
                "schema_version": store.schema_version(conn),
                "code_version": store.CODE_VERSION,
                "source": IMPORT_SOURCE,
                "series": [item.as_json() for item in series],
            }
        finally:
            conn.close()
    except (normalise.NormaliseError, store.SchemaError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    if args.format == "text":
        sys.stdout.write(render_text(series) + "\n")
    else:
        _emit(payload)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
