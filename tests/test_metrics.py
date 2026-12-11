"""M4-T1 — ``metrics_daily``: the day's numbers, the coverage gate, and what is left out.

The fixtures are the specification, so the expected values here are derived two ways: pinned
as literals (a change to the formula fails the build loudly) and recomputed from the raw
fixture JSON with three lines of plain Python in the test (a change to the *loader* fails the
build too). Neither path shares code with the module under test.

What is pinned:

* a complete day produces mean, TIR/TBR/TAR, CV%, GMI, coverage and a gap count;
* a 6-hour hole is one gap, 216 readings of 288, and no fabricated row anywhere in it;
* a day under the gate (50% coverage, and n < min_n) emits ``insufficient_data`` and no
  number — and the schema agrees, so the row is not merely a convention;
* ``imports_raw`` never contributes: a full CSV day over a live hole leaves the hole intact;
* meter and calibration rows do not enter the time-in-range denominator;
* the compression dip leaves the statistics as one flagged episode, and its readings stay in
  the raw table (a flag annotates; nothing deletes);
* a dark day between two live ones still gets a row, with n = 0;
* a rebuild is idempotent and the JSON is byte-identical across runs (no clock, no dict
  order).
"""

from __future__ import annotations

import json
import sqlite3
import statistics
from pathlib import Path

import pytest

from glucoseledger import cli, importer, ingest, metrics, store

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"

CLEAN = json.loads((FIXTURES / "entries_clean_day.json").read_text(encoding="utf-8"))
GAP = json.loads((FIXTURES / "entries_gap_day.json").read_text(encoding="utf-8"))
WARMUP = json.loads((FIXTURES / "entries_warmup_day.json").read_text(encoding="utf-8"))
COMPRESSION = json.loads(
    (FIXTURES / "entries_compression_day.json").read_text(encoding="utf-8")
)

#: Supplied by the caller, as the ETL does: nothing under test reads a clock.
FETCHED_AT = 1_765_000_000_000


# --- harness -----------------------------------------------------------------------


@pytest.fixture()
def conn(tmp_path):
    connection = store.connect(tmp_path / "mirror.sqlite")
    store.apply_migrations(connection)
    try:
        yield connection
    finally:
        connection.close()


def load(connection: sqlite3.Connection, rows) -> None:
    """Mirror fixture rows through the real writer, so the schema's rules apply."""
    ingest.write_entries(connection, rows, fetched_at=FETCHED_AT)


def only(values) -> tuple[int, float, float]:
    """``(n, mean, sd)`` straight from the fixture values — the independent path."""
    return len(values), sum(values) / len(values), statistics.stdev(values)


# --- the numbers --------------------------------------------------------------------


def test_clean_day_is_one_complete_row(conn):
    load(conn, CLEAN)
    days = metrics.compute_daily(conn)

    assert len(days) == 1
    row = days[0]
    assert row.date_local == "2026-11-10"
    assert row.n == 288
    assert row.coverage_pct == 100.0
    assert row.gap_count == 0
    assert row.insufficient_data is False
    assert row.code_version == store.CODE_VERSION

    assert row.mean == 124.6
    assert row.tir_pct == 97.9  # 282 of 288
    assert row.below_pct == 0.0
    assert row.above_pct == 2.1  # 6 of 288
    assert row.cv_pct == 20.3
    assert row.gmi_pct == 6.3

    # The same three numbers, re-derived from the payload rather than from SQLite.
    n, mean, sd = only([entry["sgv"] for entry in CLEAN])
    assert row.n == n
    assert row.mean == round(mean, 1)
    assert row.cv_pct == round(100.0 * sd / mean, 1)
    assert row.gmi_pct == round(3.31 + 0.02392 * mean, 1)


def test_gap_day_counts_the_hole_and_fills_nothing(conn):
    load(conn, GAP)
    (row,) = metrics.compute_daily(conn)

    assert row.date_local == "2026-11-11"
    assert row.n == 216
    assert row.coverage_pct == 75.0
    assert row.gap_count == 1
    assert row.mean == 132.4
    # Above the 70 % gate, so the day still carries its numbers — with the hole visible.
    assert row.insufficient_data is False

    (gap,) = cli.find_gaps(conn)
    assert gap["minutes"] == 365.0
    inside = conn.execute(
        "SELECT count(*) FROM entries_raw WHERE date > ? AND date < ?",
        (gap["after_utc_ms"], gap["resume_utc_ms"]),
    ).fetchone()[0]
    assert inside == 0, "a reading was written inside the hole"


def test_warmup_day_is_measured_on_what_arrived(conn):
    load(conn, WARMUP)
    (row,) = metrics.compute_daily(conn)

    assert row.date_local == "2026-11-12"
    assert row.n == 263
    assert row.coverage_pct == 91.3
    # Nothing precedes the first reading in this mirror, so there is no interval to call a gap.
    assert row.gap_count == 0
    assert row.mean == 132.1
    assert row.tir_pct == 97.3


def test_compression_day_excludes_the_dip_and_keeps_its_low_readings(conn):
    load(conn, COMPRESSION)
    (row,) = metrics.rebuild_daily(conn)

    # M4-T2's exclusion set leaves the artefactual episode out of the statistics...
    assert row.n == 280
    assert row.n_excluded == 8
    assert row.below_pct == 0.0
    # ...while coverage stays a presence measure, and every low is still in the table.
    assert row.coverage_pct == 100.0
    assert conn.execute(
        "SELECT count(*) FROM entries_raw WHERE sgv < 70"
    ).fetchone()[0] == 4
    assert conn.execute(
        "SELECT count(*) FROM quality_flags WHERE flag = 'compression_suspect'"
    ).fetchone()[0] == 8


def test_meter_and_calibration_rows_do_not_enter_the_denominator(conn):
    load(conn, CLEAN)
    meter = dict(CLEAN[100])
    meter["_id"] = "ffffffffffffffffffffffff"
    meter["type"] = "mbg"
    load(conn, [meter])

    (row,) = metrics.compute_daily(conn)
    assert row.n == 288
    assert row.coverage_pct == 100.0


# --- the gate -----------------------------------------------------------------------


def test_a_day_under_the_gate_emits_insufficient_data_and_no_number(conn):
    half = [entry for entry in CLEAN if entry["dateString"] < "2026-11-10T12"]
    load(conn, half)

    (row,) = metrics.compute_daily(conn)
    assert row.date_local == "2026-11-10"
    assert row.n == 144
    assert row.coverage_pct == 50.0
    assert row.insufficient_data is True
    assert row.mean is None
    assert row.tir_pct is None
    assert row.cv_pct is None
    assert row.gmi_pct is None

    # The row is storable, and the schema — not just this module — refuses to carry a number.
    assert metrics.write_daily(conn, (row,)) == 1
    stored = conn.execute(
        "SELECT n, coverage_pct, mean, tir_pct, insufficient_data FROM metrics_daily"
    ).fetchone()
    assert tuple(stored) == (144, 50.0, None, None, 1)


def test_an_empty_mirror_has_no_days(conn):
    assert metrics.compute_daily(conn) == ()
    assert metrics.write_daily(conn, ()) == 0
    assert conn.execute("SELECT count(*) FROM metrics_daily").fetchone()[0] == 0


def test_a_dark_day_between_two_live_ones_still_gets_a_row(conn):
    load(conn, CLEAN)  # 2026-11-10
    load(conn, COMPRESSION)  # 2026-11-13

    days = metrics.compute_daily(conn)
    assert [row.date_local for row in days] == [
        "2026-11-10",
        "2026-11-11",
        "2026-11-12",
        "2026-11-13",
    ]
    dark = days[1:3]
    for row in dark:
        assert row.n == 0
        assert row.coverage_pct == 0.0
        assert row.insufficient_data is True
        assert row.mean is None
    # The hole begins on the last live day, so that is where it is counted — once.
    assert days[0].gap_count == 1
    assert days[3].gap_count == 0


# --- imports are a different series --------------------------------------------------


def test_a_csv_import_cannot_reach_a_live_metric(conn):
    importer.import_file(conn, FIXTURES / "lingo_export.csv", ingested_at=FETCHED_AT)
    assert conn.execute("SELECT count(*) FROM imports_raw").fetchone()[0] == 288
    assert metrics.compute_daily(conn) == ()

    load(conn, GAP)
    (row,) = metrics.compute_daily(conn)
    assert row.n == 216
    assert row.coverage_pct == 75.0
    assert row.gap_count == 1


# --- determinism ---------------------------------------------------------------------


def test_two_rebuilds_produce_the_same_rows_and_the_same_json(conn):
    load(conn, CLEAN)
    load(conn, GAP)
    load(conn, WARMUP)

    first = metrics.rebuild_daily(conn)
    first_json = json.dumps([row.as_json() for row in first], sort_keys=True)
    first_rows = conn.execute(
        "SELECT * FROM metrics_daily ORDER BY date_local"
    ).fetchall()

    second = metrics.rebuild_daily(conn)
    second_json = json.dumps([row.as_json() for row in second], sort_keys=True)
    second_rows = conn.execute(
        "SELECT * FROM metrics_daily ORDER BY date_local"
    ).fetchall()

    assert first_json == second_json
    assert [tuple(row) for row in first_rows] == [tuple(row) for row in second_rows]
    assert len(first_rows) == 3


def test_the_cli_writes_only_on_request_and_prints_identical_bytes(tmp_path, capsys):
    path = tmp_path / "mirror.sqlite"
    connection = store.connect(path)
    store.apply_migrations(connection)
    load(connection, GAP)
    connection.close()

    assert metrics.main(["--db", str(path)]) == 0
    preview = capsys.readouterr().out
    payload = json.loads(preview)
    assert payload["action"] == "metrics"
    assert payload["written"] == 0
    assert [row["date_local"] for row in payload["days"]] == ["2026-11-11"]

    connection = store.connect(path, create_parents=False)
    try:
        assert connection.execute("SELECT count(*) FROM metrics_daily").fetchone()[0] == 0
    finally:
        connection.close()

    assert metrics.main(["--db", str(path), "--write"]) == 0
    written = json.loads(capsys.readouterr().out)
    assert written["written"] == 1
    assert written["days"] == payload["days"]

    connection = store.connect(path, create_parents=False)
    try:
        stored = connection.execute(
            "SELECT date_local, n, coverage_pct, gap_count FROM metrics_daily"
        ).fetchall()
    finally:
        connection.close()
    assert [tuple(row) for row in stored] == [("2026-11-11", 216, 75.0, 1)]


def test_the_text_render_is_plain_and_states_the_gate(tmp_path, capsys):
    path = tmp_path / "mirror.sqlite"
    connection = store.connect(path)
    store.apply_migrations(connection)
    load(connection, [entry for entry in CLEAN if entry["dateString"] < "2026-11-10T12"])
    load(connection, COMPRESSION)
    connection.close()

    assert metrics.main(["--db", str(path), "--format", "text"]) == 0
    text = capsys.readouterr().out

    assert "insufficient_data: no metric emitted" in text
    assert "TIR=" in text
    assert "|" not in text
    assert "2026-11-13" in text


def test_a_missing_mirror_is_an_operator_error(tmp_path, capsys):
    exit_code = metrics.main(["--db", str(tmp_path / "absent.sqlite")])
    assert exit_code == 2
    assert "no database at" in capsys.readouterr().err


# --- one definition, two readers -----------------------------------------------------


def test_status_and_metrics_share_the_gap_rule_and_the_count(conn):
    assert cli.GAP_THRESHOLD_MS == metrics.GAP_THRESHOLD_MS
    assert cli.LOCAL_TZ_NAME == metrics.LOCAL_TZ_NAME

    load(conn, GAP)
    payload = cli.status_report(conn, database=":memory:")
    days = metrics.compute_daily(conn)
    assert payload["gaps"]["count"] == sum(row.gap_count for row in days) == 1
