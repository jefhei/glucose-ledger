"""M6-T3 — the daily-cadence import report: per-file, per-day rows, never pooled.

BUILD_PLAN M6-T3. The weekly report (:mod:`glucoseledger.report`) is defined over the live
series: one window, one pooled number. Lingo/Clarity exports are a different animal — a CSV
exported once per day holds 5-minute values for the day it covers, each file is its own
series, and files are never pooled (M6-T2). A report variant is therefore needed, not a
window argument:

* **Daily-cadence means one export per day, not one number per export.** The data behind
  this report arrives on a daily cadence; the report's unit of claim is the local day inside
  the file that carried it. Every day row is a :class:`~glucoseledger.importmetrics.ImportDayRow`
  computed by the M6-T2 view, which calls the live :func:`glucoseledger.metrics.summarise` —
  same mean, TIR/TBR/TAR (70–180 inclusive, "of readings"), sample CV%, GMI, coverage
  (presence / 288) and the same gate (``coverage_pct < 70`` or ``n < 12`` →
  ``insufficient_data``, every metric NULL, the reasons stated). The tag is ``source=import``,
  the exporter stays visible in ``exporter``/``device``.
* **No TIR claim the export cannot support.** A 5-minute export supports a sample statistic
  for one day only when that day passes the data gate, and no claim at all about a day it
  does not cover. So this variant emits **no multi-day or whole-window axis**: no window mean,
  no window TIR/TBR/TAR, no window CV% or GMI. The JSON contract has no such fields, and two
  files covering the same day stay two rows side by side — they are never summed, so a second
  export cannot raise the first one's coverage or move its numbers. A day under the gate is
  described (counts, coverage, gaps, reasons) and carries no number; a window day no export
  covers is listed under ``days_without_readings`` and no row is invented for it.
* **The window is a frame, not a statistic.** ``window_days`` local days ending at an explicit
  ``end_date`` or at the last imported reading's ``America/Chicago`` date (never the live
  series' last day — a mirror with live data only has no window here). Days the files span
  but do not cover keep the M6-T2 behaviour: a dark day between two covered days of one file
  is emitted with ``n = 0`` and ``insufficient_data``.
* **Reads imports_raw alone, read-only.** Every row comes from
  :func:`glucoseledger.importmetrics.compute`, which reads only ``imports_raw`` via the M6-T1
  normaliser. This module issues no SQL of its own, names no live table (a test parses its
  string literals the way the M3-T5 and M6-T1/T2 tests do), writes nothing, and its output is
  byte-identical whatever the live series contains. The live report and the import report are
  two artifacts for two series; neither includes the other's rows.
* **No live flag rule.** The flag layer is dated by the live treatment log; an import has no
  treatments, so no warmup/compression rule is applied (M6-T2: ``n_excluded = 0``). The
  Flags section says so and points at the gaps and blanks already visible under Coverage;
  nothing is filled, zeroed or deleted.
* **Coverage first, then metrics, then flags, then caveats.** The section order of the M5-T1
  report is kept. The caveat block is versioned (:data:`IMPORT_CAVEAT_VERSION`) and rendered
  from the contract's own fields — window, which days passed or were refused, the version —
  so it cannot describe a report it did not come from. A change to that wording must bump the
  version; a test pins both.
* **Deterministic.** No clock, no random source, no environment; files ordered by
  ``source_file`` (the M6-T2 order), days ascending, fixed JSON keys, sorted serialisation,
  code version stamped. Two runs over the same mirror produce identical bytes.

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
from datetime import timedelta
from typing import Any

from glucoseledger import gate, importmetrics, metrics, normalise, store

__all__ = [
    "DEFAULT_WINDOW_DAYS",
    "IMPORT_CAVEAT_VERSION",
    "IMPORT_SOURCE",
    "LOCAL_TZ_NAME",
    "ImportFileBlock",
    "ImportReportContract",
    "compute_report",
    "main",
    "render_caveats",
    "render_markdown",
]

#: Default window width in local days, the same frame as the live weekly report. A caller
#: may ask for another width (``--window-days 1`` for a single-day report).
DEFAULT_WINDOW_DAYS = 7

#: Version of the import report's caveat text. The block rides in the contract, the JSON and
#: the markdown; bump this whenever the wording below changes.
IMPORT_CAVEAT_VERSION = "2026-12-23"

LOCAL_TZ_NAME = metrics.LOCAL_TZ_NAME
IMPORT_SOURCE = importmetrics.IMPORT_SOURCE


@dataclass(frozen=True)
class ImportFileBlock:
    """One imported file's provenance and its day rows inside the report window.

    ``rows_read``/``readings``/``unvalued`` are whole-file counts from the M6-T2 series;
    ``days`` holds only the local days that fall inside the window.
    """

    source_file: str
    exporter: str
    device: str
    rows_read: int
    readings: int
    unvalued: int
    days: tuple[importmetrics.ImportDayRow, ...]

    def as_json(self) -> dict[str, Any]:
        return {
            "source_file": self.source_file,
            "exporter": self.exporter,
            "device": self.device,
            "rows_read": self.rows_read,
            "readings": self.readings,
            "unvalued": self.unvalued,
            "days": [row.as_json() for row in self.days],
        }


@dataclass(frozen=True)
class ImportReportContract:
    """The daily-cadence report's numbers: per-day rows only, no pooled window metric."""

    window_days: int
    window_start: str | None
    window_end: str | None
    files: tuple[ImportFileBlock, ...]
    days_with_readings: tuple[str, ...]
    days_without_readings: tuple[str, ...]
    days_with_metric: int
    days_refused: int
    insufficient_data: bool
    caveat_version: str = IMPORT_CAVEAT_VERSION
    code_version: str = field(default_factory=lambda: store.CODE_VERSION)

    def caveats(self) -> tuple[str, ...]:
        """The versioned caveat block, rendered from this contract's own fields."""
        return render_caveats(self)

    def as_json(self) -> dict[str, Any]:
        """Fixed keys. Deliberately no top-level mean/TIR/CV/GMI: nothing is pooled."""
        return {
            "kind": "import_report",
            "source": IMPORT_SOURCE,
            "window_days": self.window_days,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "n_files": len(self.files),
            "files": [block.as_json() for block in self.files],
            "days_with_readings": list(self.days_with_readings),
            "days_without_readings": list(self.days_without_readings),
            "days_with_metric": self.days_with_metric,
            "days_refused": self.days_refused,
            "insufficient_data": self.insufficient_data,
            "caveat_version": self.caveat_version,
            "caveats": list(self.caveats()),
            "code_version": self.code_version,
        }

    def to_json(self) -> str:
        """Fixed keys, sorted — identical input gives identical bytes."""
        return json.dumps(self.as_json(), indent=2, sort_keys=True)


def render_caveats(contract: ImportReportContract) -> tuple[str, ...]:
    """The import report's versioned caveat block, rendered from the contract's fields."""
    lines: list[str] = [
        f"Import report caveat version {contract.caveat_version}; "
        f"code version {contract.code_version}.",
    ]

    if contract.window_start is None or contract.window_end is None:
        lines.append(
            "Window: no imported readings in the mirror, so there is no window to describe "
            "and no reading is invented to fill one."
        )
    else:
        lines.append(
            f"Window: {contract.window_days} local day(s) ending {contract.window_end} "
            f"({LOCAL_TZ_NAME}); {len(contract.days_with_readings)} day(s) with imported "
            f"readings, {len(contract.days_without_readings)} day(s) without."
        )

    lines.append(
        f"Data gate: {contract.days_with_metric} day(s) passed and emitted per-day numbers; "
        f"{contract.days_refused} day(s) carried insufficient_data and emitted none "
        f"(thresholds {gate.MIN_COVERAGE_PCT:.1f}% coverage and {gate.MIN_N} readings per day)."
    )
    lines.extend(
        [
            "No pooled claim: each imported file is its own series and files are never "
            "pooled; this report emits no multi-day or whole-window mean, time-in-range, CV "
            "or GMI. A 5-minute export supports a per-day statistic only for a day that "
            "passes the gate.",
            "Imports: offline CSV rows (imports_raw) are never joined into the live numbers, "
            "and live readings are never part of this report.",
            "Gaps: a gap is reported as a gap; no value is interpolated, forward-filled or "
            "zero-filled.",
            "Scope: descriptive statistics of the stored imported series only; not a medical "
            "device, and not a basis for a treatment decision.",
        ]
    )
    return tuple(lines)


def _parse_end_date(value: str | Date | None) -> Date | None:
    if value is None or isinstance(value, Date):
        return value
    try:
        return Date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"end_date must be YYYY-MM-DD, got {value!r}") from exc


def compute_report(
    conn: sqlite3.Connection,
    *,
    window_days: int = DEFAULT_WINDOW_DAYS,
    end_date: str | Date | None = None,
    source_file: str | None = None,
) -> ImportReportContract:
    """The daily-cadence report contract for the last ``window_days`` local days.

    Reads only the M6-T2 import view (``imports_raw`` through ``normalise``); writes nothing.
    The window is anchored at an explicit ``end_date`` or at the last imported reading's
    local day. Every day row is per file; no number is pooled across days or files.
    """
    if not isinstance(window_days, int) or isinstance(window_days, bool) or window_days < 1:
        raise ValueError(f"window_days must be a positive integer, got {window_days!r}")
    explicit_end = _parse_end_date(end_date)

    series = importmetrics.compute(conn, source_file=source_file)

    last_day: Date | None = None
    for item in series:
        for day in item.days:
            candidate = Date.fromisoformat(day.date_local)
            if last_day is None or candidate > last_day:
                last_day = candidate

    end = explicit_end if explicit_end is not None else last_day
    if end is None:
        # No imported readings and no explicit end date: no day to anchor a window on.
        return ImportReportContract(
            window_days=window_days,
            window_start=None,
            window_end=None,
            files=(),
            days_with_readings=(),
            days_without_readings=(),
            days_with_metric=0,
            days_refused=0,
            insufficient_data=True,
        )

    start = end - timedelta(days=window_days - 1)
    window = [start + timedelta(days=offset) for offset in range(window_days)]
    window_set = set(window)

    blocks: list[ImportFileBlock] = []
    reading_days: set[Date] = set()
    metric_days: set[Date] = set()
    row_days: set[Date] = set()

    for item in series:
        in_window = tuple(
            day for day in item.days if Date.fromisoformat(day.date_local) in window_set
        )
        if not in_window:
            continue
        blocks.append(
            ImportFileBlock(
                source_file=item.source_file,
                exporter=item.exporter,
                device=item.device,
                rows_read=item.rows_read,
                readings=item.readings,
                unvalued=item.unvalued,
                days=in_window,
            )
        )
        for day in in_window:
            local_day = Date.fromisoformat(day.date_local)
            row_days.add(local_day)
            if day.n > 0:
                reading_days.add(local_day)
            if not day.insufficient_data:
                metric_days.add(local_day)

    days_with_readings = tuple(day.isoformat() for day in window if day in reading_days)
    days_without_readings = tuple(day.isoformat() for day in window if day not in reading_days)
    days_refused = len(
        [day for day in window if day in row_days and day not in metric_days]
    )

    return ImportReportContract(
        window_days=window_days,
        window_start=start.isoformat(),
        window_end=end.isoformat(),
        files=tuple(blocks),
        days_with_readings=days_with_readings,
        days_without_readings=days_without_readings,
        days_with_metric=len(metric_days),
        days_refused=days_refused,
        insufficient_data=len(metric_days) == 0,
    )


def render_markdown(contract: ImportReportContract) -> str:
    """The contract as markdown: coverage first, then metrics, then flags, then caveats.

    Per-file, per-day rows only. No multi-day or whole-window number is printed, because
    the export it would come from cannot support one. Descriptive only.
    """
    if contract.window_start is None or contract.window_end is None:
        span = "no imported readings in imports_raw, so no window to describe"
    else:
        span = (
            f"{contract.window_start} to {contract.window_end} "
            f"({contract.window_days} day(s), {LOCAL_TZ_NAME})"
        )

    lines: list[str] = [
        "# GlucoseLedger import report (daily-cadence)",
        "",
        f"Window: {span}",
        "Source: imports_raw only; one series per imported file; never joined with live "
        "data; files are never pooled.",
        "",
        "## Coverage",
        f"- Imported files in window: {len(contract.files)}",
    ]

    if contract.window_start is None:
        lines.append("- Days with imported readings: 0")
    else:
        lines.append(
            f"- Days with imported readings: {len(contract.days_with_readings)} of "
            f"{contract.window_days}"
        )
        if contract.days_without_readings:
            lines.append(
                "- Days with no imported readings: "
                + ", ".join(contract.days_without_readings)
            )
        else:
            lines.append("- Days with no imported readings: none")
    lines.append(
        f"- Days passing the data gate: {contract.days_with_metric}; "
        f"days refused (insufficient_data): {contract.days_refused}"
    )

    for block in contract.files:
        lines.extend(
            [
                "",
                f"### {block.source_file} ({block.device})",
                f"- File: {block.readings} readings, {block.unvalued} unvalued "
                f"(rows read: {block.rows_read})",
            ]
        )
        for row in block.days:
            day = row.day
            head = (
                f"- {day.date_local}: n={day.n}, coverage={day.coverage_pct:.1f}%, "
                f"gaps={day.gap_count}"
            )
            if day.insufficient_data:
                reasons = day.gate_decision.explain()
                suffix = f" ({reasons})" if reasons else ""
                lines.append(f"{head} — insufficient_data: no metric emitted{suffix}")
                continue
            lines.append(f"{head} — mean={day.mean:.1f} mg/dL")
            lines.append(
                f"  - Time in range (70-180 mg/dL): {day.tir_pct:.1f}% of readings; "
                f"below 70: {day.below_pct:.1f}%; above 180: {day.above_pct:.1f}%; "
                f"CV: {day.cv_pct:.1f}%; GMI: {day.gmi_pct:.1f}%"
            )

    lines.extend(
        [
            "",
            "## Flags",
            "No quality flags are applied to imported rows: the live flag rules are dated "
            "from the sensor treatment log, which imports do not carry. Gaps and blank "
            "cells appear under Coverage; nothing is filled.",
            "",
            "## Caveats",
        ]
    )
    lines.extend(f"- {caveat}" for caveat in contract.caveats())

    return "\n".join(lines)


# --- CLI -------------------------------------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m glucoseledger.importreport",
        description="Render the daily-cadence import report: per-file, per-day rows over "
        "imports_raw alone, with no pooled window metric. Reads only.",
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
        help="last local day of the window, YYYY-MM-DD (default: last imported reading's day)",
    )
    parser.add_argument(
        "--source-file", default=None,
        help="one imported file (default: every file in imports_raw)",
    )
    parser.add_argument(
        "--format", choices=("markdown", "json"), default="markdown",
        help="markdown for a human (default), json for the contract",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Render the import report. Exit 0 ok, 2 no usable mirror or bad arguments."""
    args = _parser().parse_args(argv)

    try:
        target = store.resolve_path(args.db)
        if not target.exists():
            raise store.SchemaError(f"no database at {target}; run `make db-init`")
        conn = store.connect(target, create_parents=False)
        try:
            contract = compute_report(
                conn,
                window_days=args.window_days,
                end_date=args.end_date,
                source_file=args.source_file,
            )
        finally:
            conn.close()
    except (normalise.NormaliseError, store.SchemaError, ValueError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    if args.format == "markdown":
        sys.stdout.write(render_markdown(contract) + "\n")
        return 0

    _emit(
        {
            "action": "import_report",
            "database": str(target),
            "code_version": store.CODE_VERSION,
            "report": contract.as_json(),
        }
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
