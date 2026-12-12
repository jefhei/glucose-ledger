"""M4-T3 — the data gate: one decision, both halves, and a floor that cannot be moved.

The gate is small enough to look trivial, so the tests pin the properties that make it worth
having as a module rather than a comparison in each caller:

* both halves are checked, and each failure is named — a day can be 100 % coverage and still
  have no measurable series (288 readings, all inside a warmup window);
* the boundaries are inclusive: 70.0 % and 12 readings pass, 69.9 % and 11 do not;
* the PRD floor cannot be relaxed by a caller — ``ValueError``, not a quiet number — while
  tightening is allowed;
* the refusal is also the schema's, so a caller that ignores the decision cannot store the
  row it wanted to store;
* every day ``metrics_daily`` builds agrees with the gate, and the reason travels with the
  output (JSON and text) instead of living in a comment.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from glucoseledger import gate, ingest, metrics, store

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
CHICAGO = ZoneInfo("America/Chicago")

CLEAN = json.loads((FIXTURES / "entries_clean_day.json").read_text(encoding="utf-8"))
COMPRESSION = json.loads(
    (FIXTURES / "entries_compression_day.json").read_text(encoding="utf-8")
)

FETCHED_AT = 1_765_000_000_000


@pytest.fixture()
def conn(tmp_path):
    connection = store.connect(tmp_path / "mirror.sqlite")
    store.apply_migrations(connection)
    try:
        yield connection
    finally:
        connection.close()


def warmup_only_day() -> tuple[list[dict], dict]:
    """288 readings inside one 2-hour warmup window: perfect presence, nothing analysable.

    A 15-second cadence rather than the sensor's 5-minute one, so the whole day's worth of
    readings lands inside the window. Coverage counts them all; the flag rules exclude them
    all; the gate must then refuse a number on ``n`` alone.
    """
    start = int(datetime(2026, 11, 12, tzinfo=CHICAGO).timestamp() * 1000)
    entries = [
        {
            "_id": f"aa{index:022d}",
            "sgv": 120 + (index % 7),
            "date": start + index * 15_000,
            "dateString": datetime.fromtimestamp(
                (start + index * 15_000) / 1000, tz=CHICAGO
            ).isoformat(),
            "type": "sgv",
            "direction": "Flat",
            "device": "xDrip-LimiTTer",
            "delta": 0.0,
        }
        for index in range(288)
    ]
    treatment = {
        "_id": "6af555e06c76bc537e000001",
        "eventType": "Sensor Start",
        "created_at": datetime.fromtimestamp(start / 1000, tz=CHICAGO).isoformat(),
        "date": start,
        "carbs": None,
        "notes": "sensor inserted; 2-hour warmup",
        "enteredBy": "fixture",
    }
    return entries, treatment


# --- the decision itself -------------------------------------------------------------


def test_a_covered_day_with_enough_readings_passes():
    decision = gate.evaluate(288, 100.0)
    assert decision.insufficient_data is False
    assert decision.reasons == ()
    assert decision.explain() == ""


@pytest.mark.parametrize(
    ("n", "coverage"),
    [(gate.MIN_N, gate.MIN_COVERAGE_PCT), (288, gate.MIN_COVERAGE_PCT)],
)
def test_the_boundaries_are_inclusive(n, coverage):
    """Exactly at the floor is above the gate; the PRD says ``<``, and so does the code."""
    assert gate.evaluate(n, coverage).insufficient_data is False


@pytest.mark.parametrize(
    ("n", "coverage", "expected"),
    [
        (gate.MIN_N - 1, 100.0, (gate.N_REASON,)),
        (288, gate.MIN_COVERAGE_PCT - 0.1, (gate.COVERAGE_REASON,)),
        (
            gate.MIN_N - 1,
            gate.MIN_COVERAGE_PCT - 0.1,
            (gate.COVERAGE_REASON, gate.N_REASON),
        ),
        (0, 0.0, (gate.COVERAGE_REASON, gate.N_REASON)),
    ],
)
def test_each_failed_half_is_named(n, coverage, expected):
    decision = gate.evaluate(n, coverage)
    assert decision.insufficient_data is True
    assert decision.reasons == expected
    assert len(decision.details) == len(expected)


def test_the_explanation_quotes_the_numbers_it_compared():
    decision = gate.evaluate(5, 42.0)
    assert decision.explain() == "coverage 42.0% < 70.0%; n 5 < 12"


def test_the_gate_may_be_tightened():
    stricter = gate.evaluate(100, 80.0, min_n=200, min_coverage_pct=90.0)
    assert stricter.insufficient_data is True
    assert stricter.reasons == (gate.COVERAGE_REASON, gate.N_REASON)
    assert stricter.min_n == 200
    assert stricter.min_coverage_pct == 90.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"min_coverage_pct": 69.9},
        {"min_coverage_pct": 0.0},
        {"min_n": gate.MIN_N - 1},
        {"min_n": 0},
    ],
)
def test_the_floor_cannot_be_relaxed(kwargs):
    """A caller asking for less data than the PRD allows is a bug, not a preference."""
    with pytest.raises(ValueError, match="never relaxed"):
        gate.evaluate(288, 100.0, **kwargs)


@pytest.mark.parametrize(
    ("n", "coverage"),
    [(-1, 100.0), (288, -0.1), (288, 100.1), (288.0, 100.0), (True, 100.0)],
)
def test_nonsense_inputs_are_refused(n, coverage):
    with pytest.raises(ValueError):
        gate.evaluate(n, coverage)


def test_the_json_is_fixed_key_and_repeatable():
    first = json.dumps(gate.evaluate(5, 42.0).as_json(), sort_keys=True)
    second = json.dumps(gate.evaluate(5, 42.0).as_json(), sort_keys=True)
    assert first == second
    payload = json.loads(first)
    assert payload == {
        "n": 5,
        "coverage_pct": 42.0,
        "min_n": 12,
        "min_coverage_pct": 70.0,
        "insufficient_data": True,
        "reasons": ["coverage_below_min", "n_below_min"],
        "details": ["coverage 42.0% < 70.0%", "n 5 < 12"],
    }


# --- the CLI -------------------------------------------------------------------------


def test_cli_exit_codes_carry_the_verdict(capsys):
    assert gate.main(["--n", "288", "--coverage", "100"]) == 0
    assert json.loads(capsys.readouterr().out)["insufficient_data"] is False

    assert gate.main(["--n", "11", "--coverage", "100"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["reasons"] == ["n_below_min"]

    assert gate.main(["--n", "288", "--coverage", "100", "--min-coverage", "50"]) == 2
    assert "never relaxed" in capsys.readouterr().err


# --- the gate and the metric rows agree ----------------------------------------------


def test_a_day_of_only_warmup_readings_is_fully_covered_and_still_refused(conn):
    entries, treatment = warmup_only_day()
    ingest.write_entries(conn, entries, fetched_at=FETCHED_AT)
    ingest.write_treatments(conn, [treatment], fetched_at=FETCHED_AT)

    (row,) = metrics.rebuild_daily(conn)
    assert row.n == 0
    assert row.n_excluded == 288
    assert row.coverage_pct == 100.0  # presence is perfect...
    assert row.insufficient_data is True  # ...and there is still nothing to measure
    assert row.mean is None
    # Coverage passed; only the n half failed. That distinction is the module's whole job.
    assert row.as_json()["insufficient_reasons"] == [gate.N_REASON]
    assert row.gate_decision.reasons == (gate.N_REASON,)


def test_metric_rows_and_the_gate_never_disagree(conn):
    ingest.write_entries(
        conn,
        [entry for entry in CLEAN if entry["dateString"] < "2026-11-10T12"],
        fetched_at=FETCHED_AT,
    )
    ingest.write_entries(conn, COMPRESSION, fetched_at=FETCHED_AT)

    rows = metrics.compute_daily(conn)
    assert (rows[0].date_local, rows[-1].date_local) == ("2026-11-10", "2026-11-13")
    assert {row.insufficient_data for row in rows} == {True, False}, "both branches exercised"
    for row in rows:
        decision = gate.evaluate(n=row.n, coverage_pct=row.coverage_pct)
        assert decision.insufficient_data is row.insufficient_data
        assert row.as_json()["insufficient_reasons"] == list(decision.reasons)
        if row.insufficient_data:
            assert row.mean is None and row.tir_pct is None and row.gmi_pct is None


def test_a_caller_that_ignores_the_gate_cannot_store_the_number(conn):
    """The schema is the second opinion: a hand-built row with n = 0 and a mean is refused."""
    row = metrics.DailyMetrics(date_local="2026-11-10", n=0, coverage_pct=100.0, gap_count=0)
    assert row.gate_decision.insufficient_data is True
    with pytest.raises(sqlite3.IntegrityError):
        metrics.write_daily(
            conn,
            (
                metrics.DailyMetrics(
                    date_local="2026-11-10",
                    n=0,
                    coverage_pct=100.0,
                    gap_count=0,
                    mean=124.6,
                    tir_pct=90.0,
                    below_pct=0.0,
                    above_pct=10.0,
                    cv_pct=20.0,
                    gmi_pct=6.3,
                ),
            ),
        )
    assert conn.execute("SELECT count(*) FROM metrics_daily").fetchone()[0] == 0


def test_the_text_render_names_the_failing_half(tmp_path, capsys):
    path = tmp_path / "mirror.sqlite"
    connection = store.connect(path)
    store.apply_migrations(connection)
    ingest.write_entries(
        connection,
        [entry for entry in CLEAN if entry["dateString"] < "2026-11-10T12"],
        fetched_at=FETCHED_AT,
    )
    connection.close()

    assert metrics.main(["--db", str(path), "--format", "text"]) == 0
    text = capsys.readouterr().out
    assert "insufficient_data: no metric emitted (coverage 50.0% < 70.0%)" in text
    assert "TIR=" not in text


def test_the_floor_constants_have_one_definition():
    """Three modules read these numbers; they must be the same three numbers."""
    assert gate.MIN_N == store.MIN_N == metrics.MIN_N
    assert gate.MIN_COVERAGE_PCT == store.MIN_COVERAGE_PCT
