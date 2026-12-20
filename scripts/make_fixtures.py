#!/usr/bin/env python3
"""M3-T1 — generate the checked-in fixtures deterministically.

The fixtures are the specification for everything downstream (ETL, flags, metrics,
golden values), so they must never be hand-edited and must never be produced by a
random process. This script is the provenance: re-running it rewrites the files
byte-for-byte, and ``tests/test_fixtures.py`` fails if the checked-in bytes drift.

Nothing here reads the wall clock, the environment or a random source. Every value
comes from a fixed formula over minutes-since-local-midnight, so a run in 2026 and a
run in 2036 produce identical files.

What is generated (see ``fixtures/README.md`` for the prose version):

  entries_clean_day.json        288 readings, 5-min cadence, no gaps    (2026-11-10)
  entries_gap_day.json          216 readings, one 6-h hole              (2026-11-11)
  entries_warmup_day.json       263 readings, 2-h warmup then settling  (2026-11-12)
  entries_compression_day.json  288 readings, one night-time sharp dip  (2026-11-13)
  entries_sparse_day.json       192 readings, 8-h daytime hole, 66.7%    (2026-11-14)
  treatments_sensor_start.json  the Sensor Start event that dates the warmup window
  treatments_meals.json         meal treatments (and one non-meal Note) for M4-T6
  lingo_export.csv              288-row Lingo-style export of the gap day, source=import

The values are synthetic and are not a clinical reference of any kind: they exist to
give the pipeline shapes it must handle (a hole, a warmup, a artefactual dip, an
offline CSV that overlaps live data) without inventing anything the code is allowed
to smooth over.

Usage:
    python3 scripts/make_fixtures.py [--out fixtures]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

CADENCE_S = 300  # a 5-minute CGM
SAMPLES_PER_DAY = 24 * 60 * 60 // CADENCE_S  # 288

# All fixture dates are in November, i.e. standard time in America/Chicago. A fixed
# offset is used on purpose: the PRD requires local rendering in America/Chicago
# explicitly, and a fixed offset keeps the fixtures free of DST arithmetic.
LOCAL_OFFSET = timedelta(hours=-6)
LOCAL_OFFSET_STR = "-06:00"
LOCAL_TZ = timezone(LOCAL_OFFSET)

DEVICE = "xDrip-LimiTTer"
SGV_TYPE = "sgv"

FLAT, NOT_COMPUTED = "Flat", "NOT COMPUTED"


# --- physiology stand-in -----------------------------------------------------


def circadian(minute: float) -> float:
    """A gentle daily baseline: lowest around 04:00, drifting up through the evening."""
    return 96.0 + 7.0 * math.sin(2.0 * math.pi * (minute - 240.0) / 1440.0)


def bump(minute: float, start: float, amplitude: float, rise: float, decay: float) -> float:
    """A meal/dawn excursion: rises to ``amplitude`` over ``rise`` minutes, then decays.

    Continuous at ``start`` and at the peak, so no step appears in the series.
    """
    if minute < start:
        return 0.0
    dt = minute - start
    if dt < rise:
        return amplitude * math.sin(0.5 * math.pi * dt / rise)
    return amplitude * math.exp(-(dt - rise) / decay)


# start (minute of day), amplitude (mg/dL), rise (min), decay (min)
DAWN = (270.0, 11.0, 60.0, 90.0)
MEALS = (
    (485.0, 55.0, 45.0, 210.0),  # breakfast, 08:05
    (740.0, 44.0, 40.0, 180.0),  # lunch, 12:20
    (1110.0, 92.0, 45.0, 240.0),  # dinner, 18:30 — carries the day above 180 briefly
)


def wobble(minute: float) -> float:
    """Deterministic sensor noise stand-in (two incommensurate sines, ±2.3 mg/dL)."""
    return 1.5 * math.sin(minute / 9.5) + 0.8 * math.sin(minute / 3.3)


def base_glucose(minute: float) -> float:
    value = circadian(minute) + bump(minute, *DAWN) + wobble(minute)
    for meal in MEALS:
        value += bump(minute, *meal)
    return value


# Night-time compression artefact on 2026-11-13: baseline through 02:45, nadir at
# 03:00, recovered by 03:30. Sharp down, sharp up, no data missing — the shape the
# compression-suspect rule (M4-T2) is defined against.
COMPRESSION_OFFSETS = {
    165: 0.0,  # 02:45
    170: -22.0,  # 02:50
    175: -38.0,  # 02:55
    180: -46.0,  # 03:00
    185: -43.0,  # 03:05
    190: -31.0,  # 03:10
    195: -19.0,  # 03:15
    200: -9.0,  # 03:20
    205: -3.0,  # 03:25
    210: 0.0,  # 03:30
}


def compression_offset(minute: float) -> float:
    return COMPRESSION_OFFSETS.get(int(minute), 0.0)


# First-24-h artefact on 2026-11-12: after a 2-hour warmup the sensor reads high and
# wanders, settling to the base curve over roughly four hours.
WARMUP_MINUTES = 120.0
WARMUP_FIRST_SAMPLE = 125.0  # 02:05 local — the first sample after warmup


def warmup_offset(minute: float) -> float:
    if minute < WARMUP_FIRST_SAMPLE:
        return 0.0
    amplitude = 40.0 * math.exp(-(minute - WARMUP_MINUTES) / 180.0)
    return amplitude * (0.8 + 0.2 * math.sin(minute / 11.0))


def value_at(minute: float, *, compression: bool = False, warmup: bool = False) -> int:
    value = base_glucose(minute)
    if compression:
        value += compression_offset(minute)
    if warmup:
        value += warmup_offset(minute)
    return int(round(value))


# --- Nightscout row shaping --------------------------------------------------


def direction_for(delta: int | None) -> str:
    """Nightscout's published trend thresholds, applied to mg/dL per 5 minutes.

    Half-open at the positive boundaries, closed at the negative ones — the rule
    ``fixtures/README.md`` states and ``tests/test_fixtures.py`` re-derives.
    """
    if delta is None:
        return NOT_COMPUTED
    if delta <= -3.5:
        return "DoubleDown"
    if delta <= -2:
        return "SingleDown"
    if delta <= -1:
        return "FortyFiveDown"
    if delta < 1:
        return FLAT
    if delta < 2:
        return "FortyFiveUp"
    if delta < 3:
        return "SingleUp"
    return "DoubleUp"


def object_id(unix_ms: int, kind: str, index: int) -> str:
    """A stable 24-hex Mongo-ObjectId-shaped identifier (timestamp + fixed prefix + index)."""
    prefix = hashlib.sha256(kind.encode("utf-8")).hexdigest()[:10]
    return f"{unix_ms // 1000:08x}{prefix}{index & 0xFFFFFF:06x}"


def iso_local(unix_ms: int) -> str:
    local = datetime.fromtimestamp(unix_ms / 1000, tz=LOCAL_TZ)
    return local.strftime("%Y-%m-%dT%H:%M:%S.") + f"{unix_ms % 1000:03d}{LOCAL_OFFSET_STR}"


def day_start_ms(year: int, month: int, day: int) -> int:
    local_midnight = datetime(year, month, day, tzinfo=LOCAL_TZ)
    return int(local_midnight.timestamp() * 1000)


def rows_for_day(
    year: int,
    month: int,
    day: int,
    *,
    missing: frozenset[int] = frozenset(),
    compression: bool = False,
    warmup: bool = False,
    kind: str,
) -> list[dict]:
    """Build one Nightscout ``/api/v1/entries`` payload.

    ``missing`` holds minute-of-day offsets that have **no** row. Nothing is written in
    their place: this generator cannot interpolate, by construction.
    """
    start_ms = day_start_ms(year, month, day)
    rows: list[dict] = []
    previous_sgv: int | None = None
    previous_minute: int | None = None
    index = 0
    for slot in range(SAMPLES_PER_DAY):
        minute = slot * (CADENCE_S // 60)
        if minute in missing:
            previous_sgv, previous_minute = None, None
            continue
        unix_ms = start_ms + slot * CADENCE_S * 1000
        sgv = value_at(float(minute), compression=compression, warmup=warmup)
        # A delta is only meaningful between adjacent samples. Across a hole it is
        # reported as unknown rather than computed over six hours.
        if previous_sgv is not None and previous_minute == minute - CADENCE_S // 60:
            delta: int | None = sgv - previous_sgv
        else:
            delta = None
        rows.append(
            {
                "_id": object_id(unix_ms, kind, index),
                "sgv": sgv,
                "date": unix_ms,
                "dateString": iso_local(unix_ms),
                "type": SGV_TYPE,
                "direction": direction_for(delta),
                "device": DEVICE,
                "delta": delta,
            }
        )
        previous_sgv, previous_minute = sgv, minute
        index += 1
    return rows


# --- the four days -----------------------------------------------------------

# 02:00–08:00 local: 12 samples/hour × 6 hours.
GAP_MINUTES = frozenset(range(2 * 60, 8 * 60, CADENCE_S // 60))
# Warmup: nothing is emitted before 02:05, because the sensor reports nothing.
WARMUP_MINUTES_MISSING = frozenset(range(0, int(WARMUP_FIRST_SAMPLE), CADENCE_S // 60))
# Sparse day (M5-T5): the reader was off for the daytime — 08:00–15:55 local, 8 hours,
# 96 samples absent. 192/288 = 66.7 % coverage, below the 70 % gate floor while n is
# comfortably above the 12-reading floor, so the refusal is the coverage half alone.
SPARSE_MISSING_MINUTES = frozenset(range(8 * 60, 16 * 60, CADENCE_S // 60))

SENSOR_START = datetime(2026, 11, 12, 0, 0, tzinfo=LOCAL_TZ)


def entries_clean_day() -> list[dict]:
    return rows_for_day(2026, 11, 10, kind="clean-day")


def entries_gap_day() -> list[dict]:
    return rows_for_day(2026, 11, 11, missing=GAP_MINUTES, kind="gap-day")


def entries_warmup_day() -> list[dict]:
    return rows_for_day(
        2026, 11, 12, missing=WARMUP_MINUTES_MISSING, warmup=True, kind="warmup-day"
    )


def entries_compression_day() -> list[dict]:
    return rows_for_day(2026, 11, 13, compression=True, kind="compression-day")


def entries_sparse_day() -> list[dict]:
    return rows_for_day(2026, 11, 14, missing=SPARSE_MISSING_MINUTES, kind="sparse-day")


def treatments_sensor_start() -> list[dict]:
    created_ms = int(SENSOR_START.timestamp() * 1000)
    return [
        {
            "_id": object_id(created_ms, "sensor-start", 0),
            "eventType": "Sensor Start",
            "created_at": SENSOR_START.strftime("%Y-%m-%dT%H:%M:%S.000") + LOCAL_OFFSET_STR,
            "date": created_ms,
            "notes": "sensor inserted; 2-hour warmup",
            "enteredBy": "fixture",
        }
    ]


# --- meal treatments (M4-T6) -------------------------------------------------

# (year, month, day, hour, minute, eventType, carbs, notes). Meals sit on the fixture-day
# excursion starts (08:05, 12:20, 18:30) so a postprandial window has a real shape to
# measure; the Note carries no carbs and must not be read as a meal. The gap-day lunch is
# after the six-hour hole ends, and the warmup-day breakfast is after the 2-hour warmup —
# both windows are intact, which is what a measured meal looks like.
MEAL_EVENTS = (
    (2026, 11, 10, 8, 5, "Meal Bolus", 45, "fixture breakfast"),
    (2026, 11, 10, 10, 0, "Note", None, "fixture note; not a meal"),
    (2026, 11, 10, 12, 20, "Meal Bolus", 60, "fixture lunch"),
    (2026, 11, 10, 18, 30, "Meal Bolus", 90, "fixture dinner"),
    (2026, 11, 11, 12, 20, "Carb Correction", 40, "fixture lunch (gap day)"),
    (2026, 11, 12, 8, 5, "Meal Bolus", 45, "fixture breakfast (warmup day)"),
)


def treatments_meals() -> list[dict]:
    rows: list[dict] = []
    for index, (y, m, d, hh, mm, event_type, carbs, notes) in enumerate(MEAL_EVENTS):
        when = datetime(y, m, d, hh, mm, tzinfo=LOCAL_TZ)
        ms = int(when.timestamp() * 1000)
        rows.append(
            {
                "_id": object_id(ms, "meal", index),
                "eventType": event_type,
                "created_at": when.strftime("%Y-%m-%dT%H:%M:%S.000") + LOCAL_OFFSET_STR,
                "date": ms,
                "carbs": carbs,
                "notes": notes,
                "enteredBy": "fixture",
            }
        )
    return rows


# --- the Lingo-style CSV -----------------------------------------------------

# Rows whose glucose field is blank: the vendor device recorded a sample it could not
# value. The importer must skip them; a zero would be a fabricated reading.
CSV_BLANK_MINUTES = frozenset({875, 880})  # 14:35, 14:40


def csv_device_offset(slot: int) -> int:
    """A different device, so a different number: +1 / +2 mg/dL, never zero.

    Keeps the import from being a byte-copy of the live series — a test that compares the
    two must be comparing two real series, not one series with itself.
    """
    return 1 + slot % 2


def lingo_csv(year: int, month: int, day: int) -> str:
    """A Lingo-style daily export: local wall-clock timestamps, 5-minute cadence.

    Deliberately the *same day* as the gap fixture, covering the six hours the live
    phone missed. Any code that unions `imports_raw` with the live series on this day
    would silently close the hole — which is exactly the invariant M3-T5 tests.
    """
    lines = ["Timestamp,Glucose (mg/dL)"]
    for slot in range(SAMPLES_PER_DAY):
        minute = slot * (CADENCE_S // 60)
        stamp = datetime(year, month, day, tzinfo=LOCAL_TZ) + timedelta(minutes=minute)
        if minute in CSV_BLANK_MINUTES:
            glucose = ""
        else:
            glucose = str(value_at(float(minute)) + csv_device_offset(slot))
        lines.append(f"{stamp.strftime('%Y-%m-%d %H:%M')},{glucose}")
    return "\n".join(lines) + "\n"


# --- writing -----------------------------------------------------------------


def render_all() -> dict[str, str]:
    """Every fixture as text, keyed by filename. The single source of truth for writing."""
    return {
        "entries_clean_day.json": json.dumps(entries_clean_day(), indent=2) + "\n",
        "entries_gap_day.json": json.dumps(entries_gap_day(), indent=2) + "\n",
        "entries_warmup_day.json": json.dumps(entries_warmup_day(), indent=2) + "\n",
        "entries_compression_day.json": json.dumps(entries_compression_day(), indent=2) + "\n",
        "entries_sparse_day.json": json.dumps(entries_sparse_day(), indent=2) + "\n",
        "treatments_sensor_start.json": json.dumps(treatments_sensor_start(), indent=2) + "\n",
        "treatments_meals.json": json.dumps(treatments_meals(), indent=2) + "\n",
        "lingo_export.csv": lingo_csv(2026, 11, 11),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="write the glucose-ledger fixtures")
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "fixtures")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    for name, text in render_all().items():
        (args.out / name).write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {len(render_all())} fixtures to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
