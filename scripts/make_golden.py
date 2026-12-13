#!/usr/bin/env python3
"""M4-T4 — pin the derived layer's numbers for all four fixture days.

BUILD_PLAN M4-T4: "Golden fixtures: pin expected values for all four days, including the
flagged ones." The fixtures are the specification, so the *output* of the pipeline over them
is pinned as a file rather than as a handful of literals scattered through tests: the four
days are mirrored into one throwaway SQLite database exactly as the ETL would leave them
(consecutive days, the ``Sensor Start`` treatment included), ``metrics.rebuild_daily`` runs
once, and the rows it wrote — plus the flags it wrote beside them — are serialised to
``tests/golden/metrics_daily.json``.

Why a file and not more literals: the interesting failures are cross-day ones. Loading the
days together makes the 2 h 10 min hole between 2026-11-11 23:55 and 2026-11-12 02:05 real,
which is a property no single-day test can see. Pinning the whole table means a change to a
formula, a rounding rule, a gate threshold or an exclusion set shows up as a diff instead of
slipping through because no assertion happened to cover that column on that day.

The file is *generated*, never edited:

```bash
python3 scripts/make_golden.py              # rewrite tests/golden/metrics_daily.json
python3 scripts/make_golden.py --out /tmp/g # write elsewhere (what the test does)
```

Nothing here reads a clock, the environment or a random source: the run stamp is a fixed
constant supplied by this script (the ETL's ``fetched_at`` is a caller argument, not a wall
clock), the timestamps come from the fixtures, and the JSON is emitted with sorted keys and a
fixed indent. Two runs produce byte-identical files, which is what lets ``make verify`` treat
the committed file as an assertion.

If a deliberate change moves a number, regenerate and say *why* in the commit message. If a
change moves a number and you cannot say why, the change is the defect — do not "update the
golden".
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

# Run as a script (`python3 scripts/make_golden.py`), the package is not installed and `src/`
# is not on the path. Do it here so the documented invocation needs no environment, exactly as
# `make verify` runs it from a test.
if __package__ in (None, ""):
    sys.path.insert(0, str(REPO_ROOT / "src"))

from glucoseledger import flags, ingest, metrics, store  # noqa: E402

FIXTURES = REPO_ROOT / "fixtures"
DEFAULT_OUT = REPO_ROOT / "tests" / "golden" / "metrics_daily.json"

#: Supplied by the caller, as the real ETL does: the mirror's provenance stamp, never a clock
#: read. Pinned here so the golden file cannot drift with the day it was regenerated on.
FETCHED_AT = 1_765_000_000_000

#: Load order is chronological, and that is the order the days are described in the README.
ENTRY_FILES = (
    "entries_clean_day.json",
    "entries_gap_day.json",
    "entries_warmup_day.json",
    "entries_compression_day.json",
)
TREATMENT_FILES = ("treatments_sensor_start.json",)


def _read(name: str) -> list[dict[str, Any]]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def build(conn) -> dict[str, Any]:
    """Mirror the fixtures, rebuild the derived layer once, and return the pinned payload.

    ``conn`` must be an empty database with the schema applied. Everything below goes through
    the production writers — ``ingest.write_entries`` / ``ingest.write_treatments`` and
    ``metrics.rebuild_daily`` — so the golden describes the pipeline, not a parallel
    reimplementation of it.
    """
    for name in ENTRY_FILES:
        ingest.write_entries(conn, _read(name), fetched_at=FETCHED_AT)
    for name in TREATMENT_FILES:
        # The treatment writer wants every documented column present, NULL included.
        rows = [{**row, "carbs": None} for row in _read(name)]
        ingest.write_treatments(conn, rows, fetched_at=FETCHED_AT)

    rows = metrics.rebuild_daily(conn)

    # Read the flags back from the table, not from the in-memory set: the golden is a claim
    # about what the mirror holds. Ordered by reading time so the list is stable — the table
    # itself has no meaningful row order.
    stored = conn.execute(
        "SELECT q.entry_id, q.flag, q.detail FROM quality_flags AS q "
        "JOIN entries_raw AS e ON e._id = q.entry_id "
        "ORDER BY e.date, q.flag, q.entry_id"
    ).fetchall()
    flag_rows = [
        {"entry_id": str(entry_id), "flag": str(flag), "detail": str(detail)}
        for entry_id, flag, detail in stored
    ]
    excluded = flags.compute(conn).excluded

    return {
        "description": (
            "M4-T4 golden — metrics_daily and quality_flags for the four committed fixture "
            "days, mirrored into one database in date order with the Sensor Start treatment."
        ),
        "generated_by": "scripts/make_golden.py",
        "inputs": {
            "entries": list(ENTRY_FILES),
            "treatments": list(TREATMENT_FILES),
            "fetched_at": FETCHED_AT,
            "local_tz": metrics.LOCAL_TZ_NAME,
            "expected_readings_per_day": metrics.EXPECTED_READINGS_PER_DAY,
            "gate": {
                "min_coverage_pct": 70.0,
                "min_n": metrics.MIN_N,
            },
        },
        "code_version": store.CODE_VERSION,
        "days": [row.as_json() for row in rows],
        "flags": {
            "by_flag": flags.compute(conn).counts,
            "excluded": len(excluded),
            "rows": flag_rows,
        },
    }


def render(payload: dict[str, Any]) -> str:
    """The golden file's exact bytes: sorted keys, two-space indent, trailing newline."""
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def build_from_fixtures() -> str:
    """One complete generation in an in-memory database; the text of the golden file."""
    conn = store.connect(":memory:")
    try:
        store.apply_migrations(conn)
        return render(build(conn))
    finally:
        conn.close()


def digest(text: str) -> str:
    """sha256 of the rendered golden, for docs and the commit message."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 scripts/make_golden.py",
        description="Regenerate the M4-T4 golden file from the committed fixtures.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help=f"output path (default: {DEFAULT_OUT.relative_to(REPO_ROOT)})",
    )
    args = parser.parse_args(argv)

    text = build_from_fixtures()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(text, encoding="utf-8")
    print(f"golden: {args.out} sha256={digest(text)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
