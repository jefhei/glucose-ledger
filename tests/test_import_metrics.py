"""M6-T2 — the import-scoped metrics view: same definitions, imported rows only.

Every test runs against a real SQLite file built by the deployment's own migration code, so
the schema's constraints and append-only triggers are live. The fixtures are the dangerous
ones: the Lingo CSV of the same day as the live 6-hour gap, a sparse import under the 70 %
gate, a short import under the min_n gate, and two overlapping exports that must never be
pooled.

What is pinned:

* the fixture projects to one series tagged ``source=import`` (exporter in ``device``), with
  ``n=286`` of 288 rows, two blank cells counted as ``unvalued``, coverage 99.3 %, and the
  pinned metric values of the honest 286-reading day;
* the metric definitions are the live module's own: the same day loaded twice — once live,
  once imported — yields identical numbers from the two scopes while staying separate series;
* the data gate: below 70 % coverage or under 12 readings the row carries
  ``insufficient_data``, null metrics and its reasons — never a number;
* a hole inside an import is a gap, attributed to the day before it; a dark day between two
  covered days is emitted with ``n=0``; blanks stay blanks and are never filled;
* the view never mixes with live data: computing it reads no live table, writes nothing, is
  byte-identical whatever the live series contains, and two imported files are never pooled;
* deterministic: two runs and two separate mirrors produce identical bytes; no clock, no
  random source, no environment;
* the CLI: JSON and text views, ``--source-file``, exit 2 on a missing database or unknown
  file without creating anything, a wording-guarded text view, and a working ``python -m``.
"""

from __future__ import annotations

import ast
import csv
import io
import json
import os
import re
import sqlite3
import statistics
import subprocess
import sys
from datetime import date as Date
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from glucoseledger import importer, importmetrics, ingest, metrics, normalise, store, wording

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
    """Stored rows for one imported file, built to the ``imports_raw`` shape."""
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


def full_day_rows(source_file: str, day: Date, **kwargs) -> list[dict]:
    return import_rows(
        source_file, day, minutes=list(range(0, 1440, 5)), values=full_day_values(), **kwargs
    )


def live_rows(day: Date, minutes: list[int], values: list[int]) -> list[dict]:
    entries: list[dict] = []
    for index, (minute, value) in enumerate(zip(minutes, values, strict=True)):
        when = at(day, minute)
        entries.append(
            {
                "_id": f"{index:024x}",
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


def day_json(conn: sqlite3.Connection, source_file: str | None = None):
    series = importmetrics.compute(conn, source_file=source_file)
    return [item.as_json() for item in series]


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


# --- the fixture: pinned numbers and provenance --------------------------------------


def test_the_fixture_produces_one_tagged_import_series(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    (series,) = importmetrics.compute(conn)

    assert series.source_file == "lingo_export.csv"
    assert series.exporter == "lingo"
    assert series.device == "import:lingo"
    assert series.rows_read == 288
    assert series.readings == 286
    assert series.unvalued == 2
    assert series.code_version == store.CODE_VERSION

    (day,) = series.days
    summary = day.day
    assert day.source_file == "lingo_export.csv"
    assert day.exporter == "lingo"
    assert day.device == "import:lingo"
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
    assert summary.code_version == store.CODE_VERSION


def test_the_numbers_are_rederived_from_the_csv_values(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    rows = list(csv.reader(io.StringIO(CSV_PATH.read_text(encoding="utf-8"))))[1:]
    values = [int(row[1]) for row in rows if row[1].strip() != ""]
    n = len(values)
    mean = sum(values) / n
    below = sum(1 for value in values if value < 70)
    above = sum(1 for value in values if value > 180)
    in_range = n - below - above

    summary = importmetrics.compute(conn)[0].days[0].day

    assert n == 286
    assert below == 0
    assert above == 8
    assert summary.n == n
    assert summary.mean == round(mean, 1)
    assert summary.tir_pct == round(100.0 * in_range / n, 1)
    assert summary.below_pct == round(100.0 * below / n, 1)
    assert summary.above_pct == round(100.0 * above / n, 1)
    assert summary.cv_pct == round(100.0 * statistics.stdev(values) / mean, 1)
    assert summary.gmi_pct == round(3.31 + 0.02392 * mean, 1)


def test_rows_are_tagged_import_and_the_exporter_stays_visible(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    payload = day_json(conn)[0]

    assert payload["source"] == "import"
    assert payload["exporter"] == "lingo"
    assert payload["device"] == "import:lingo"
    assert payload["source_file"] == "lingo_export.csv"
    assert payload["days"][0]["source"] == "import"
    assert payload["days"][0]["exporter"] == "lingo"
    assert list(payload) == [
        "source", "source_file", "exporter", "device", "rows_read", "readings", "unvalued",
        "first_ts_utc_ms", "last_ts_utc_ms", "days", "code_version",
    ]
    assert list(payload["days"][0]) == [
        "source", "source_file", "exporter", "device", "date_local", "n", "n_excluded",
        "coverage_pct", "gap_count", "mean", "tir_pct", "below_pct", "above_pct", "cv_pct",
        "gmi_pct", "insufficient_data", "insufficient_reasons", "code_version",
    ]


def test_clarity_rows_are_projected_under_the_import_tag(conn):
    day = Date(2026, 11, 12)
    insert_import(
        conn,
        import_rows(
            "clarity_export.csv", day, minutes=[0, 5, 10], values=[104, None, 107],
            source="clarity",
        ),
    )

    (series,) = importmetrics.compute(conn)

    assert series.source_file == "clarity_export.csv"
    assert series.exporter == "clarity"
    assert series.device == "import:clarity"
    assert series.readings == 2
    assert series.unvalued == 1
    assert series.days[0].as_json()["source"] == "import"
    assert series.days[0].n == 2
    assert series.days[0].insufficient_data is True


# --- the shared definitions, on identical data ---------------------------------------


def test_the_same_day_live_and_imported_gives_the_same_numbers(conn):
    day = Date(2026, 11, 20)
    minutes = list(range(0, 1440, 5))
    values = full_day_values(seed=3)
    ingest.write_entries(conn, live_rows(day, minutes, values), fetched_at=FETCHED_AT)
    insert_import(conn, import_rows("same_day.csv", day, minutes=minutes, values=values))

    (live_row,) = metrics.compute_daily(conn)
    (import_series,) = importmetrics.compute(conn)
    (import_day,) = import_series.days

    assert import_day.day == live_row
    assert import_day.day.as_json() == live_row.as_json()
    assert import_day.as_json()["source"] == "import"
    # Two scopes over the same values, still two separate series.
    assert import_series.readings == 288
    assert count(conn, "entries_raw") == 288
    assert count(conn, "imports_raw") == 288


# --- blanks, gaps and dark days --------------------------------------------------------


def test_blank_cells_are_absent_not_filled(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    series = importmetrics.compute(conn)[0]

    assert series.readings == 286
    assert series.unvalued == 2
    assert series.readings + series.unvalued == series.rows_read
    assert series.days[0].n == 286
    assert series.days[0].coverage_pct == 99.3  # not 100: two samples absent, not zero

    entries = normalise.normalise_file(conn, "lingo_export.csv").entries
    assert 176 not in {entry.row_no for entry in entries}
    assert 177 not in {entry.row_no for entry in entries}
    assert all(entry.sgv > 0 for entry in entries)
    # The blank raw rows stay in imports_raw as NULL.
    blanks = conn.execute(
        "SELECT row_no FROM imports_raw WHERE glucose_mgdl IS NULL ORDER BY row_no"
    ).fetchall()
    assert [row[0] for row in blanks] == [176, 177]


def test_a_file_of_only_blanks_has_no_days(conn):
    day = Date(2026, 11, 21)
    insert_import(
        conn,
        import_rows("blank.csv", day, minutes=[0, 5], values=[None, None]),
    )

    (series,) = importmetrics.compute(conn)

    assert series.readings == 0
    assert series.unvalued == 2
    assert series.first_ts_utc_ms is None
    assert series.last_ts_utc_ms is None
    assert series.days == ()


def test_a_gap_in_the_import_is_a_gap_and_nothing_is_filled(conn):
    day = Date(2026, 11, 11)
    morning = list(range(0, 120, 5))  # 00:00 .. 01:55 (24 rows)
    evening = list(range(480, 1440, 5))  # 08:00 .. 23:55 (192 rows)
    minutes = morning + evening
    values = full_day_values()[: len(minutes)]
    insert_import(conn, import_rows("gap.csv", day, minutes=minutes, values=values))

    (series,) = importmetrics.compute(conn)
    (row,) = series.days

    assert series.readings == 216
    assert row.n == 216
    assert row.coverage_pct == 75.0
    assert row.gap_count == 1
    assert row.insufficient_data is False

    # The independent arithmetic: the mean is over the 216 present readings only.
    assert row.mean == round(sum(values) / 216, 1)
    # No reading was invented inside the hole, in either raw or normalised form.
    inside = conn.execute(
        "SELECT count(*) FROM imports_raw WHERE ts_utc_ms > ? AND ts_utc_ms < ?",
        (at(day, 115).timestamp() * 1000, at(day, 480).timestamp() * 1000),
    ).fetchone()[0]
    assert inside == 0
    entries = normalise.normalise_file(conn, "gap.csv").entries
    assert all(not (at(day, 115).timestamp() * 1000 < entry.date < at(day, 480).timestamp() * 1000)
               for entry in entries)


def test_a_dark_day_between_two_covered_days_is_emitted(conn):
    first, last = Date(2026, 11, 10), Date(2026, 11, 12)
    insert_import(conn, full_day_rows("spanned.csv", first, first_row=1))
    insert_import(conn, full_day_rows("spanned.csv", last, first_row=289))

    (series,) = importmetrics.compute(conn)

    assert [row.date_local for row in series.days] == [
        "2026-11-10", "2026-11-11", "2026-11-12",
    ]
    assert [row.n for row in series.days] == [288, 0, 288]
    assert [row.coverage_pct for row in series.days] == [100.0, 0.0, 100.0]
    assert series.days[1].insufficient_data is True
    assert series.days[1].day.mean is None
    assert series.days[1].as_json()["insufficient_reasons"] == [
        "coverage_below_min", "n_below_min",
    ]
    # The 24 h pause is one gap, attributed to the day of the last reading before it.
    assert [row.gap_count for row in series.days] == [1, 0, 0]


# --- the data gate --------------------------------------------------------------------


def test_an_under_coverage_day_is_refused_with_its_reason(conn):
    day = Date(2026, 11, 14)
    minutes = list(range(0, 480, 5)) + list(range(960, 1440, 5))  # 192 rows, 8 h hole
    values = full_day_values()[: len(minutes)]
    insert_import(conn, import_rows("sparse.csv", day, minutes=minutes, values=values))

    (series,) = importmetrics.compute(conn)
    (row,) = series.days

    assert row.n == 192
    assert row.coverage_pct == 66.7
    assert row.insufficient_data is True
    payload = row.as_json()
    assert payload["mean"] is None
    assert payload["tir_pct"] is None
    assert payload["below_pct"] is None
    assert payload["above_pct"] is None
    assert payload["cv_pct"] is None
    assert payload["gmi_pct"] is None
    assert payload["insufficient_reasons"] == ["coverage_below_min"]
    assert row.day.gate_decision.explain() == "coverage 66.7% < 70.0%"


def test_an_under_n_day_is_refused_with_both_reasons(conn):
    day = Date(2026, 11, 15)
    insert_import(
        conn,
        import_rows("short.csv", day, minutes=list(range(0, 55, 5)),
                    values=[100 + index for index in range(11)]),
    )

    (series,) = importmetrics.compute(conn)
    (row,) = series.days

    assert row.n == 11
    assert row.coverage_pct == 3.8
    assert row.insufficient_data is True
    assert row.as_json()["insufficient_reasons"] == ["coverage_below_min", "n_below_min"]
    assert row.day.gate_decision.explain() == "coverage 3.8% < 70.0%; n 11 < 12"


# --- never pooled, never mixed --------------------------------------------------------


def test_two_files_are_never_pooled_into_one_series(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    importer.import_text(
        conn, CSV_PATH.read_text(encoding="utf-8"), source_file="second.csv",
        ingested_at=INGESTED_AT,
    )

    series = importmetrics.compute(conn)

    assert [item.source_file for item in series] == ["lingo_export.csv", "second.csv"]
    for item in series:
        assert item.readings == 286
        (row,) = item.days
        assert row.n == 286
        assert row.coverage_pct == 99.3
        assert row.mean == 126.0
    # A pooled view would have shown 572 readings and refused a 198 % coverage claim.
    assert sum(item.readings for item in series) == 572
    assert all(row.n == 286 for item in series for row in item.days)


def test_the_import_view_is_identical_whatever_the_live_series_contains(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    before = [item.to_json() for item in importmetrics.compute(conn)]

    ingest.write_entries(conn, CLEAN, fetched_at=FETCHED_AT)
    ingest.write_entries(conn, GAP, fetched_at=FETCHED_AT)
    metrics.rebuild_daily(conn)
    after = [item.to_json() for item in importmetrics.compute(conn)]

    assert after == before
    # And the live numbers still see only the live series: 288 + 216, the hole intact.
    live = {row.date_local: row for row in metrics.compute_daily(conn)}
    assert live["2026-11-11"].n == 216
    assert live["2026-11-11"].coverage_pct == 75.0
    assert live["2026-11-11"].gap_count == 1


def test_importing_the_trap_csv_leaves_the_live_metrics_unchanged(conn):
    ingest.write_entries(conn, GAP, fetched_at=FETCHED_AT)
    live_before = [row.as_json() for row in metrics.rebuild_daily(conn)]
    assert live_before[0]["coverage_pct"] == 75.0
    assert live_before[0]["gap_count"] == 1

    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    (series,) = importmetrics.compute(conn)

    assert series.readings == 286
    assert series.days[0].coverage_pct == 99.3
    assert series.days[0].gap_count == 0
    assert [row.as_json() for row in metrics.rebuild_daily(conn)] == live_before
    assert count(conn, "entries_raw") == 216
    assert count(conn, "imports_raw") == 288


def test_a_mirror_with_only_live_data_has_no_import_series(conn):
    ingest.write_entries(conn, CLEAN, fetched_at=FETCHED_AT)

    assert importmetrics.compute(conn) == ()
    assert len(metrics.compute_daily(conn)) == 1
    assert importmetrics.render_text(()) == (
        "import-scoped metrics — source=import, one series per imported file, never joined "
        "with live data\n"
        "no imported files in imports_raw"
    )


def test_computing_the_import_view_writes_nothing(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    ingest.write_entries(conn, GAP, fetched_at=FETCHED_AT)
    metrics.rebuild_daily(conn)

    before = table_dump(conn)
    importmetrics.compute(conn)
    importmetrics.compute(conn, source_file="lingo_export.csv")
    assert table_dump(conn) == before


# --- the module cannot reach a live table or write anything -----------------------------


def test_the_module_cannot_name_a_live_table_or_write_sql():
    """The module's *code* must not reach a live table, and issues no SQL of its own."""
    source = (REPO_ROOT / "src" / "glucoseledger" / "importmetrics.py").read_text(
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
        assert offenders == [], f"importmetrics can name {forbidden}: {offenders}"
    for verb in ("INSERT", "UPDATE", "DELETE", "REPLACE", "ALTER", "DROP", "CREATE"):
        offenders = [text for text in literals if re.search(rf"\b{verb}\b", text, re.I)]
        assert offenders == [], f"importmetrics carries a {verb} statement: {offenders}"

    # No SQL is issued in this module at all: its rows come from ``normalise``.
    assert ".execute(" not in source
    assert "normalise.normalise_file" in source
    assert "normalise.normalise_all" in source
    assert importmetrics.IMPORT_SOURCE == "import"


def test_the_module_never_reads_a_clock_or_a_random_source():
    source = (REPO_ROOT / "src" / "glucoseledger" / "importmetrics.py").read_text(
        encoding="utf-8"
    )

    for forbidden in ("datetime.now(", "utcnow(", "time.time(", "today(", "random.", "uuid4"):
        assert forbidden not in source, f"importmetrics.py uses {forbidden}"


# --- determinism ----------------------------------------------------------------------


def test_two_runs_over_the_same_mirror_serialise_identically(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    first = importmetrics.compute(conn)
    second = importmetrics.compute(conn)

    assert [item.to_json() for item in first] == [item.to_json() for item in second]
    assert json.dumps([item.as_json() for item in first], sort_keys=True) == json.dumps(
        [item.as_json() for item in second], sort_keys=True
    )


def test_row_insertion_order_does_not_change_a_day(conn):
    day = Date(2026, 11, 22)
    minutes = list(range(0, 1440, 5))
    values = full_day_values(seed=1)
    insert_import(
        conn,
        import_rows("forward.csv", day, minutes=minutes, values=values),
    )
    insert_import(
        conn,
        import_rows("reverse.csv", day, minutes=minutes, values=values),
    )

    forward, reverse = importmetrics.compute(conn)

    assert [row.day.as_json() for row in forward.days] == [
        row.day.as_json() for row in reverse.days
    ]


def test_two_separate_mirrors_give_identical_bytes(tmp_path):
    payloads = []
    for name in ("a.sqlite", "b.sqlite"):
        connection = store.connect(tmp_path / name)
        store.apply_migrations(connection)
        try:
            importer.import_file(connection, CSV_PATH, ingested_at=INGESTED_AT)
            payloads.append([item.to_json() for item in importmetrics.compute(connection)])
        finally:
            connection.close()

    assert payloads[0] == payloads[1]


# --- CLI ------------------------------------------------------------------------------


def initialised(tmp_path: Path, *, csv_text: str | None = None,
                source_file: str = "lingo_export.csv") -> Path:
    path = tmp_path / "cli.sqlite"
    assert store.main(["init", "--db", str(path)]) == 0
    connection = store.connect(path)
    try:
        if csv_text is None:
            importer.import_file(connection, CSV_PATH, ingested_at=INGESTED_AT)
        else:
            importer.import_text(
                connection, csv_text, source_file=source_file, ingested_at=INGESTED_AT
            )
    finally:
        connection.close()
    return path


def test_cli_prints_the_import_view_as_json(tmp_path, capsys):
    path = initialised(tmp_path)
    capsys.readouterr()

    assert importmetrics.main(["--db", str(path)]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "import_metrics"
    assert payload["source"] == "import"
    assert payload["code_version"] == store.CODE_VERSION
    assert payload["schema_version"] == store.LATEST_VERSION
    assert len(payload["series"]) == 1
    series = payload["series"][0]
    assert series["source_file"] == "lingo_export.csv"
    assert series["device"] == "import:lingo"
    assert series["readings"] == 286
    assert series["days"][0]["n"] == 286
    assert series["days"][0]["mean"] == 126.0
    assert series["days"][0]["source"] == "import"


def test_cli_source_file_narrows_to_one_file(tmp_path, capsys):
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

    assert importmetrics.main(["--db", str(path), "--source-file", "second.csv"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert [item["source_file"] for item in payload["series"]] == ["second.csv"]


def test_cli_text_view_is_readable_and_passes_the_wording_guard(tmp_path, capsys):
    path = initialised(tmp_path)
    capsys.readouterr()

    assert importmetrics.main(["--db", str(path), "--format", "text"]) == 0

    text = capsys.readouterr().out
    assert "import-scoped metrics — source=import" in text
    assert "lingo_export.csv (import:lingo): 286 readings, 2 unvalued" in text
    assert "2026-11-11 00:00 -> 2026-11-11 23:55" in text
    assert "2026-11-11  n=286  coverage= 99.3%  gaps=0" in text
    assert "TIR=97.2%" in text
    assert "|" not in text
    assert wording.scan(text) == ()


def test_cli_text_view_states_the_refusal_and_emits_no_number(tmp_path, capsys):
    text = "Timestamp,Glucose (mg/dL)\n" + "\n".join(
        f"2026-11-14 {minute // 60:02d}:{minute % 60:02d},100"
        for minute in range(0, 55, 5)
    ) + "\n"
    path = initialised(tmp_path, csv_text=text, source_file="short_export.csv")
    capsys.readouterr()

    assert importmetrics.main(["--db", str(path), "--format", "text"]) == 0

    out = capsys.readouterr().out
    assert "insufficient_data: no metric emitted" in out
    assert "coverage 3.8% < 70.0%" in out
    assert "n 11 < 12" in out
    assert "TIR=" not in out
    assert "mean=" not in out
    assert wording.scan(out) == ()


def test_cli_refuses_an_unknown_source_file(tmp_path, capsys):
    path = initialised(tmp_path)
    capsys.readouterr()

    assert importmetrics.main(["--db", str(path), "--source-file", "nope.csv"]) == 2

    captured = capsys.readouterr()
    assert "import the CSV first" in captured.err
    assert captured.out == ""


def test_cli_refuses_a_missing_database_and_creates_nothing(tmp_path, capsys):
    absent = tmp_path / "absent.sqlite"

    assert importmetrics.main(["--db", str(absent)]) == 2

    captured = capsys.readouterr()
    assert "db-init" in captured.err
    assert captured.out == ""
    assert not absent.exists()


def test_cli_with_no_imports_reports_an_empty_list(tmp_path, capsys):
    path = tmp_path / "empty.sqlite"
    assert store.main(["init", "--db", str(path)]) == 0
    capsys.readouterr()

    assert importmetrics.main(["--db", str(path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["series"] == []

    assert importmetrics.main(["--db", str(path), "--format", "text"]) == 0
    assert "no imported files in imports_raw" in capsys.readouterr().out


def test_the_module_entry_point_actually_runs(tmp_path):
    """``python -m`` needs the ``__main__`` guard; calling ``main()`` in-process hides that."""
    path = initialised(tmp_path)
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}

    completed = subprocess.run(
        [sys.executable, "-m", "glucoseledger.importmetrics", "--db", str(path)],
        capture_output=True, text=True, timeout=120, env=env,
    )

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["action"] == "import_metrics"
    assert payload["series"][0]["readings"] == 286
    assert payload["series"][0]["days"][0]["source"] == "import"
