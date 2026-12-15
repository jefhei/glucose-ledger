"""M4-T6 — the postprandial helper: 2-h iAUC and peak delta around a logged meal.

BUILD_PLAN M4-T6, PRD F10. What is pinned here, each as an independent reading of the same
claim:

* **The fixture meals are measured, and the Note is not a meal.** Five meal events become
  five rows; a ``Note`` with no carbs becomes none.
* **The baseline is the 15 minutes strictly before the meal** — readings at
  ``[meal - 15 min, meal)``, mean rounded to one decimal, and that printed mean is the one
  used for iAUC and peak delta. The arithmetic for every fixture meal is re-derived here
  from the fixture JSON, with no import of the module's formulas.
* **The response window is the closed 2 hours after the meal** — 25 expected readings,
  coverage is presence, ``window_n`` is presence minus excluded readings.
* **Gaps refuse the number.** A 6-h hole across a meal, a 35-minute pause inside the window
  and a tail longer than 30 minutes all set ``gap_in_window``; no trapezoid is drawn over
  missing time.
* **Flagged readings are excluded, never deleted, never interpolated.**
* **imports_raw is never joined in:** importing the full-day CSV over the gap day changes
  nothing — a meal inside the live hole stays insufficient.
* **The gate holds:** below coverage 70 % or n < 12 every numeric field is NULL and the
  reasons say which half failed.
* **Determinism:** the CLI prints byte-identical JSON twice, stamps the code version, reads
  no clock, and its text avoids prescriptive wording.
"""

from __future__ import annotations

import json
import time
from datetime import datetime as RealDatetime
from pathlib import Path

import pytest

from glucoseledger import flags, importer, ingest, metrics, postprandial, store

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
FETCHED_AT = 1_765_000_000_000

ENTRY_FILES = (
    "entries_clean_day.json",
    "entries_gap_day.json",
    "entries_warmup_day.json",
    "entries_compression_day.json",
)
TREATMENT_FILES = ("treatments_sensor_start.json", "treatments_meals.json")

BASELINE_MS = 15 * 60 * 1000
RESPONSE_MS = 120 * 60 * 1000
CADENCE_MS = 5 * 60 * 1000


def load(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def local_ms(year: int, month: int, day: int, hour: int, minute: int) -> int:
    """Epoch ms for an America/Chicago wall clock — the fixtures are in standard time."""
    from zoneinfo import ZoneInfo

    when = RealDatetime(year, month, day, hour, minute, tzinfo=ZoneInfo("America/Chicago"))
    return int(when.timestamp() * 1000)


def meal_events() -> list[dict]:
    return load("treatments_meals.json")


def seed(conn, *, extra_treatments: list[dict] | None = None) -> None:
    """Mirror the four fixture days plus every treatment fixture."""
    store.apply_migrations(conn)
    for name in ENTRY_FILES:
        ingest.write_entries(conn, load(name), fetched_at=FETCHED_AT)
    for name in TREATMENT_FILES:
        rows = [{**row, "carbs": row.get("carbs")} for row in load(name)]
        ingest.write_treatments(conn, rows, fetched_at=FETCHED_AT)
    if extra_treatments:
        ingest.write_treatments(conn, extra_treatments, fetched_at=FETCHED_AT)


def treatment(
    treatment_id: str, when_ms: int, event_type: str = "Meal Bolus", carbs: float | None = 45.0
) -> dict:
    return {
        "_id": treatment_id,
        "eventType": event_type,
        "created_at": RealDatetime.fromtimestamp(when_ms / 1000).isoformat(),
        "date": when_ms,
        "carbs": carbs,
        "notes": "synthetic test meal",
        "enteredBy": "test",
    }


def reading(entry_id: str, when_ms: int, sgv: int) -> metrics.Reading:
    return metrics.Reading(entry_id, when_ms, sgv)


def series(
    start_ms: int, values: list[int], *, step_ms: int = CADENCE_MS, prefix: str = "r"
) -> list[metrics.Reading]:
    return [
        reading(f"{prefix}{index:03d}", start_ms + index * step_ms, value)
        for index, value in enumerate(values)
    ]


# --- fixture meals ------------------------------------------------------------------


def test_five_fixture_meals_are_measured_and_the_note_is_not_a_meal():
    conn = store.connect(":memory:")
    try:
        seed(conn)
        rows = postprandial.compute(conn)
    finally:
        conn.close()

    assert len(rows) == 5
    assert [row.event_type for row in rows] == [
        "Meal Bolus", "Meal Bolus", "Meal Bolus", "Carb Correction", "Meal Bolus",
    ]
    assert [row.meal_local for row in rows] == [
        "2026-11-10T08:05", "2026-11-10T12:20", "2026-11-10T18:30",
        "2026-11-11T12:20", "2026-11-12T08:05",
    ]
    note = next(row for row in meal_events() if row["eventType"] == "Note")
    assert note["_id"] not in {row.treatment_id for row in rows}
    assert all(row.carbs is not None and row.carbs > 0 for row in rows)
    assert all(row.insufficient_data is False for row in rows)
    assert all(row.window_present == row.window_n == 25 for row in rows)
    assert all(row.window_coverage_pct == 100.0 for row in rows)
    assert all(row.baseline_n == 3 for row in rows)


def test_every_fixture_meal_agrees_with_an_independent_derivation():
    """Derive baseline, iAUC and peak delta straight from the fixture JSON."""
    entries: dict[int, int] = {}
    for name in ENTRY_FILES:
        for row in load(name):
            entries[row["date"]] = row["sgv"]

    conn = store.connect(":memory:")
    try:
        seed(conn)
        rows = {row.treatment_id: row for row in postprandial.compute(conn)}
    finally:
        conn.close()

    meal_rows = [
        row for row in meal_events()
        if row["eventType"] in ("Meal Bolus", "Carb Correction")
    ]
    assert len(meal_rows) == 5

    for meal in meal_rows:
        meal_ms = meal["date"]
        baseline_values = [
            value
            for stamp, value in entries.items()
            if meal_ms - BASELINE_MS <= stamp < meal_ms
        ]
        window = sorted(
            (stamp, value)
            for stamp, value in entries.items()
            if meal_ms <= stamp <= meal_ms + RESPONSE_MS
        )
        assert len(baseline_values) == 3
        assert len(window) == 25

        baseline_mean = round(sum(baseline_values) / len(baseline_values), 1)
        iauc = 0.0
        for (first_ms, first), (second_ms, second) in zip(window, window[1:], strict=False):
            dt_min = (second_ms - first_ms) / 60_000
            iauc += 0.5 * (
                max(first - baseline_mean, 0.0) + max(second - baseline_mean, 0.0)
            ) * dt_min
        peak_ms, peak_sgv = max(window, key=lambda pair: (pair[1], -pair[0]))

        row = rows[meal["_id"]]
        assert row.baseline_mean == baseline_mean
        assert row.iauc_mgdl_min == round(iauc, 1)
        assert row.peak_sgv == peak_sgv
        assert row.peak_delta == round(peak_sgv - baseline_mean, 1)
        assert row.peak_utc_ms == peak_ms


def test_the_clean_day_breakfast_is_pinned():
    conn = store.connect(":memory:")
    try:
        seed(conn)
        row = next(r for r in postprandial.compute(conn) if r.meal_local == "2026-11-10T08:05")
    finally:
        conn.close()

    assert row.baseline_n == 3
    assert row.baseline_mean == 103.3
    assert row.window_n == 25
    assert row.iauc_mgdl_min == 5089.0
    assert row.peak_delta == 54.7
    assert row.peak_sgv == 158
    assert row.peak_local == "2026-11-10T08:50"


# --- the baseline definition -------------------------------------------------------


def test_the_baseline_is_the_fifteen_minutes_strictly_before_the_meal():
    meal_ms = local_ms(2026, 11, 10, 8, 5)
    readings = [
        reading("too-early", meal_ms - 20 * 60_000, 200),
        reading("b1", meal_ms - 15 * 60_000, 96),
        reading("b2", meal_ms - 10 * 60_000, 100),
        reading("b3", meal_ms - 5 * 60_000, 104),
        # The reading at the meal instant is postprandial, not baseline.
        *series(meal_ms, [110] * 25),
    ]
    meal = postprandial.MealEvent("m1", meal_ms, "Meal Bolus", 45.0, "test")

    row = postprandial.evaluate(readings, meal)

    assert row.baseline_n == 3
    assert row.baseline_mean == 100.0
    assert row.window_present == 25
    assert row.window_n == 25
    assert row.insufficient_data is False


def test_peak_delta_uses_the_earliest_reading_at_the_maximum():
    meal_ms = local_ms(2026, 11, 10, 12, 0)
    base = [100, 100, 100]  # baseline mean 100.0
    window = [110, 150, 130, 150, 120] + [110] * 20
    readings = (
        series(meal_ms - 15 * 60_000, base, prefix="b")
        + series(meal_ms, window, prefix="w")
    )
    meal = postprandial.MealEvent("m1", meal_ms, "Meal Bolus", 45.0, "test")

    row = postprandial.evaluate(readings, meal)

    assert row.insufficient_data is False
    assert row.peak_sgv == 150
    assert row.peak_utc_ms == meal_ms + CADENCE_MS  # the first 150, not the second
    assert row.peak_delta == 50.0


# --- gaps are gaps -----------------------------------------------------------------


def test_a_meal_inside_the_live_hole_is_refused_not_filled():
    hole_meal = treatment("hopeless-meal", local_ms(2026, 11, 11, 5, 0))
    conn = store.connect(":memory:")
    try:
        seed(conn, extra_treatments=[hole_meal])
        row = next(r for r in postprandial.compute(conn) if r.treatment_id == "hopeless-meal")
    finally:
        conn.close()

    assert row.insufficient_data is True
    assert row.window_present == 0
    assert row.window_n == 0
    assert row.window_coverage_pct == 0.0
    assert row.baseline_n == 0
    assert set(row.reasons) == {
        "coverage_below_min", "n_below_min", "baseline_missing", "gap_in_window",
    }
    assert row.baseline_mean is None
    assert row.iauc_mgdl_min is None
    assert row.peak_delta is None
    assert row.peak_sgv is None
    assert row.peak_utc_ms is None


def test_a_thirty_five_minute_pause_inside_the_window_refuses_the_number():
    """Coverage 76 % and n = 19 pass the gate — only the gap rule catches the hole."""
    meal_ms = local_ms(2026, 11, 10, 8, 5)
    full = []
    for index in range(25):
        # Drop readings 08:40..09:05 inclusive: 6 absent, a 35-min pause 08:35 -> 09:10.
        stamp = meal_ms + index * CADENCE_MS
        if meal_ms + 35 * 60_000 <= stamp <= meal_ms + 60 * 60_000:
            continue
        full.append(reading(f"w{index:02d}", stamp, 120 + index))
    readings = series(meal_ms - 15 * 60_000, [100, 100, 100], prefix="b") + full
    meal = postprandial.MealEvent("m1", meal_ms, "Meal Bolus", 45.0, "test")

    row = postprandial.evaluate(readings, meal)

    assert row.window_present == 19
    assert row.window_n == 19
    assert row.window_coverage_pct == 76.0
    assert row.reasons == ("gap_in_window",)
    assert row.insufficient_data is True
    assert row.iauc_mgdl_min is None and row.peak_delta is None and row.baseline_mean is None


def test_a_missing_tail_longer_than_the_threshold_is_a_gap():
    meal_ms = local_ms(2026, 11, 10, 8, 5)
    # Readings stop at +85 min: the last 35 minutes of the 2-h window have no data.
    window = series(meal_ms, [120] * 18, prefix="w")
    readings = series(meal_ms - 15 * 60_000, [100, 100, 100], prefix="b") + window
    meal = postprandial.MealEvent("m1", meal_ms, "Meal Bolus", 45.0, "test")

    row = postprandial.evaluate(readings, meal)

    assert row.window_coverage_pct == 72.0
    assert row.reasons == ("gap_in_window",)
    assert row.insufficient_data is True


# --- the gate ----------------------------------------------------------------------


def test_under_the_gate_emits_insufficient_and_no_number():
    meal_ms = local_ms(2026, 11, 10, 8, 5)
    # Ten readings in the window: coverage 40 %, n = 10 < 12.
    readings = series(meal_ms - 15 * 60_000, [100, 100, 100], prefix="b") + series(
        meal_ms, [120] * 10, prefix="w"
    )
    meal = postprandial.MealEvent("m1", meal_ms, "Meal Bolus", 45.0, "test")

    row = postprandial.evaluate(readings, meal)

    assert row.window_coverage_pct == 40.0
    assert row.window_n == 10
    # The readings also stop at +45 min, so the final 75 minutes are a missing tail — a gap.
    assert row.reasons == ("coverage_below_min", "n_below_min", "gap_in_window")
    assert row.insufficient_data is True
    assert row.baseline_mean is None
    assert row.iauc_mgdl_min is None
    assert row.peak_delta is None
    assert row.peak_sgv is None
    assert row.peak_local is None
    assert row.baseline_n == 3


def test_exclusions_can_close_the_n_half_of_the_gate_at_full_coverage():
    meal_ms = local_ms(2026, 11, 10, 8, 5)
    base = series(meal_ms - 15 * 60_000, [100, 100, 100], prefix="b")
    window = series(meal_ms, [120] * 25, prefix="w")
    # All 25 readings are present (100 % coverage) but 15 are excluded: n = 10 < 12.
    excluded = frozenset(r.entry_id for r in window[:15])
    meal = postprandial.MealEvent("m1", meal_ms, "Meal Bolus", 45.0, "test")

    row = postprandial.evaluate(base + window, meal, excluded=excluded)

    assert row.window_present == 25
    assert row.window_coverage_pct == 100.0
    assert row.window_n == 10
    assert row.reasons == ("n_below_min",)
    assert row.insufficient_data is True
    assert row.baseline_mean is None
    assert row.iauc_mgdl_min is None and row.peak_delta is None


def test_a_warmup_baseline_is_missing_rather_than_guessed():
    """A meal at 00:40 on the warmup day: readings start at 02:05, so no baseline exists."""
    early = treatment("warmup-meal", local_ms(2026, 11, 12, 0, 40))
    conn = store.connect(":memory:")
    try:
        seed(conn, extra_treatments=[early])
        rows = {r.treatment_id: r for r in postprandial.compute(conn)}
    finally:
        conn.close()

    row = rows["warmup-meal"]
    assert row.insufficient_data is True
    assert row.baseline_n == 0
    assert "baseline_missing" in row.reasons
    assert "coverage_below_min" in row.reasons
    assert row.baseline_mean is None
    assert row.iauc_mgdl_min is None


# --- exclusions and imports --------------------------------------------------------


def test_compression_readings_are_excluded_from_the_numbers_but_not_deleted():
    """A meal at the compression dip: 8 excluded readings, 17 analysed, all 288 still stored."""
    meal_ms = local_ms(2026, 11, 13, 2, 45)
    compression_meal = treatment("compression-meal", meal_ms)
    conn = store.connect(":memory:")
    try:
        seed(conn, extra_treatments=[compression_meal])
        flag_set = flags.compute(conn)
        rows = {r.treatment_id: r for r in postprandial.compute(conn, flag_set=flag_set)}
        stored = conn.execute("SELECT count(*) FROM entries_raw").fetchone()[0]
    finally:
        conn.close()

    row = rows["compression-meal"]
    assert row.window_present == 25
    assert row.window_n == 17, "8 compression readings must leave the statistics"
    assert row.window_coverage_pct == 100.0, "exclusion is a value problem, not presence"
    assert row.insufficient_data is False
    assert stored == 288 + 216 + 263 + 288, "flags annotate; nothing is deleted"

    # Re-derive from the fixture with the compression episode removed by clock.
    excluded_clock = {
        d["date"]
        for d in load("entries_compression_day.json")
        if "2026-11-13T02:45" <= d["dateString"][:16] <= "2026-11-13T03:20"
    }
    assert len(excluded_clock) == 8
    entries = {r["date"]: r["sgv"] for r in load("entries_compression_day.json")}
    baseline = [v for k, v in entries.items() if meal_ms - BASELINE_MS <= k < meal_ms]
    baseline_mean = round(sum(baseline) / len(baseline), 1)
    window = sorted(
        (k, v) for k, v in entries.items()
        if meal_ms <= k <= meal_ms + RESPONSE_MS and k not in excluded_clock
    )
    assert len(window) == 17
    iauc = sum(
        0.5 * (
            max(a[1] - baseline_mean, 0.0) + max(b[1] - baseline_mean, 0.0)
        ) * ((b[0] - a[0]) / 60_000)
        for a, b in zip(window, window[1:], strict=False)
    )
    assert row.baseline_mean == baseline_mean
    assert row.iauc_mgdl_min == round(iauc, 1)


def test_importing_the_csv_over_the_gap_day_changes_nothing():
    hole_meal = treatment("hole-meal", local_ms(2026, 11, 11, 5, 0))
    conn = store.connect(":memory:")
    try:
        seed(conn, extra_treatments=[hole_meal])
        before = [row.as_json() for row in postprandial.compute(conn)]

        importer.import_file(conn, FIXTURES / "lingo_export.csv", ingested_at=FETCHED_AT)
        assert conn.execute("SELECT count(*) FROM imports_raw").fetchone()[0] == 288

        after = [row.as_json() for row in postprandial.compute(conn)]
    finally:
        conn.close()

    assert before == after, "an offline CSV must never enter a live postprandial metric"
    hole = next(row for row in after if row["treatment_id"] == "hole-meal")
    assert hole["insufficient_data"] is True
    assert hole["window_present"] == 0
    assert hole["iauc_mgdl_min"] is None


# --- determinism, CLI and wording --------------------------------------------------


def test_the_cli_prints_byte_identical_json_twice_and_stamps_the_code_version(tmp_path, capsys):
    path = tmp_path / "mirror.sqlite"
    conn = store.connect(path)
    try:
        seed(conn)
    finally:
        conn.close()

    assert postprandial.main(["--db", str(path)]) == 0
    first = capsys.readouterr().out
    assert postprandial.main(["--db", str(path)]) == 0
    second = capsys.readouterr().out
    assert first == second

    payload = json.loads(first)
    assert payload["code_version"] == store.CODE_VERSION
    assert payload["baseline"]["window_minutes"] == 15
    assert payload["response"]["window_minutes"] == 120
    assert payload["response"]["expected_readings"] == 25
    assert payload["min_n"] == 12
    assert payload["min_coverage_pct"] == 70.0
    assert payload["meal_event_types"] == ["meal bolus", "carb correction"]
    assert len(payload["meals"]) == 5
    assert {row["code_version"] for row in payload["meals"]} == {store.CODE_VERSION}


def test_an_empty_mirror_has_no_meals_and_no_error(tmp_path, capsys):
    path = tmp_path / "empty.sqlite"
    conn = store.connect(path)
    try:
        store.apply_migrations(conn)
    finally:
        conn.close()

    assert postprandial.main(["--db", str(path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["meals"] == []
    assert postprandial.main(["--db", str(path), "--format", "text"]) == 0
    assert "no meal treatments" in capsys.readouterr().out

    missing = tmp_path / "nope.sqlite"
    assert postprandial.main(["--db", str(missing)]) == 2


def test_the_text_output_is_descriptive_and_names_every_meal(tmp_path, capsys):
    path = tmp_path / "mirror.sqlite"
    conn = store.connect(path)
    try:
        seed(conn)
    finally:
        conn.close()

    assert postprandial.main(["--db", str(path), "--format", "text"]) == 0
    text = capsys.readouterr().out
    assert "2026-11-10T08:05" in text
    assert "2026-11-12T08:05" in text
    assert "mg/dL*min" in text
    lowered = text.lower()
    for banned in ("you should", "diagnos", "insulin", "dose", "good", "bad", "recommend"):
        assert banned not in lowered


def test_meal_event_type_matching_is_case_and_whitespace_tolerant():
    when = local_ms(2026, 11, 10, 8, 5)
    variants = [
        treatment("m1", when, " meal bolus ", 45.0),
        treatment("m2", when + 60_000, "CARB CORRECTION", 20.0),
        treatment("m3", when + 120_000, "Note", None),
        treatment("m4", when + 180_000, "Sensor Start", None),
    ]
    conn = store.connect(":memory:")
    try:
        seed(conn, extra_treatments=variants)
        ids = [row.treatment_id for row in postprandial.compute(conn)]
    finally:
        conn.close()

    assert "m1" in ids and "m2" in ids
    assert "m3" not in ids and "m4" not in ids
    assert len(ids) == 7


class _ClockTrap(RealDatetime):
    """A ``datetime`` whose clock reads fail; ``fromtimestamp`` still works."""

    @classmethod
    def now(cls, tz=None):
        raise AssertionError("postprandial read the wall clock (datetime.now)")

    @classmethod
    def today(cls):
        raise AssertionError("postprandial read the wall clock (datetime.today)")

    @classmethod
    def utcnow(cls):
        raise AssertionError("postprandial read the wall clock (datetime.utcnow)")


def _refuse_clock(*args, **kwargs):
    raise AssertionError("postprandial read the wall clock (time.time)")


def test_the_helper_reads_no_clock(monkeypatch):
    conn = store.connect(":memory:")
    try:
        seed(conn)
        baseline = json.dumps([row.as_json() for row in postprandial.compute(conn)], sort_keys=True)

        monkeypatch.setattr(postprandial, "datetime", _ClockTrap)
        monkeypatch.setattr(time, "time", _refuse_clock)
        monkeypatch.setattr(time, "time_ns", _refuse_clock)

        after = json.dumps([row.as_json() for row in postprandial.compute(conn)], sort_keys=True)
    finally:
        conn.close()

    assert after == baseline


@pytest.mark.parametrize("event_type", ["Meal Bolus", "Carb Correction"])
def test_both_documented_meal_event_types_are_measured(event_type):
    when = local_ms(2026, 11, 10, 8, 5)
    conn = store.connect(":memory:")
    try:
        seed(conn, extra_treatments=[treatment("only-meal", when, event_type, 45.0)])
        rows = [r for r in postprandial.compute(conn) if r.treatment_id == "only-meal"]
    finally:
        conn.close()

    assert len(rows) == 1
    assert rows[0].event_type == event_type
    assert rows[0].insufficient_data is False
    assert rows[0].window_n == 25
