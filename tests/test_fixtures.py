"""M3-T1 — the fixtures are the specification, so they get asserted, not assumed.

Four properties are pinned here:

* **Provenance** — the committed bytes are exactly what ``scripts/make_fixtures.py``
  produces today. A hand-edited fixture, a stray key, or a change to the generator without
  regenerating fails the build. This is also the determinism test for generation itself.
* **Contract** — every payload is shaped like the Nightscout API rows the PRD names, with
  UTC epoch-ms sort keys and local display strings that describe the same instant.
* **The shapes the code must handle** — a real hole (no rows, no fill), a warmup dated by
  a treatment, a night-time compression dip with nothing missing, and a CSV that covers the
  live hole so that any accidental union would be caught.
* **The prohibitions** — no zero or interpolated glucose value exists anywhere in the
  fixtures; a blank in the CSV stays blank; a delta is never computed across a hole.

Numbers asserted below are read from the committed files, not from the generator, so a
change in the generator must also be a deliberate change here and in ``fixtures/README.md``.
"""

from __future__ import annotations

import json
import re
import statistics
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
GENERATOR = REPO_ROOT / "scripts" / "make_fixtures.py"

LOCAL = timezone(timedelta(hours=-6))
CADENCE_MS = 300_000
SAMPLES_PER_DAY = 288

ENTRY_FILES = (
    "entries_clean_day.json",
    "entries_gap_day.json",
    "entries_warmup_day.json",
    "entries_compression_day.json",
    "entries_sparse_day.json",
)
EXPECTED_FILES = {
    *ENTRY_FILES,
    "treatments_sensor_start.json",
    "treatments_meals.json",
    "lingo_export.csv",
    "README.md",
}

CONTRACT_FIELDS = {
    "_id",
    "sgv",
    "date",
    "dateString",
    "type",
    "direction",
    "device",
    "delta",
}

DIRECTIONS = {
    "DoubleUp",
    "SingleUp",
    "FortyFiveUp",
    "Flat",
    "FortyFiveDown",
    "SingleDown",
    "DoubleDown",
    "NOT COMPUTED",
}


def load(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def clock(row: dict) -> str:
    """Local wall clock of a row, ``HH:MM`` — the fixtures are all in standard time."""
    return row["dateString"][11:16]


def times(rows: list[dict]) -> list[str]:
    return [clock(row) for row in rows]


def mean_between(rows: list[dict], start: str, end: str) -> float:
    return statistics.mean(row["sgv"] for row in rows if start <= clock(row) < end)


# --- provenance --------------------------------------------------------------


def test_fixture_directory_is_exactly_the_documented_set():
    present = {path.name for path in FIXTURES.iterdir()}
    unexpected = present ^ EXPECTED_FILES
    assert present == EXPECTED_FILES, f"unexpected/missing fixture files: {unexpected}"


def test_committed_fixtures_are_byte_identical_to_a_fresh_generation(tmp_path):
    """Determinism and provenance in one assertion: no clock, no randomness, no drift."""
    subprocess.run(
        [sys.executable, str(GENERATOR), "--out", str(tmp_path)],
        check=True,
        capture_output=True,
        timeout=120,
    )
    generated = {path.name for path in tmp_path.iterdir()}
    assert generated == EXPECTED_FILES - {"README.md"}
    for name in sorted(generated):
        assert (FIXTURES / name).read_bytes() == (tmp_path / name).read_bytes(), (
            f"{name} differs from a fresh generation — regenerate with "
            "`python3 scripts/make_fixtures.py` instead of editing it"
        )


def test_readme_documents_every_fixture_and_the_generator():
    text = (FIXTURES / "README.md").read_text(encoding="utf-8")
    for name in EXPECTED_FILES - {"README.md"}:
        assert name in text, f"fixtures/README.md does not describe {name}"
    assert "scripts/make_fixtures.py" in text
    assert "synthetic" in text.lower()


# --- the Nightscout contract -------------------------------------------------


@pytest.mark.parametrize("name", ENTRY_FILES)
def test_payload_conforms_to_the_entry_contract(name):
    rows = load(name)
    assert rows, f"{name} is empty"
    for row in rows:
        extra = set(row) ^ CONTRACT_FIELDS
        assert set(row) == CONTRACT_FIELDS, f"{name}: unexpected fields {extra}"
        assert isinstance(row["sgv"], int) and not isinstance(row["sgv"], bool)
        assert 40 <= row["sgv"] <= 400, f"{name}: implausible sgv {row['sgv']}"
        assert row["type"] == "sgv"
        assert row["direction"] in DIRECTIONS
        assert isinstance(row["device"], str) and row["device"]
        assert row["delta"] is None or isinstance(row["delta"], int)


@pytest.mark.parametrize("name", ENTRY_FILES)
def test_ids_are_unique_objectid_shaped_and_stable(name):
    rows = load(name)
    ids = [row["_id"] for row in rows]
    assert len(set(ids)) == len(ids), f"{name}: duplicate _id"
    for value in ids:
        assert re.fullmatch(r"[0-9a-f]{24}", value), f"{name}: malformed _id {value}"
    # The first four bytes are the epoch seconds, as in a real ObjectId.
    for row in rows:
        assert row["_id"][:8] == f"{row['date'] // 1000:08x}"


@pytest.mark.parametrize("name", ENTRY_FILES)
def test_each_row_carries_utc_epoch_ms_and_an_agreeing_local_string(name):
    for row in load(name):
        assert isinstance(row["date"], int)
        assert row["date"] % 1000 == 0
        parsed = datetime.fromisoformat(row["dateString"])
        assert parsed.utcoffset() == timedelta(hours=-6), "local rendering must be explicit"
        assert int(parsed.timestamp() * 1000) == row["date"]
        assert row["dateString"].endswith("-06:00")


@pytest.mark.parametrize("name", ENTRY_FILES)
def test_rows_are_strictly_ordered_in_time(name):
    stamps = [row["date"] for row in load(name)]
    assert stamps == sorted(stamps)
    assert len(set(stamps)) == len(stamps)


@pytest.mark.parametrize("name", ENTRY_FILES)
def test_deltas_are_only_computed_between_adjacent_samples(name):
    """A delta is a 5-minute slope. Across a hole it would be an invented one."""
    rows = load(name)
    assert rows[0]["delta"] is None and rows[0]["direction"] == "NOT COMPUTED"
    for previous, current in zip(rows, rows[1:], strict=False):
        adjacent = current["date"] - previous["date"] == CADENCE_MS
        if adjacent:
            assert current["delta"] == current["sgv"] - previous["sgv"]
        else:
            assert current["delta"] is None, "delta computed across a gap"
            assert current["direction"] == "NOT COMPUTED"


@pytest.mark.parametrize("name", ENTRY_FILES)
def test_directions_follow_the_nightscout_thresholds(name):
    def expected(delta: int) -> str:
        if delta <= -3.5:
            return "DoubleDown"
        if delta <= -2:
            return "SingleDown"
        if delta <= -1:
            return "FortyFiveDown"
        if delta < 1:
            return "Flat"
        if delta < 2:
            return "FortyFiveUp"
        if delta < 3:
            return "SingleUp"
        return "DoubleUp"

    for row in load(name):
        if row["delta"] is None:
            continue
        assert row["direction"] == expected(row["delta"])


# --- the clean day -----------------------------------------------------------


def test_clean_day_is_complete_and_has_no_low():
    rows = load("entries_clean_day.json")
    assert len(rows) == SAMPLES_PER_DAY
    spacings = {
        row["date"] - previous["date"]
        for previous, row in zip(rows, rows[1:], strict=False)
    }
    assert spacings == {CADENCE_MS}
    assert all(row["sgv"] >= 70 for row in rows)
    # A day that never leaves range would make time-above-range structurally zero.
    assert 1 <= sum(row["sgv"] > 180 for row in rows) <= 30
    assert len({row["direction"] for row in rows}) >= 4, "a flat line is not a plausible day"


# --- the gap day -------------------------------------------------------------


def test_gap_day_has_one_six_hour_hole_and_no_rows_inside_it():
    rows = load("entries_gap_day.json")
    assert len(rows) == 216
    assert len(rows) / SAMPLES_PER_DAY * 100 == 75.0

    holes = [
        (previous["date"], current["date"])
        for previous, current in zip(rows, rows[1:], strict=False)
        if current["date"] - previous["date"] != CADENCE_MS
    ]
    assert len(holes) == 1, "the gap fixture must contain exactly one hole"
    gap_start, gap_end = holes[0]
    assert gap_end - gap_start == 6 * 60 * 60 * 1000 + CADENCE_MS  # 01:55 -> 08:00

    start_clock = datetime.fromtimestamp(gap_start / 1000, LOCAL).strftime("%H:%M")
    end_clock = datetime.fromtimestamp(gap_end / 1000, LOCAL).strftime("%H:%M")
    assert (start_clock, end_clock) == ("01:55", "08:00")

    absent = (gap_end - gap_start) // CADENCE_MS - 1
    assert absent == 72
    inside = [row for row in rows if gap_start < row["date"] < gap_end]
    assert inside == [], "a row was written into the hole"
    assert len(rows) + absent == SAMPLES_PER_DAY


def test_gap_day_neighbours_are_not_the_ends_of_a_drawn_line():
    """Guards against interpolation: the values either side of the hole are unrelated."""
    rows = load("entries_gap_day.json")
    before = next(row for row in rows if clock(row) == "01:55")
    after = next(row for row in rows if clock(row) == "08:00")
    assert after["delta"] is None
    # A straight line through six hours of dinner and dawn would land near the last value;
    # the real neighbours differ, which is what makes the hole informative.
    assert after["sgv"] != before["sgv"]


# --- the warmup day ----------------------------------------------------------


def test_warmup_window_is_dated_by_a_sensor_start_treatment():
    (event,) = load("treatments_sensor_start.json")
    assert event["eventType"] == "Sensor Start"
    assert event["created_at"] == "2026-11-12T00:00:00.000-06:00"
    assert event["date"] == int(datetime(2026, 11, 12, tzinfo=LOCAL).timestamp() * 1000)


def test_meal_treatments_fixture_is_well_formed_and_includes_one_note():
    rows = load("treatments_meals.json")
    assert len(rows) == 6
    fields = {"_id", "eventType", "created_at", "date", "carbs", "notes", "enteredBy"}
    ids = [row["_id"] for row in rows]
    assert len(set(ids)) == len(ids)
    for row in rows:
        assert set(row) == fields
        assert re.fullmatch(r"[0-9a-f]{24}", row["_id"])
        assert row["enteredBy"] == "fixture"
        parsed = datetime.fromisoformat(row["created_at"])
        assert parsed.utcoffset() == timedelta(hours=-6)
        assert int(parsed.timestamp() * 1000) == row["date"]

    meals = [row for row in rows if row["eventType"] in ("Meal Bolus", "Carb Correction")]
    notes = [row for row in rows if row["eventType"] == "Note"]
    assert len(meals) == 5
    assert len(notes) == 1
    assert all(row["carbs"] > 0 for row in meals)
    assert notes[0]["carbs"] is None
    assert {row["eventType"] for row in meals} == {"Meal Bolus", "Carb Correction"}
    assert [row["created_at"][:16] for row in meals] == [
        "2026-11-10T08:05", "2026-11-10T12:20", "2026-11-10T18:30",
        "2026-11-11T12:20", "2026-11-12T08:05",
    ]


def test_warmup_day_reports_nothing_during_the_two_hour_warmup():
    rows = load("entries_warmup_day.json")
    assert len(rows) == 263
    assert len(rows) / SAMPLES_PER_DAY * 100 == pytest.approx(91.3, abs=0.05)
    assert rows[0]["dateString"] == "2026-11-12T02:05:00.000-06:00"
    assert not [row for row in rows if clock(row) < "02:05"]
    warmup_end = int(datetime(2026, 11, 12, 2, 0, tzinfo=LOCAL).timestamp() * 1000)
    assert rows[0]["date"] > warmup_end


def test_warmup_day_settles_back_towards_the_reference_day():
    """The artefact is real in the fixture and decays; the flag rule has something to see."""
    warmup = load("entries_warmup_day.json")
    clean = load("entries_clean_day.json")
    deltas = {
        window: mean_between(warmup, *window) - mean_between(clean, *window)
        for window in (("02:05", "04:00"), ("04:00", "06:00"), ("06:00", "08:00"))
    }
    assert deltas[("02:05", "04:00")] > 10, "warmup readings are not distinguishable"
    assert deltas[("02:05", "04:00")] > deltas[("04:00", "06:00")] > deltas[("06:00", "08:00")]
    assert deltas[("06:00", "08:00")] < 10


# --- the compression day -----------------------------------------------------


def test_compression_day_dip_is_night_time_sharp_and_recovers():
    rows = load("entries_compression_day.json")
    assert len(rows) == SAMPLES_PER_DAY
    spacings = {
        row["date"] - previous["date"]
        for previous, row in zip(rows, rows[1:], strict=False)
    }
    assert spacings == {CADENCE_MS}

    lows = [row for row in rows if row["sgv"] < 70]
    assert len(lows) == 4, "one dip, not a low trend"
    assert all("02:30" <= clock(row) < "04:00" for row in lows), "the dip must be overnight"

    nadir = min(rows, key=lambda row: row["sgv"])
    assert clock(nadir) == "03:00" and nadir["sgv"] == 48
    by_clock = {clock(row): row["sgv"] for row in rows}
    assert by_clock["02:45"] - nadir["sgv"] >= 40, "the fall is not sharp"
    assert by_clock["03:30"] >= by_clock["02:45"] - 5, "the dip does not recover"

    # Nothing was removed to make the dip: a compression artefact is a value problem.
    assert len(rows) == SAMPLES_PER_DAY


def test_only_the_compression_day_contains_a_reading_below_seventy():
    for name in ENTRY_FILES:
        has_low = any(row["sgv"] < 70 for row in load(name))
        assert has_low is (name == "entries_compression_day.json"), name


# --- the sparse day (M5-T5) ---------------------------------------------------

def test_sparse_day_is_just_under_the_coverage_floor_with_an_8_hour_hole():
    rows = load("entries_sparse_day.json")
    assert len(rows) == 192
    assert len(rows) / SAMPLES_PER_DAY * 100 == pytest.approx(66.7, abs=0.05)
    assert len(rows) >= 12, "n stays above the 12-reading floor: coverage is the failing half"

    holes = [
        (previous["date"], current["date"])
        for previous, current in zip(rows, rows[1:], strict=False)
        if current["date"] - previous["date"] != CADENCE_MS
    ]
    assert len(holes) == 1, "the sparse fixture must contain exactly one hole"
    gap_start, gap_end = holes[0]
    start_clock = datetime.fromtimestamp(gap_start / 1000, LOCAL).strftime("%H:%M")
    end_clock = datetime.fromtimestamp(gap_end / 1000, LOCAL).strftime("%H:%M")
    assert (start_clock, end_clock) == ("07:55", "16:00")

    inside = [row for row in rows if gap_start < row["date"] < gap_end]
    assert inside == [], "a row was written into the hole"
    absent = (gap_end - gap_start) // CADENCE_MS - 1
    assert absent == 96
    assert len(rows) + absent == SAMPLES_PER_DAY

    # Both neighbours of the hole are real values and carry no invented slope across it.
    before = next(row for row in rows if clock(row) == "07:55")
    after = next(row for row in rows if clock(row) == "16:00")
    assert after["delta"] is None and after["direction"] == "NOT COMPUTED"
    assert after["sgv"] != before["sgv"]


def test_sparse_day_is_the_same_series_model_as_the_clean_day():
    """Only presence differs from the clean day — the values come from the same model."""
    sparse = {clock(row): row["sgv"] for row in load("entries_sparse_day.json")}
    clean = {clock(row): row["sgv"] for row in load("entries_clean_day.json")}
    assert len(sparse) == 192
    assert all(sparse[clock_name] == clean[clock_name] for clock_name in sparse)
    assert all(clock_name not in sparse for clock_name in ("08:00", "12:00", "15:55"))
    assert len(clean) == SAMPLES_PER_DAY


# --- the CSV -----------------------------------------------------------------


def csv_rows() -> list[tuple[str, str]]:
    lines = (FIXTURES / "lingo_export.csv").read_text(encoding="utf-8").splitlines()
    assert lines[0] == "Timestamp,Glucose (mg/dL)"
    pairs = []
    for line in lines[1:]:
        stamp, _, glucose = line.partition(",")
        pairs.append((stamp, glucose))
    return pairs


def test_csv_is_a_five_minute_day_with_two_documented_blanks():
    rows = csv_rows()
    assert len(rows) == SAMPLES_PER_DAY
    stamps = [stamp for stamp, _ in rows]
    assert stamps[0] == "2026-11-11 00:00"
    assert stamps[-1] == "2026-11-11 23:55"
    parsed = [datetime.strptime(stamp, "%Y-%m-%d %H:%M") for stamp in stamps]
    assert {b - a for a, b in zip(parsed, parsed[1:], strict=False)} == {timedelta(minutes=5)}

    blanks = [stamp for stamp, glucose in rows if glucose == ""]
    assert blanks == ["2026-11-11 14:35", "2026-11-11 14:40"], (
        "a blank must stay blank: a 0 here would be a fabricated reading"
    )
    values = [int(glucose) for _, glucose in rows if glucose]
    assert len(values) == SAMPLES_PER_DAY - 2
    assert all(value > 0 for value in values), "a zero-filled row reached the CSV"
    assert 40 <= min(values) and max(values) <= 400


def test_csv_covers_the_live_hole_so_a_union_would_be_caught():
    """The anti-join fixture: the import closes six hours the live series is missing."""
    rows = csv_rows()
    csv_stamps = [stamp[11:16] for stamp, _ in rows]
    live = load("entries_gap_day.json")
    live_stamps = times(live)

    csv_in_hole = [stamp for stamp in csv_stamps if "02:00" <= stamp < "08:00"]
    live_in_hole = [stamp for stamp in live_stamps if "02:00" <= stamp < "08:00"]
    assert len(csv_in_hole) == 72
    assert live_in_hole == []
    assert len(csv_stamps) > len(live_stamps)

    # A union of the two would take 2026-11-11 from 75.0% to 100.0% coverage and close a
    # six-hour hole — the exact failure the "never join imports_raw" invariant names.
    union = set(csv_stamps) | set(live_stamps)
    assert len(union) / SAMPLES_PER_DAY * 100 == 100.0

    # The two series are not the same series: every valued CSV row differs from the live
    # reading at the same minute, so a union is detectable by value as well as by count.
    live_by_stamp = {clock(row): row["sgv"] for row in live}
    shared = [
        (stamp[11:16], int(glucose))
        for stamp, glucose in rows
        if glucose and stamp[11:16] in live_by_stamp
    ]
    assert len(shared) == len(live) - 2, "the CSV must overlap the live day, not replace it"
    assert all(value != live_by_stamp[stamp] for stamp, value in shared)


def test_csv_timestamps_are_local_wall_clock_without_an_offset():
    """The importer must attach America/Chicago explicitly — this is what it must parse."""
    for stamp, _ in csv_rows()[:3]:
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", stamp)
        assert "T" not in stamp and "+" not in stamp and "Z" not in stamp
