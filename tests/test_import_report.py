"""M6-T3 — the daily-cadence import report: per-file, per-day rows, never pooled.

Every test runs against a real SQLite mirror built by the deployment's own migrations. The
report is a variant of the M5 weekly report for the import-only path: its unit of claim is
the local day inside the imported file that carried it, because a 5-minute export supports a
per-day statistic only for a day that passes the data gate and no claim at all about a day
it does not cover.

What is pinned:

* the fixture report over ``fixtures/lingo_export.csv``: one file block, one day row with the
  M6-T2 numbers (``n=286``, coverage 99.3 %, mean 126.0, TIR 97.2 % of readings, CV 20.1,
  GMI 6.3), two blanks counted ``unvalued``, six window days listed as without readings;
* the contract has no pooled window statistic — no top-level mean/TIR/TBR/TAR/CV/GMI — and
  two files (overlapping or not) stay separate blocks and separate day rows, never summed;
* the data gate: an under-coverage or under-``n`` day is emitted with ``insufficient_data``,
  null metrics and its reasons; a dark day inside a spanning file stays a dark day;
* the window frame: anchored on an explicit ``end_date`` or the last *imported* reading's
  local day (never the live series), with uncovered days listed rather than invented;
* imports_raw alone, read-only: no SQL issued here, no live table named in code (AST literal
  scan), output byte-identical whatever the live series contains, nothing written;
* no clock, no random source, no dict-order dependence; two runs and two mirrors agree;
* the versioned caveat block is pinned and rendered from the contract's own fields, and the
  rendered markdown and JSON pass the M5-T4 wording guard;
* the CLI: markdown by default, JSON contract on demand, window/end-date/source-file flags,
  exit 2 on a missing database or unknown file without creating anything, ``python -m``.
"""

from __future__ import annotations

import ast
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import date as Date
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from glucoseledger import importer, importreport, ingest, metrics, store, wording

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
CSV_PATH = FIXTURES / "lingo_export.csv"
GAP = json.loads((FIXTURES / "entries_gap_day.json").read_text(encoding="utf-8"))
CLEAN = json.loads((FIXTURES / "entries_clean_day.json").read_text(encoding="utf-8"))
CHICAGO = ZoneInfo("America/Chicago")

INGESTED_AT = 1_765_100_000_000
FETCHED_AT = 1_765_000_000_000

IMPORT_INSERT = """
INSERT INTO imports_raw
    (source_file, source, row_no, ts_local, tz, ts_utc_ms, glucose_mgdl, ingested_at)
VALUES
    (:source_file, :source, :row_no, :ts_local, :tz, :ts_utc_ms, :glucose_mgdl, :ingested_at)
"""


@pytest.fixture()
def conn(tmp_path):
    connection = store.connect(tmp_path / "mirror.sqlite")
    store.apply_migrations(connection)
    yield connection
    connection.close()


def count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])


def at(day: Date, minute: int) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=CHICAGO) + timedelta(minutes=minute)


def import_rows(
    source_file: str,
    day: Date,
    *,
    minutes: list[int],
    values: list[int | None],
    source: str = "lingo",
    first_row: int = 1,
) -> list[dict]:
    rows: list[dict] = []
    for offset, (minute, glucose) in enumerate(zip(minutes, values, strict=True)):
        when = at(day, minute)
        rows.append(
            {
                "source_file": source_file,
                "source": source,
                "row_no": first_row + offset,
                "ts_local": when.strftime("%Y-%m-%d %H:%M"),
                "tz": "America/Chicago",
                "ts_utc_ms": int(when.timestamp() * 1000),
                "glucose_mgdl": glucose,
                "ingested_at": INGESTED_AT,
            }
        )
    return rows


def insert_import(conn: sqlite3.Connection, rows: list[dict]) -> None:
    conn.executemany(IMPORT_INSERT, rows)


def full_day_values(seed: int = 0) -> list[int]:
    return [90 + (index * 7 + seed) % 100 for index in range(288)]


def full_day_rows(source_file: str, day: Date, *, seed: int = 0, **kwargs) -> list[dict]:
    return import_rows(
        source_file,
        day,
        minutes=list(range(0, 1440, 5)),
        values=full_day_values(seed=seed),
        **kwargs,
    )


def live_rows(day: Date, minutes: list[int], values: list[int]) -> list[dict]:
    entries: list[dict] = []
    for index, (minute, value) in enumerate(zip(minutes, values, strict=True)):
        when = at(day, minute)
        entries.append(
            {
                "_id": f"{index + 1:024x}",
                "sgv": value,
                "date": int(when.timestamp() * 1000),
                "dateString": when.isoformat(timespec="milliseconds"),
                "type": "sgv",
                "direction": "NOT COMPUTED",
                "device": "xDrip-LimiTTer",
                "delta": None,
            }
        )
    return entries


def table_dump(conn: sqlite3.Connection) -> list[str]:
    tables = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ).fetchall()
    ]
    return [
        json.dumps([dict(row) for row in conn.execute(f"SELECT * FROM {name} ORDER BY 1, 2")])
        for name in tables
        if name != "schema_migrations"
    ]


def initialised(tmp_path: Path, *, csv_text: str | None = None,
                source_file: str = "lingo_export.csv", seed_csv: bool = True) -> Path:
    path = tmp_path / "cli.sqlite"
    assert store.main(["init", "--db", str(path)]) == 0
    connection = store.connect(path)
    try:
        if seed_csv:
            if csv_text is None:
                importer.import_file(connection, CSV_PATH, ingested_at=INGESTED_AT)
            else:
                importer.import_text(
                    connection, csv_text, source_file=source_file, ingested_at=INGESTED_AT
                )
    finally:
        connection.close()
    return path


# --- the fixture: pinned numbers in per-day rows --------------------------------------


def test_the_fixture_report_pins_the_import_day_numbers(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    contract = importreport.compute_report(conn)

    assert contract.window_days == 7
    assert contract.window_start == "2026-11-05"
    assert contract.window_end == "2026-11-11"
    assert contract.code_version == store.CODE_VERSION
    assert contract.caveat_version == importreport.IMPORT_CAVEAT_VERSION
    assert contract.insufficient_data is False
    assert contract.days_with_metric == 1
    assert contract.days_refused == 0
    assert contract.days_with_readings == ("2026-11-11",)
    assert contract.days_without_readings == (
        "2026-11-05", "2026-11-06", "2026-11-07", "2026-11-08", "2026-11-09", "2026-11-10",
    )

    (block,) = contract.files
    assert block.source_file == "lingo_export.csv"
    assert block.exporter == "lingo"
    assert block.device == "import:lingo"
    assert block.rows_read == 288
    assert block.readings == 286
    assert block.unvalued == 2

    (row,) = block.days
    summary = row.day
    assert summary.date_local == "2026-11-11"
    assert summary.n == 286
    assert summary.n_excluded == 0
    assert summary.coverage_pct == 99.3
    assert summary.gap_count == 0
    assert summary.insufficient_data is False
    assert summary.mean == 126.0
    assert summary.tir_pct == 97.2
    assert summary.below_pct == 0.0
    assert summary.above_pct == 2.8
    assert summary.cv_pct == 20.1
    assert summary.gmi_pct == 6.3
    assert row.as_json()["source"] == "import"


def test_the_report_contract_has_no_pooled_window_statistic(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    payload = importreport.compute_report(conn).as_json()

    assert payload["kind"] == "import_report"
    assert payload["source"] == "import"
    assert payload["n_files"] == 1
    assert list(payload) == [
        "kind", "source", "window_days", "window_start", "window_end", "n_files", "files",
        "days_with_readings", "days_without_readings", "days_with_metric", "days_refused",
        "insufficient_data", "caveat_version", "caveats", "code_version",
    ]
    # A multi-day or whole-window number is exactly what a 5-minute export cannot support.
    for forbidden in (
        "mean", "tir_pct", "below_pct", "above_pct", "cv_pct", "gmi_pct",
        "n_entries", "n_analysed", "coverage_pct",
    ):
        assert forbidden not in payload, f"top-level pooled field {forbidden} present"

    (block,) = payload["files"]
    assert list(block) == [
        "source_file", "exporter", "device", "rows_read", "readings", "unvalued", "days",
    ]
    assert list(block["days"][0]) == [
        "source", "source_file", "exporter", "device", "date_local", "n", "n_excluded",
        "coverage_pct", "gap_count", "mean", "tir_pct", "below_pct", "above_pct", "cv_pct",
        "gmi_pct", "insufficient_data", "insufficient_reasons", "code_version",
    ]


def test_markdown_puts_coverage_first_then_days_then_flags_then_caveats(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    markdown = importreport.render_markdown(importreport.compute_report(conn))

    assert markdown.startswith("# GlucoseLedger import report (daily-cadence)\n")
    coverage_at = markdown.index("## Coverage")
    day_at = markdown.index("### lingo_export.csv (import:lingo)")
    flags_at = markdown.index("## Flags")
    caveats_at = markdown.index("## Caveats")
    assert coverage_at < day_at < flags_at < caveats_at
    assert "2026-11-11: n=286, coverage=99.3%, gaps=0 — mean=126.0 mg/dL" in markdown
    assert "Time in range (70-180 mg/dL): 97.2% of readings" in markdown
    assert "Days with no imported readings: 2026-11-05, 2026-11-06" in markdown
    assert "never joined with live data" in markdown
    assert "No quality flags are applied to imported rows" in markdown
    # The caveat block closes the report, verbatim, one bullet per line.
    for caveat in importreport.compute_report(conn).caveats():
        assert f"- {caveat}" in markdown


# --- per-day, per-file: never pooled ---------------------------------------------------


def test_two_files_on_the_same_day_stay_two_blocks_and_two_rows(conn):
    day = Date(2026, 11, 11)
    insert_import(conn, full_day_rows("a.csv", day, seed=1))
    insert_import(conn, full_day_rows("b.csv", day, seed=5))

    contract = importreport.compute_report(conn)

    assert [block.source_file for block in contract.files] == ["a.csv", "b.csv"]
    assert [len(block.days) for block in contract.files] == [1, 1]
    (row_a,) = contract.files[0].days
    (row_b,) = contract.files[1].days
    assert row_a.date_local == row_b.date_local == "2026-11-11"
    assert row_a.n == row_b.n == 288
    assert row_a.coverage_pct == row_b.coverage_pct == 100.0
    assert row_a.mean != row_b.mean

    # Each row is its own file's arithmetic — the same M6-T2 definition.
    for block, row in zip(contract.files, (row_a, row_b), strict=True):
        values = full_day_values(seed=1 if block.source_file == "a.csv" else 5)
        assert row.mean == round(sum(values) / 288, 1)
        assert row.tir_pct == round(
            100.0 * sum(1 for v in values if 70 <= v <= 180) / 288, 1
        )

    payload = contract.as_json()
    assert payload["n_files"] == 2
    assert payload["days_with_readings"] == ["2026-11-11"]
    assert payload["days_with_metric"] == 1
    # A pooled view would have produced 576 readings and a 200 % coverage claim.
    assert "576" not in contract.to_json()
    assert "200.0" not in contract.to_json()


def test_two_files_on_different_days_emit_two_independent_day_rows(conn):
    insert_import(conn, full_day_rows("first.csv", Date(2026, 11, 20), seed=0))
    insert_import(conn, full_day_rows("second.csv", Date(2026, 11, 21), seed=4))

    contract = importreport.compute_report(conn, window_days=3)

    assert contract.window_start == "2026-11-19"
    assert contract.window_end == "2026-11-21"
    assert contract.days_with_metric == 2
    assert contract.days_refused == 0
    assert contract.days_with_readings == ("2026-11-20", "2026-11-21")
    assert contract.days_without_readings == ("2026-11-19",)
    assert [block.days[0].mean for block in contract.files] == [
        round(sum(full_day_values(seed=0)) / 288, 1),
        round(sum(full_day_values(seed=4)) / 288, 1),
    ]
    # No top-level mean exists at all, so nothing can silently claim the pooled average.
    payload = contract.as_json()
    pooled = round(
        sum(full_day_values(seed=0) + full_day_values(seed=4)) / 576, 1
    )
    assert "mean" not in payload
    assert pooled not in [payload[k] for k in payload if isinstance(payload[k], (int, float))]


# --- the gate: a day under threshold emits no number -----------------------------------


def test_an_under_coverage_day_is_refused_and_the_report_says_so(conn):
    day = Date(2026, 11, 14)
    minutes = list(range(0, 480, 5)) + list(range(960, 1440, 5))  # 192 rows, 8 h hole
    values = full_day_values()[: len(minutes)]
    insert_import(conn, import_rows("sparse.csv", day, minutes=minutes, values=values))

    contract = importreport.compute_report(conn, window_days=1)

    (block,) = contract.files
    (row,) = block.days
    assert row.n == 192
    assert row.coverage_pct == 66.7
    assert row.gap_count == 1
    assert row.insufficient_data is True
    payload_row = row.as_json()
    for field in ("mean", "tir_pct", "below_pct", "above_pct", "cv_pct", "gmi_pct"):
        assert payload_row[field] is None
    assert payload_row["insufficient_reasons"] == ["coverage_below_min"]
    assert contract.days_with_metric == 0
    assert contract.days_refused == 1
    assert contract.days_with_readings == ("2026-11-14",)
    assert contract.days_without_readings == ()
    assert contract.insufficient_data is True

    markdown = importreport.render_markdown(contract)
    assert "insufficient_data: no metric emitted (coverage 66.7% < 70.0%)" in markdown
    assert "Time in range" not in markdown
    assert "mean=" not in markdown
    assert "days refused (insufficient_data): 1" in markdown
    assert wording.scan(markdown) == ()
    assert wording.scan(contract.to_json()) == ()


def test_an_under_n_day_is_refused_with_both_reasons(conn):
    day = Date(2026, 11, 15)
    insert_import(
        conn,
        import_rows("short.csv", day, minutes=list(range(0, 55, 5)),
                    values=[100 + index for index in range(11)]),
    )

    contract = importreport.compute_report(conn, window_days=1)

    (row,) = contract.files[0].days
    assert row.n == 11
    assert row.insufficient_data is True
    assert row.as_json()["insufficient_reasons"] == ["coverage_below_min", "n_below_min"]
    assert contract.insufficient_data is True
    markdown = importreport.render_markdown(contract)
    assert "coverage 3.8% < 70.0%; n 11 < 12" in markdown
    assert wording.scan(markdown) == ()


def test_a_dark_day_inside_a_spanning_file_is_emitted_refused(conn):
    first, last = Date(2026, 11, 10), Date(2026, 11, 12)
    insert_import(conn, full_day_rows("spanned.csv", first, first_row=1))
    insert_import(conn, full_day_rows("spanned.csv", last, first_row=289))

    contract = importreport.compute_report(conn, window_days=3)

    assert contract.window_start == "2026-11-10"
    assert contract.window_end == "2026-11-12"
    (block,) = contract.files
    assert [row.date_local for row in block.days] == [
        "2026-11-10", "2026-11-11", "2026-11-12",
    ]
    assert [row.n for row in block.days] == [288, 0, 288]
    assert [row.coverage_pct for row in block.days] == [100.0, 0.0, 100.0]
    assert [row.gap_count for row in block.days] == [1, 0, 0]
    assert block.days[1].insufficient_data is True
    assert block.days[1].day.mean is None

    assert contract.days_with_readings == ("2026-11-10", "2026-11-12")
    assert contract.days_without_readings == ("2026-11-11",)
    assert contract.days_with_metric == 2
    assert contract.days_refused == 1
    assert contract.insufficient_data is False

    markdown = importreport.render_markdown(contract)
    assert (
        "2026-11-11: n=0, coverage=0.0%, gaps=0 — insufficient_data: no metric emitted"
        in markdown
    )
    assert wording.scan(markdown) == ()


# --- the window frame ------------------------------------------------------------------


def test_window_days_without_any_import_are_listed_not_invented(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    contract = importreport.compute_report(conn)

    (block,) = contract.files
    assert [row.date_local for row in block.days] == ["2026-11-11"]
    assert contract.days_without_readings == (
        "2026-11-05", "2026-11-06", "2026-11-07", "2026-11-08", "2026-11-09", "2026-11-10",
    )
    assert len(contract.days_with_readings) + len(contract.days_without_readings) == 7
    assert wording.scan(importreport.render_markdown(contract)) == ()


def test_end_date_pins_the_window(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    contract = importreport.compute_report(conn, window_days=7, end_date="2026-11-12")

    assert contract.window_start == "2026-11-06"
    assert contract.window_end == "2026-11-12"
    assert contract.days_with_readings == ("2026-11-11",)
    assert contract.days_without_readings == (
        "2026-11-06", "2026-11-07", "2026-11-08", "2026-11-09", "2026-11-10", "2026-11-12",
    )


def test_one_day_window_via_end_date_equals_that_day_only(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    contract = importreport.compute_report(conn, window_days=1, end_date=Date(2026, 11, 11))

    assert contract.window_start == contract.window_end == "2026-11-11"
    assert contract.days_without_readings == ()
    assert contract.days_with_metric == 1


@pytest.mark.parametrize("bad", [0, -1, True, "7"])
def test_bad_window_days_is_refused(conn, bad):
    with pytest.raises(ValueError):
        importreport.compute_report(conn, window_days=bad)


def test_a_bad_end_date_is_refused(conn):
    with pytest.raises(ValueError):
        importreport.compute_report(conn, end_date="11/11/2026")


def test_source_file_narrows_the_report_to_one_block(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    importer.import_text(
        conn, CSV_PATH.read_text(encoding="utf-8"), source_file="second.csv",
        ingested_at=INGESTED_AT,
    )

    both = importreport.compute_report(conn)
    narrowed = importreport.compute_report(conn, source_file="second.csv")

    assert [block.source_file for block in both.files] == ["lingo_export.csv", "second.csv"]
    assert [block.source_file for block in narrowed.files] == ["second.csv"]
    assert narrowed.window_end == "2026-11-11"
    assert narrowed.days_with_metric == both.days_with_metric == 1


# --- empty mirrors, live data, and the separation --------------------------------------


def test_an_empty_mirror_has_no_window_and_renders_the_refusal(conn):
    contract = importreport.compute_report(conn)

    assert contract.window_start is None
    assert contract.window_end is None
    assert contract.files == ()
    assert contract.days_with_readings == ()
    assert contract.days_without_readings == ()
    assert contract.days_with_metric == 0
    assert contract.days_refused == 0
    assert contract.insufficient_data is True

    markdown = importreport.render_markdown(contract)
    assert "no imported readings in imports_raw, so no window to describe" in markdown
    assert "- Days with imported readings: 0" in markdown
    assert "insufficient_data: no metric emitted" not in markdown  # no day row to refuse
    assert "days refused (insufficient_data): 0" in markdown
    assert wording.scan(markdown) == ()
    assert wording.scan(contract.to_json()) == ()


def test_an_explicit_end_date_on_an_empty_mirror_builds_an_uncovered_window(conn):
    contract = importreport.compute_report(conn, window_days=2, end_date="2026-11-30")

    assert contract.window_start == "2026-11-29"
    assert contract.window_end == "2026-11-30"
    assert contract.files == ()
    assert contract.days_with_readings == ()
    assert contract.days_without_readings == ("2026-11-29", "2026-11-30")
    assert contract.days_with_metric == 0
    assert contract.days_refused == 0
    assert contract.insufficient_data is True
    markdown = importreport.render_markdown(contract)
    assert "Days with no imported readings: 2026-11-29, 2026-11-30" in markdown
    assert wording.scan(markdown) == ()


def test_a_live_only_mirror_produces_no_import_report_rows(conn):
    ingest.write_entries(conn, CLEAN, fetched_at=FETCHED_AT)
    ingest.write_entries(conn, GAP, fetched_at=FETCHED_AT)
    metrics.rebuild_daily(conn)

    contract = importreport.compute_report(conn)

    assert contract.files == ()
    assert contract.window_start is None and contract.window_end is None
    assert contract.days_with_readings == ()
    assert contract.insufficient_data is True

    markdown = importreport.render_markdown(contract)
    assert "no imported readings" in markdown
    assert "124.6" not in markdown  # no live number leaks into the import report
    assert "132.4" not in markdown
    assert wording.scan(markdown) == ()


def test_the_report_is_identical_whatever_the_live_series_contains(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    before = importreport.compute_report(conn)
    before_json, before_markdown = before.to_json(), importreport.render_markdown(before)

    # Live data, including a live day *later* than the import: it must not move the window.
    ingest.write_entries(conn, CLEAN, fetched_at=FETCHED_AT)
    ingest.write_entries(conn, GAP, fetched_at=FETCHED_AT)
    ingest.write_entries(
        conn,
        live_rows(Date(2026, 11, 25), list(range(0, 60, 5)), [110 + i for i in range(12)]),
        fetched_at=FETCHED_AT,
    )
    metrics.rebuild_daily(conn)

    after = importreport.compute_report(conn)

    assert after.window_start == "2026-11-05"
    assert after.window_end == "2026-11-11"
    assert after.to_json() == before_json
    assert importreport.render_markdown(after) == before_markdown
    # And the live numbers still see only the live series: the 6-hour hole intact.
    live = {row.date_local: row for row in metrics.compute_daily(conn)}
    assert live["2026-11-11"].n == 216
    assert live["2026-11-11"].coverage_pct == 75.0
    assert live["2026-11-25"].n == 12


def test_importing_the_trap_csv_leaves_the_live_metrics_unchanged(conn):
    ingest.write_entries(conn, GAP, fetched_at=FETCHED_AT)
    live_before = [row.as_json() for row in metrics.rebuild_daily(conn)]
    assert live_before[0]["coverage_pct"] == 75.0

    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    contract = importreport.compute_report(conn)

    assert contract.files[0].days[0].n == 286
    assert contract.files[0].days[0].coverage_pct == 99.3
    assert [row.as_json() for row in metrics.rebuild_daily(conn)] == live_before
    assert count(conn, "entries_raw") == 216
    assert count(conn, "imports_raw") == 288


def test_computing_the_report_writes_nothing(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    ingest.write_entries(conn, GAP, fetched_at=FETCHED_AT)
    metrics.rebuild_daily(conn)

    before = table_dump(conn)
    importreport.compute_report(conn)
    importreport.compute_report(conn, source_file="lingo_export.csv")
    importreport.render_markdown(importreport.compute_report(conn))
    assert table_dump(conn) == before


# --- the module cannot reach a live table, issue SQL, or read a clock -------------------


def test_the_module_cannot_name_a_live_table_or_write_sql():
    source = (REPO_ROOT / "src" / "glucoseledger" / "importreport.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)

    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstrings.add(id(first.value))

    literals = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]
    for forbidden in (
        "entries_raw", "treatments_raw", "v_live_entries", "quality_flags",
        "metrics_daily", "metrics_windows",
    ):
        offenders = [text for text in literals if forbidden in text]
        assert offenders == [], f"importreport can name {forbidden}: {offenders}"
    for verb in ("INSERT", "UPDATE", "DELETE", "REPLACE", "ALTER", "DROP", "CREATE"):
        offenders = [text for text in literals if re.search(rf"\b{verb}\b", text, re.I)]
        assert offenders == [], f"importreport carries a {verb} statement: {offenders}"

    # No SQL is issued here at all: every row comes from the M6-T2 import view.
    assert ".execute(" not in source
    assert "importmetrics.compute" in source
    assert importreport.IMPORT_SOURCE == "import"


def test_the_module_never_reads_a_clock_or_a_random_source():
    source = (REPO_ROOT / "src" / "glucoseledger" / "importreport.py").read_text(
        encoding="utf-8"
    )

    for forbidden in ("datetime.now(", "utcnow(", "time.time(", "today(", "random.", "uuid4"):
        assert forbidden not in source, f"importreport.py uses {forbidden}"


# --- determinism ------------------------------------------------------------------------


def test_two_runs_over_the_same_mirror_serialise_identically(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    first = importreport.compute_report(conn)
    second = importreport.compute_report(conn)

    assert first.to_json() == second.to_json()
    assert importreport.render_markdown(first) == importreport.render_markdown(second)


def test_row_insertion_order_does_not_change_the_report(conn):
    day = Date(2026, 11, 22)
    minutes = list(range(0, 1440, 5))
    forward = import_rows("forward.csv", day, minutes=minutes, values=full_day_values(seed=2))
    reverse = import_rows(
        "reverse.csv", day, minutes=list(reversed(minutes)),
        values=list(reversed(full_day_values(seed=2))),
    )
    insert_import(conn, forward)
    insert_import(conn, reverse)

    a, b = importreport.compute_report(conn).files
    assert a.source_file == "forward.csv"
    assert b.source_file == "reverse.csv"
    assert [row.day for row in a.days] == [row.day for row in b.days]
    (day_row,) = a.days
    assert day_row.day.as_json()["n"] == 288
    assert day_row.day.as_json()["mean"] == round(sum(full_day_values(seed=2)) / 288, 1)


def test_two_separate_mirrors_give_identical_bytes(tmp_path):
    payloads = []
    for name in ("a.sqlite", "b.sqlite"):
        connection = store.connect(tmp_path / name)
        store.apply_migrations(connection)
        try:
            importer.import_file(connection, CSV_PATH, ingested_at=INGESTED_AT)
            contract = importreport.compute_report(connection)
            payloads.append((contract.to_json(), importreport.render_markdown(contract)))
        finally:
            connection.close()

    assert payloads[0] == payloads[1]


# --- the versioned caveat block and the wording guard -----------------------------------


def test_the_caveat_block_is_versioned_and_pinned(conn):
    assert Date.fromisoformat(importreport.IMPORT_CAVEAT_VERSION)  # a date, not a word
    assert importreport.IMPORT_CAVEAT_VERSION == "2026-12-23"

    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    contract = importreport.compute_report(conn)
    caveats = contract.caveats()

    assert contract.caveat_version == importreport.IMPORT_CAVEAT_VERSION
    assert caveats == importreport.render_caveats(contract)
    assert caveats[0] == (
        f"Import report caveat version {importreport.IMPORT_CAVEAT_VERSION}; "
        f"code version {store.CODE_VERSION}."
    )
    assert caveats[1] == (
        "Window: 7 local day(s) ending 2026-11-11 (America/Chicago); 1 day(s) with imported "
        "readings, 6 day(s) without."
    )
    assert caveats[2] == (
        "Data gate: 1 day(s) passed and emitted per-day numbers; 0 day(s) carried "
        "insufficient_data and emitted none (thresholds 70.0% coverage and 12 readings per "
        "day)."
    )
    assert caveats[3].startswith("No pooled claim: ")
    assert "no multi-day or whole-window mean, time-in-range, CV or GMI" in caveats[3]
    assert caveats[4].startswith("Imports: ")
    assert caveats[5].startswith("Gaps: ")
    assert caveats[6].startswith("Scope: ")
    assert len(caveats) == 7


def test_the_caveat_block_is_rendered_from_each_contract_s_own_fields(conn, tmp_path):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    fixture_caveats = importreport.compute_report(conn).caveats()

    # A refused-only window moves the data-gate line and the window line.
    day = Date(2026, 11, 14)
    insert_import(
        conn,
        import_rows("sparse.csv", day, minutes=list(range(0, 480, 5)), values=[100] * 96),
    )
    refused = importreport.compute_report(conn, window_days=1)

    assert refused.caveats()[1] == (
        "Window: 1 local day(s) ending 2026-11-14 (America/Chicago); 1 day(s) with imported "
        "readings, 0 day(s) without."
    )
    assert refused.caveats()[2] == (
        "Data gate: 0 day(s) passed and emitted per-day numbers; 1 day(s) carried "
        "insufficient_data and emitted none (thresholds 70.0% coverage and 12 readings per "
        "day)."
    )
    assert refused.caveats() != fixture_caveats

    # An empty mirror has no window to describe at all.
    empty_conn = store.connect(tmp_path / "empty.sqlite")
    store.apply_migrations(empty_conn)
    try:
        empty = importreport.compute_report(empty_conn)
    finally:
        empty_conn.close()
    assert empty.caveats()[1] == (
        "Window: no imported readings in the mirror, so there is no window to describe and "
        "no reading is invented to fill one."
    )
    assert empty.caveats()[2] == (
        "Data gate: 0 day(s) passed and emitted per-day numbers; 0 day(s) carried "
        "insufficient_data and emitted none (thresholds 70.0% coverage and 12 readings per "
        "day)."
    )


def test_the_caveat_block_matches_the_markdown_and_json_and_passes_the_guard(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    contract = importreport.compute_report(conn)
    markdown = importreport.render_markdown(contract)
    payload = contract.as_json()

    assert payload["caveat_version"] == importreport.IMPORT_CAVEAT_VERSION
    assert payload["caveats"] == list(contract.caveats())
    for line in contract.caveats():
        assert f"- {line}" in markdown
    assert wording.scan(markdown) == ()
    assert wording.scan(json.dumps(payload, indent=2, sort_keys=True)) == ()
    assert wording.scan("\n".join(contract.caveats())) == ()


# --- CLI --------------------------------------------------------------------------------


def test_cli_prints_markdown_by_default(tmp_path, capsys):
    path = initialised(tmp_path)
    capsys.readouterr()

    assert importreport.main(["--db", str(path)]) == 0

    out = capsys.readouterr().out
    assert "# GlucoseLedger import report (daily-cadence)" in out
    assert "2026-11-11: n=286, coverage=99.3%, gaps=0 — mean=126.0 mg/dL" in out
    assert "Time in range (70-180 mg/dL): 97.2% of readings" in out
    assert "insufficient_data: no metric emitted" not in out
    assert wording.scan(out) == ()


def test_cli_json_prints_the_contract(tmp_path, capsys):
    path = initialised(tmp_path)
    capsys.readouterr()

    assert importreport.main(["--db", str(path), "--format", "json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "import_report"
    assert payload["code_version"] == store.CODE_VERSION
    assert payload["report"]["kind"] == "import_report"
    assert payload["report"]["source"] == "import"
    assert payload["report"]["window_days"] == 7
    assert payload["report"]["window_end"] == "2026-11-11"
    assert payload["report"]["files"][0]["days"][0]["n"] == 286
    assert payload["report"]["files"][0]["days"][0]["mean"] == 126.0
    assert "mean" not in payload["report"]


def test_cli_window_days_and_end_date_narrow_the_report(tmp_path, capsys):
    path = initialised(tmp_path)
    capsys.readouterr()

    assert importreport.main(
        ["--db", str(path), "--window-days", "1", "--format", "json"]
    ) == 0
    payload = json.loads(capsys.readouterr().out)["report"]
    assert payload["window_start"] == payload["window_end"] == "2026-11-11"
    assert payload["days_without_readings"] == []
    assert payload["days_with_metric"] == 1

    assert importreport.main(
        ["--db", str(path), "--end-date", "2026-11-12", "--format", "json"]
    ) == 0
    payload = json.loads(capsys.readouterr().out)["report"]
    assert payload["window_start"] == "2026-11-06"
    assert payload["window_end"] == "2026-11-12"


def test_cli_source_file_narrows_to_one_block(tmp_path, capsys):
    path = initialised(tmp_path)
    connection = store.connect(path)
    try:
        importer.import_text(
            connection, CSV_PATH.read_text(encoding="utf-8"), source_file="second.csv",
            ingested_at=INGESTED_AT,
        )
    finally:
        connection.close()
    capsys.readouterr()

    assert importreport.main(
        ["--db", str(path), "--source-file", "second.csv", "--format", "json"]
    ) == 0

    payload = json.loads(capsys.readouterr().out)["report"]
    assert [block["source_file"] for block in payload["files"]] == ["second.csv"]


def test_cli_text_refusal_under_the_gate_carries_no_number(tmp_path, capsys):
    text = "Timestamp,Glucose (mg/dL)\n" + "\n".join(
        f"2026-11-14 {minute // 60:02d}:{minute % 60:02d},100"
        for minute in range(0, 55, 5)
    ) + "\n"
    path = initialised(tmp_path, csv_text=text, source_file="short_export.csv")
    capsys.readouterr()

    assert importreport.main(["--db", str(path)]) == 0

    out = capsys.readouterr().out
    assert "insufficient_data: no metric emitted (coverage 3.8% < 70.0%; n 11 < 12)" in out
    assert "Time in range" not in out
    assert "mean=" not in out
    assert wording.scan(out) == ()


def test_cli_refuses_an_unknown_source_file(tmp_path, capsys):
    path = initialised(tmp_path)
    capsys.readouterr()

    assert importreport.main(["--db", str(path), "--source-file", "nope.csv"]) == 2

    captured = capsys.readouterr()
    assert "import the CSV first" in captured.err
    assert captured.out == ""


def test_cli_refuses_a_bad_end_date(tmp_path, capsys):
    path = initialised(tmp_path)
    capsys.readouterr()

    assert importreport.main(["--db", str(path), "--end-date", "not-a-date"]) == 2

    captured = capsys.readouterr()
    assert "end_date must be YYYY-MM-DD" in captured.err
    assert captured.out == ""


def test_cli_refuses_a_missing_database_and_creates_nothing(tmp_path, capsys):
    absent = tmp_path / "absent.sqlite"

    assert importreport.main(["--db", str(absent)]) == 2

    captured = capsys.readouterr()
    assert "db-init" in captured.err
    assert captured.out == ""
    assert not absent.exists()


def test_cli_with_no_imports_renders_the_refusal(tmp_path, capsys):
    path = initialised(tmp_path, seed_csv=False)
    capsys.readouterr()

    assert importreport.main(["--db", str(path)]) == 0
    out = capsys.readouterr().out
    assert "no imported readings in imports_raw, so no window to describe" in out
    assert wording.scan(out) == ()

    assert importreport.main(["--db", str(path), "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)["report"]
    assert payload["files"] == []
    assert payload["insufficient_data"] is True


def test_the_module_entry_point_actually_runs(tmp_path):
    """``python -m`` needs the ``__main__`` guard; calling ``main()`` in-process hides that."""
    path = initialised(tmp_path)
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}

    completed = subprocess.run(
        [sys.executable, "-m", "glucoseledger.importreport", "--db", str(path),
         "--format", "json"],
        capture_output=True, text=True, timeout=120, env=env,
    )

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["action"] == "import_report"
    assert payload["report"]["files"][0]["days"][0]["tir_pct"] == 97.2


def test_the_makefile_exposes_the_import_report_target():
    makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")

    assert "import-report:" in makefile
    assert "glucoseledger.importreport" in makefile
    assert ".PHONY:" in makefile and "import-report" in makefile.split(".PHONY:", 1)[1]
