"""M4-T4 — the golden file: every number the fixtures must produce, pinned at once.

BUILD_PLAN M4-T4: "Golden fixtures: pin expected values for all four days, including the
flagged ones." ``tests/golden/metrics_daily.json`` holds the complete ``metrics_daily`` and
``quality_flags`` output for the four committed fixture days, mirrored into one database in
date order with the ``Sensor Start`` treatment — the shape the ETL leaves behind, not four
isolated days.

Loading them together is the point: the 2 h 10 min pause between 2026-11-11 23:55 and
2026-11-12 02:05 only exists when the days are consecutive, so the golden pins a gap count no
single-day test can see. The warmup day, the compression day and the hole are all in it; a
change to a formula, a rounding rule, an exclusion set or the gate shows up as a diff.

The assertions below are three independent readings of the same claim:

* the committed bytes are exactly what ``scripts/make_golden.py`` generates (provenance, and
  two generations agree with each other — no clock, no randomness, no dict order);
* the golden's days are exactly what the production pipeline writes for those fixtures
  (``metrics.rebuild_daily`` — the table, read back through its own JSON contract);
* the golden's numbers agree with arithmetic done here, in the test, from the fixture JSON
  with no import of the module under test — a hand derivation of mean, TIR/TBR/TAR, CV%, GMI
  and coverage for each day, with the compression episode's eight readings removed by clock.

Nothing here re-pins a value the pipeline cannot produce, and nothing is skipped: if the
golden is stale, the build fails and the fix is to regenerate (and explain the diff), never to
edit a number by hand.
"""

from __future__ import annotations

import json
import statistics
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from glucoseledger import gate, ingest, metrics, store

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
GOLDEN = REPO_ROOT / "tests" / "golden" / "metrics_daily.json"
GENERATOR = REPO_ROOT / "scripts" / "make_golden.py"

CHICAGO = ZoneInfo("America/Chicago")

#: Same stamp the generator passes the writers, so the mirrors are comparable.
FETCHED_AT = 1_765_000_000_000

ENTRY_FILES = (
    "entries_clean_day.json",
    "entries_gap_day.json",
    "entries_warmup_day.json",
    "entries_compression_day.json",
)

#: What the four fixtures must produce, as a whole. Days are consecutive from 11-10 to 11-13.
EXPECTED_DAYS = {
    "2026-11-10": {"present": 288, "n": 288, "coverage_pct": 100.0, "gap_count": 0,
                   "n_excluded": 0, "insufficient_data": False},
    "2026-11-11": {"present": 216, "n": 216, "coverage_pct": 75.0, "gap_count": 2,
                   "n_excluded": 0, "insufficient_data": False},
    "2026-11-12": {"present": 263, "n": 263, "coverage_pct": 91.3, "gap_count": 0,
                   "n_excluded": 0, "insufficient_data": False},
    "2026-11-13": {"present": 288, "n": 280, "coverage_pct": 100.0, "gap_count": 0,
                   "n_excluded": 8, "insufficient_data": False},
}

#: The compression episode as ``fixtures/README.md`` describes it: pre-dip reading through the
#: reading that recovers, inclusive. Removed here by clock, not by asking the code which rows
#: it excluded.
COMPRESSION_CLOCKS = {
    "2026-11-13": ("02:45", "03:20"),
}


def golden() -> dict:
    return json.loads(GOLDEN.read_text(encoding="utf-8"))


def load(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def by_day() -> dict[str, list[dict]]:
    """The four payloads keyed by local date. Every fixture is in standard time, so the
    ``dateString`` prefix is the local day ``America/Chicago`` names."""
    days: dict[str, list[dict]] = {}
    for name in ENTRY_FILES:
        for row in load(name):
            days.setdefault(row["dateString"][:10], []).append(row)
    return days


def mirrored() -> tuple:
    """Mirror the fixtures through the production writers and rebuild the derived layer."""
    conn = store.connect(":memory:")
    try:
        store.apply_migrations(conn)
        for name in ENTRY_FILES:
            ingest.write_entries(conn, load(name), fetched_at=FETCHED_AT)
        rows = [{**row, "carbs": None} for row in load("treatments_sensor_start.json")]
        ingest.write_treatments(conn, rows, fetched_at=FETCHED_AT)
        days = metrics.rebuild_daily(conn)
        flags = conn.execute(
            "SELECT q.entry_id, q.flag, q.detail FROM quality_flags AS q "
            "JOIN entries_raw AS e ON e._id = q.entry_id "
            "ORDER BY e.date, q.flag, q.entry_id"
        ).fetchall()
        return days, [tuple(row) for row in flags]
    finally:
        conn.close()


# --- provenance ---------------------------------------------------------------------


def test_the_committed_golden_is_what_the_generator_produces(tmp_path):
    """Provenance in one assertion: the file is generated, and generation is deterministic."""
    first, second = tmp_path / "a", tmp_path / "b"
    for target in (first, second):
        subprocess.run(
            [sys.executable, str(GENERATOR), "--out", str(target / GOLDEN.name)],
            check=True,
            capture_output=True,
            timeout=120,
        )
        assert target.joinpath(GOLDEN.name).read_bytes() == GOLDEN.read_bytes(), (
            f"{GOLDEN.name} differs from a fresh generation — regenerate with "
            "`python3 scripts/make_golden.py` and explain the diff, never edit it by hand"
        )
    assert (first / GOLDEN.name).read_bytes() == (second / GOLDEN.name).read_bytes()


def test_the_golden_documents_its_inputs_and_the_gate_it_was_measured_against():
    payload = golden()
    assert set(payload) == {"code_version", "days", "description", "flags",
                            "generated_by", "inputs"}
    assert payload["generated_by"] == "scripts/make_golden.py"

    inputs = payload["inputs"]
    assert inputs["entries"] == list(ENTRY_FILES)
    assert inputs["treatments"] == ["treatments_sensor_start.json"]
    assert inputs["local_tz"] == metrics.LOCAL_TZ_NAME == "America/Chicago"
    assert inputs["expected_readings_per_day"] == metrics.EXPECTED_READINGS_PER_DAY == 288
    # The thresholds the four days were judged by, recorded — not left to a comment.
    assert inputs["gate"]["min_n"] == gate.MIN_N
    assert inputs["gate"]["min_coverage_pct"] == gate.MIN_COVERAGE_PCT

    # A version bump changes every row's stamp, so the golden must be re-pinned deliberately.
    assert payload["code_version"] == store.CODE_VERSION


# --- the pipeline's own output -------------------------------------------------------


def test_the_golden_is_the_table_the_pipeline_writes():
    rows, flags = mirrored()
    payload = golden()

    assert [row.as_json() for row in rows] == payload["days"]
    assert flags == [
        (row["entry_id"], row["flag"], row["detail"]) for row in payload["flags"]["rows"]
    ], "quality_flags differs from the golden's flag list"


def test_all_four_days_are_pinned_including_the_flagged_ones():
    payload = golden()
    days = payload["days"]

    assert [row["date_local"] for row in days] == list(EXPECTED_DAYS)
    for row in days:
        expected = EXPECTED_DAYS[row["date_local"]]
        assert row["n"] == expected["n"]
        assert row["coverage_pct"] == expected["coverage_pct"]
        assert row["gap_count"] == expected["gap_count"]
        assert row["n_excluded"] == expected["n_excluded"]
        assert row["insufficient_data"] is False
        assert row["insufficient_reasons"] == []
        # Presence reconciles with the fixture row count; the analysed set is what is left.
        assert row["n"] + row["n_excluded"] == expected["present"]
        assert row["n"] >= gate.MIN_N
        assert row["coverage_pct"] >= gate.MIN_COVERAGE_PCT

    by_flag = payload["flags"]["by_flag"]
    assert by_flag == {
        "compression_suspect": 8,
        "gap": 2,
        "sensor_change": 1,
        "warmup": 1,
    }
    # Every flag row is one flag; ``by_flag`` is a recount of the list, not a separate claim.
    assert dict(Counter(row["flag"] for row in payload["flags"]["rows"])) == by_flag

    names = {row["flag"] for row in payload["flags"]["rows"]}
    assert names == set(store.FLAGS)

    # The flagged days are present and their markers landed where the fixtures put them:
    # the hole on the gap day, the declared warmup window, the sensor seam, the night dip.
    details = {(row["flag"], row["detail"]) for row in payload["flags"]["rows"]}
    assert ("gap", "2026-11-11T01:55/08:00") in details
    assert ("gap", "2026-11-11T23:55/2026-11-12T02:05") in details
    assert ("sensor_change", "2026-11-12T00:00") in details
    assert ("warmup", "2026-11-12T00:00/02:00") in details
    assert ("compression_suspect", "2026-11-13T02:45/03:20") in details

    # Exclusion is a value problem, never a presence one: the compression day keeps 100 %
    # coverage while eight of its readings leave the statistics.
    compression = days[3]
    assert compression["coverage_pct"] == 100.0
    assert compression["n_excluded"] == payload["flags"]["excluded"] == 8


# --- the same numbers, derived in the test -------------------------------------------


@pytest.mark.parametrize("local_day", list(EXPECTED_DAYS))
def test_each_pinned_day_agrees_with_a_hand_derivation(local_day):
    rows = by_day()[local_day]
    window = COMPRESSION_CLOCKS.get(local_day)

    def in_episode(row: dict) -> bool:
        clock = row["dateString"][11:16]
        return window is not None and window[0] <= clock <= window[1]

    values = [row["sgv"] for row in rows if not in_episode(row)]
    present, n = len(rows), len(values)
    mean = sum(values) / n
    below = sum(1 for value in values if value < 70)
    above = sum(1 for value in values if value > 180)
    in_range = n - below - above

    row = next(day for day in golden()["days"] if day["date_local"] == local_day)
    assert row["coverage_pct"] == round(100.0 * present / 288, 1)
    assert row["n"] == n
    assert row["n_excluded"] == present - n
    assert row["mean"] == round(mean, 1)
    assert row["tir_pct"] == round(100.0 * in_range / n, 1)
    assert row["below_pct"] == round(100.0 * below / n, 1)
    assert row["above_pct"] == round(100.0 * above / n, 1)
    assert row["cv_pct"] == round(100.0 * statistics.stdev(values) / mean, 1)
    assert row["gmi_pct"] == round(3.31 + 0.02392 * mean, 1)


def test_the_gap_day_pins_the_hole_that_crosses_midnight():
    """Two pauses on the gap day: the 6 h hole, and the 2 h 10 min one into the warmup day.

    The second only exists because the days are mirrored together, and it is the reason the
    golden is a whole-table file rather than four day-local literals.
    """
    rows = {row["date_local"]: row for row in golden()["days"]}
    assert rows["2026-11-11"]["gap_count"] == 2
    assert rows["2026-11-12"]["gap_count"] == 0, "the hole is counted where it starts, once"

    bridge = [
        row for row in golden()["flags"]["rows"]
        if row["flag"] == "gap" and row["detail"].startswith("2026-11-11T23:55")
    ]
    assert len(bridge) == 1
    last_of_gap_day = max(by_day()["2026-11-11"], key=lambda row: row["date"])
    first_of_warmup_day = min(by_day()["2026-11-12"], key=lambda row: row["date"])
    assert bridge[0]["entry_id"] == last_of_gap_day["_id"]
    assert first_of_warmup_day["dateString"][11:16] == "02:05"
    # 23:55 -> 02:05 is 130 minutes: 26 expected five-minute samples that do not exist.
    assert (first_of_warmup_day["date"] - last_of_gap_day["date"]) // 60_000 == 130


def test_the_excluded_readings_are_real_fixture_rows_at_the_flagged_clock():
    """Each compression flag names a reading that exists, inside the window the detail names."""
    payload = golden()
    compression = [row for row in payload["flags"]["rows"]
                   if row["flag"] == "compression_suspect"]
    assert len(compression) == payload["flags"]["excluded"] == 8

    stamps = {
        row["_id"]: datetime.fromtimestamp(row["date"] / 1000, tz=CHICAGO)
        for row in load("entries_compression_day.json")
    }
    for flag in compression:
        instant = stamps[flag["entry_id"]]
        assert instant.strftime("%Y-%m-%dT%H:%M") >= "2026-11-13T02:45"
        assert instant.strftime("%Y-%m-%dT%H:%M") <= "2026-11-13T03:20"
    # The readings were annotated, not deleted: the raw payload still carries all 288.
    assert len(stamps) == 288
    assert sum(1 for row in load("entries_compression_day.json") if row["sgv"] < 70) == 4
