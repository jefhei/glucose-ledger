"""M6-T1 — the offline-import normaliser: ``imports_raw`` → the ``entries_raw`` shape.

Every test runs against a real SQLite file built by the deployment's own migration code, so
the CHECK constraints and append-only triggers are live while the normaliser is exercised.
The fixture is the deliberately dangerous one: a Lingo export of the **same day** as the
6-hour live gap, with all 288 samples present.

What is pinned:

* every normalised entry carries the eight ``entries_raw`` columns with the mirror's meaning
  (the shape is compared against ``PRAGMA table_info(entries_raw)``, not a copied list), plus
  ``source = "import"`` and its provenance (``source_file``, ``row_no``);
* the exporter stays visible in ``device`` (``import:lingo`` / ``import:clarity``) while the
  tag is always ``import`` — never the vendor name;
* the two blank glucose cells produce no entries and are counted as ``unvalued``; nothing is
  zero-filled, filled or invented — ``direction`` is ``"NOT COMPUTED"`` and ``delta`` NULL;
* ``_id`` is synthetic, deterministic, unique and can never match a live Mongo ObjectId;
* ``dateString`` is ``America/Chicago`` with an explicit offset, including across a DST
  change, and ``date`` is the stored UTC epoch-ms;
* the normaliser writes nothing: no live table is named in its code, no SQL write verb
  appears, a mirror with a live gap day is byte-identical before and after, and the live
  ``metrics_daily`` rebuild does not move — the CSV day cannot close the live hole;
* deterministic: two runs over the same mirror produce identical bytes; no clock, no random
  source, no environment;
* the CLI: JSON and text views, ``--source-file``, a missing database or unknown file exits
  2 without creating anything, and the text view passes the wording guard.
"""

from __future__ import annotations

import ast
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from glucoseledger import importer, metrics, normalise, store, wording

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
CSV_PATH = FIXTURES / "lingo_export.csv"
GAP = json.loads((FIXTURES / "entries_gap_day.json").read_text(encoding="utf-8"))
CHICAGO = ZoneInfo("America/Chicago")

INGESTED_AT = 1_765_100_000_000
OBJECT_ID = re.compile(r"[0-9a-f]{24}")

LIVE_INSERT = """
INSERT INTO entries_raw
    (_id, sgv, date, dateString, type, direction, device, delta, fetched_at)
VALUES
    (:_id, :sgv, :date, :dateString, :type, :direction, :device, :delta, :fetched_at)
"""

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


def insert_live(conn: sqlite3.Connection, rows: list[dict]) -> None:
    conn.executemany(LIVE_INSERT, [{**row, "fetched_at": INGESTED_AT} for row in rows])


def insert_import(conn: sqlite3.Connection, rows: list[dict]) -> None:
    conn.executemany(IMPORT_INSERT, [{**row, "ingested_at": INGESTED_AT} for row in rows])


def clarity_row(row_no: int, minute_offset: int, glucose: int | None) -> dict:
    """One stored Clarity-shaped row: the normaliser is source-agnostic."""
    start = int(datetime(2026, 11, 12, 0, 0, tzinfo=CHICAGO).timestamp() * 1000)
    stamp = start + minute_offset * 60_000
    local = datetime.fromtimestamp(stamp / 1000, tz=CHICAGO).strftime("%Y-%m-%d %H:%M")
    return {
        "source_file": "clarity_export.csv",
        "source": "clarity",
        "row_no": row_no,
        "ts_local": local,
        "tz": "America/Chicago",
        "ts_utc_ms": stamp,
        "glucose_mgdl": glucose,
    }


def live_snapshot(conn: sqlite3.Connection) -> list[dict]:
    return [
        dict(row)
        for row in conn.execute("SELECT * FROM v_live_entries ORDER BY date, _id").fetchall()
    ]


def metrics_snapshot(conn: sqlite3.Connection) -> list[dict]:
    return [row.as_json() for row in metrics.rebuild_daily(conn)]


# --- the shape is the mirror's own -------------------------------------------------


def test_the_entry_fields_are_exactly_the_entries_raw_columns():
    connection = sqlite3.connect(":memory:")
    try:
        for statement in store.MIGRATION_SQL_V1:
            connection.execute(statement)
        columns = [row[1] for row in connection.execute("PRAGMA table_info(entries_raw)")]
    finally:
        connection.close()

    # ``fetched_at`` is the one column the mirror adds to the API payload; the entry shape
    # reproduces the eight API columns and nothing else.
    api_columns = tuple(column for column in columns if column != "fetched_at")
    assert api_columns == (
        "_id", "sgv", "date", "dateString", "type", "direction", "device", "delta"
    )
    assert normalise.ENTRY_FIELDS == api_columns


def test_the_fixture_projects_to_entries_tagged_import(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    series = normalise.normalise_file(conn, "lingo_export.csv")

    assert series.source_file == "lingo_export.csv"
    assert series.source == "lingo"
    assert series.rows_read == 288
    assert series.readings == 286
    assert series.unvalued == 2
    assert len(series.entries) == 286

    for entry in series.entries:
        payload = entry.as_json()
        assert set(normalise.ENTRY_FIELDS) <= set(payload)
        assert payload["source"] == "import"
        assert payload["source_file"] == "lingo_export.csv"
        assert payload["type"] == "sgv"
        assert payload["device"] == "import:lingo"
        assert payload["direction"] == "NOT COMPUTED"
        assert payload["delta"] is None
        assert isinstance(payload["sgv"], int) and payload["sgv"] > 0
        assert isinstance(payload["date"], int) and payload["date"] > 0

    # Values are the import's own, untouched: nothing converted in place.
    stored = {
        row["row_no"]: row["glucose_mgdl"]
        for row in conn.execute("SELECT row_no, glucose_mgdl FROM imports_raw").fetchall()
    }
    assert {entry.row_no: entry.sgv for entry in series.entries} == {
        row_no: value for row_no, value in stored.items() if value is not None
    }


def test_the_first_entry_reads_as_the_mirror_would_expect(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    first = normalise.normalise_file(conn, "lingo_export.csv").entries[0].as_json()

    assert first == {
        "_id": "import:lingo_export.csv:000001",
        "sgv": 91,
        "date": int(datetime(2026, 11, 11, tzinfo=CHICAGO).timestamp() * 1000),
        "dateString": "2026-11-11T00:00:00.000-06:00",
        "type": "sgv",
        "direction": "NOT COMPUTED",
        "device": "import:lingo",
        "delta": None,
        "source": "import",
        "source_file": "lingo_export.csv",
        "row_no": 1,
    }


def test_entries_are_chronological_and_counted(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    series = normalise.normalise_file(conn, "lingo_export.csv")

    dates = [entry.date for entry in series.entries]
    assert dates == sorted(dates)
    assert series.first_ts_utc_ms == dates[0]
    assert series.last_ts_utc_ms == dates[-1]
    assert series.readings + series.unvalued == series.rows_read
    assert len({entry._id for entry in series.entries}) == series.readings


def test_entries_are_sorted_chronologically_even_when_the_file_is_not(conn):
    insert_import(
        conn,
        [
            {
                "source_file": "out_of_order.csv",
                "source": "lingo",
                "row_no": 1,
                "ts_local": "2026-11-11 00:10",
                "tz": "America/Chicago",
                "ts_utc_ms": int(datetime(2026, 11, 11, 0, 10, tzinfo=CHICAGO).timestamp() * 1000),
                "glucose_mgdl": 101,
            },
            {
                "source_file": "out_of_order.csv",
                "source": "lingo",
                "row_no": 2,
                "ts_local": "2026-11-11 00:00",
                "tz": "America/Chicago",
                "ts_utc_ms": int(datetime(2026, 11, 11, 0, 0, tzinfo=CHICAGO).timestamp() * 1000),
                "glucose_mgdl": 100,
            },
        ],
    )

    series = normalise.normalise_file(conn, "out_of_order.csv")

    assert [entry.row_no for entry in series.entries] == [2, 1]
    assert [entry.sgv for entry in series.entries] == [100, 101]


# --- blanks stay blanks --------------------------------------------------------------


def test_blank_cells_produce_no_entry_and_are_counted_not_filled(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    series = normalise.normalise_file(conn, "lingo_export.csv")

    assert series.unvalued == 2
    assert 176 not in {entry.row_no for entry in series.entries}
    assert 177 not in {entry.row_no for entry in series.entries}
    assert 175 in {entry.row_no for entry in series.entries}
    assert 178 in {entry.row_no for entry in series.entries}
    assert all(entry.sgv > 0 for entry in series.entries)
    # The raw rows remain in imports_raw as NULL: nothing was deleted from the raw layer.
    blanks = conn.execute(
        "SELECT row_no FROM imports_raw WHERE glucose_mgdl IS NULL ORDER BY row_no"
    ).fetchall()
    assert [row[0] for row in blanks] == [176, 177]


def test_an_import_of_only_blanks_normalises_to_an_empty_series(conn):
    insert_import(conn, [clarity_row(1, 0, None), clarity_row(2, 5, None)])

    series = normalise.normalise_file(conn, "clarity_export.csv")

    assert series.readings == 0
    assert series.unvalued == 2
    assert series.entries == ()
    assert series.first_ts_utc_ms is None
    assert series.last_ts_utc_ms is None


# --- ids and time --------------------------------------------------------------------


def test_ids_are_synthetic_deterministic_and_never_a_mongo_object_id(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    first = normalise.normalise_file(conn, "lingo_export.csv")
    second = normalise.normalise_file(conn, "lingo_export.csv")

    assert [entry._id for entry in first.entries] == [entry._id for entry in second.entries]
    for entry in first.entries:
        assert entry._id == f"import:lingo_export.csv:{entry.row_no:06d}"
        assert not OBJECT_ID.fullmatch(entry._id)
        assert normalise.entry_id("lingo_export.csv", entry.row_no) == entry._id


def test_the_same_row_number_in_two_files_is_two_distinct_ids(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    importer.import_text(
        conn, CSV_PATH.read_text(encoding="utf-8"), source_file="second.csv",
        ingested_at=INGESTED_AT,
    )

    first = normalise.normalise_file(conn, "lingo_export.csv")
    second = normalise.normalise_file(conn, "second.csv")

    assert first.entries[0]._id == "import:lingo_export.csv:000001"
    assert second.entries[0]._id == "import:second.csv:000001"
    assert first.entries[0].sgv == second.entries[0].sgv


def test_date_string_renders_chicago_explicitly_across_a_dst_change(conn):
    # 2026-03-08: 02:00 CST becomes 03:00 CDT in America/Chicago.
    before = int(datetime(2026, 3, 8, 1, 55, tzinfo=CHICAGO, fold=0).timestamp() * 1000)
    after = int(datetime(2026, 3, 8, 3, 5, tzinfo=CHICAGO).timestamp() * 1000)
    rows = [
        {
            "source_file": "dst.csv",
            "source": "lingo",
            "row_no": 1,
            "ts_local": "2026-03-08 01:55",
            "tz": "America/Chicago",
            "ts_utc_ms": before,
            "glucose_mgdl": 100,
        },
        {
            "source_file": "dst.csv",
            "source": "lingo",
            "row_no": 2,
            "ts_local": "2026-03-08 03:05",
            "tz": "America/Chicago",
            "ts_utc_ms": after,
            "glucose_mgdl": 101,
        },
    ]
    insert_import(conn, rows)

    series = normalise.normalise_file(conn, "dst.csv")

    assert series.entries[0].dateString == "2026-03-08T01:55:00.000-06:00"
    assert series.entries[1].dateString == "2026-03-08T03:05:00.000-05:00"
    assert series.entries[0].date == before
    assert series.entries[1].date == after


def test_local_iso_uses_the_named_zone_not_the_host_default():
    instant = int(datetime(2026, 7, 4, 12, 0, tzinfo=CHICAGO).timestamp() * 1000)

    assert normalise.local_iso(instant) == "2026-07-04T12:00:00.000-05:00"
    assert normalise.local_iso(instant) != "2026-07-04T12:00:00.000-06:00"


# --- source tagging: import, and the exporter stays visible ----------------------------


def test_clarity_rows_normalise_under_the_same_import_tag(conn):
    insert_import(conn, [clarity_row(1, 0, 104), clarity_row(2, 5, None), clarity_row(3, 10, 107)])

    series = normalise.normalise_file(conn, "clarity_export.csv")

    assert series.source == "clarity"
    assert series.readings == 2
    assert series.unvalued == 1
    assert {entry.as_json()["source"] for entry in series.entries} == {"import"}
    assert {entry.device for entry in series.entries} == {"import:clarity"}
    assert series.entries[0]._id == "import:clarity_export.csv:000001"
    assert series.entries[0].dateString == "2026-11-12T00:00:00.000-06:00"


def test_the_only_verified_csv_header_is_lingo():
    # Clarity's column set has never been checked against a real export; a guessed header
    # would mis-parse a file silently. Adding one is a deliberate edit to this assertion.
    assert importer.SUPPORTED_HEADERS == {("timestamp", "glucose (mg/dl)"): "lingo"}


def test_rows_of_one_file_that_disagree_about_their_exporter_are_refused(conn):
    insert_import(
        conn,
        [
            clarity_row(1, 0, 100),
            {**clarity_row(2, 5, 101), "source": "lingo"},
        ],
    )

    with pytest.raises(normalise.NormaliseError, match="disagrees about its exporter"):
        normalise.normalise_file(conn, "clarity_export.csv")


def test_a_missing_file_is_refused_loudly(conn):
    with pytest.raises(normalise.NormaliseError, match="import the CSV first"):
        normalise.normalise_file(conn, "never_imported.csv")


# --- the live series and its numbers do not move -------------------------------------


def test_normalising_the_trap_file_leaves_the_live_series_and_metrics_unchanged(conn):
    insert_live(conn, GAP)
    live_before = live_snapshot(conn)
    metrics_before = metrics_snapshot(conn)
    assert metrics_before[0]["coverage_pct"] == 75.0
    assert metrics_before[0]["gap_count"] == 1

    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    series = normalise.normalise_file(conn, "lingo_export.csv")
    assert series.readings == 286, "the CSV holds a full day, including the live hole"

    assert live_snapshot(conn) == live_before
    assert count(conn, "entries_raw") == 216
    assert count(conn, "imports_raw") == 288
    assert metrics_snapshot(conn) == metrics_before
    assert count(conn, "metrics_daily") == 1


def test_normalising_does_not_write_anything_to_the_mirror(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    def dump() -> list[str]:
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

    before = dump()
    normalise.normalise_all(conn)
    assert dump() == before


def test_the_normaliser_cannot_name_a_live_table_or_write_sql():
    """The module's *code* must not be able to reach a live table or write at all."""
    source = (REPO_ROOT / "src" / "glucoseledger" / "normalise.py").read_text(encoding="utf-8")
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
        assert offenders == [], f"the normaliser can name {forbidden}: {offenders}"
    for verb in ("INSERT", "UPDATE", "DELETE", "REPLACE", "ALTER", "DROP", "CREATE"):
        offenders = [text for text in literals if re.search(rf"\b{verb}\b", text, re.I)]
        assert offenders == [], f"the normaliser carries a {verb} statement: {offenders}"

    assert normalise.IMPORT_SOURCE == "import"
    assert "FROM imports_raw" in normalise._ROW_SQL


def test_the_normaliser_module_never_reads_a_clock_or_a_random_source():
    source = (REPO_ROOT / "src" / "glucoseledger" / "normalise.py").read_text(encoding="utf-8")

    for forbidden in ("datetime.now(", "utcnow(", "time.time(", "today(", "random.", "uuid4"):
        assert forbidden not in source, f"normalise.py uses {forbidden}"


# --- determinism --------------------------------------------------------------------


def test_two_runs_over_the_same_mirror_serialise_identically(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    first = normalise.normalise_all(conn)
    second = normalise.normalise_all(conn)

    assert [series.to_json() for series in first] == [series.to_json() for series in second]
    assert list(first[0].as_json()) == [
        "source_file", "source", "rows_read", "readings", "unvalued",
        "first_ts_utc_ms", "last_ts_utc_ms", "entries",
    ]
    assert list(first[0].entries[0].as_json()) == [
        "_id", "sgv", "date", "dateString", "type", "direction", "device", "delta",
        "source", "source_file", "row_no",
    ]


def test_two_separate_mirrors_give_identical_bytes(tmp_path):
    payloads = []
    for name in ("a.sqlite", "b.sqlite"):
        connection = store.connect(tmp_path / name)
        store.apply_migrations(connection)
        try:
            importer.import_file(connection, CSV_PATH, ingested_at=INGESTED_AT)
            series = normalise.normalise_all(connection)
            payloads.append([item.to_json() for item in series])
        finally:
            connection.close()

    assert payloads[0] == payloads[1]


# --- validation: bad rows are refused, not coerced ------------------------------------


def test_a_zero_glucose_in_the_raw_table_is_refused_not_read_as_a_reading(conn):
    # The schema's CHECK already refuses a zero; the normaliser states its own refusal too.
    with pytest.raises(sqlite3.IntegrityError):
        insert_import(conn, [clarity_row(1, 0, 0)])

    with pytest.raises(normalise.NormaliseError, match="glucose_mgdl"):
        normalise.normalise([{**clarity_row(1, 0, 0), "glucose_mgdl": 0}])


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("row_no", 0, "row_no"),
        ("row_no", True, "row_no"),
        ("ts_utc_ms", -1, "ts_utc_ms"),
        ("source", "", "source"),
        ("source_file", "  ", "source_file"),
    ],
)
def test_malformed_rows_are_refused(field, value, message):
    row = {**clarity_row(1, 0, 100), field: value}

    with pytest.raises(normalise.NormaliseError, match=message):
        normalise.normalise([row])


def test_a_duplicate_row_number_is_refused():
    with pytest.raises(normalise.NormaliseError, match="appears twice"):
        normalise.normalise([clarity_row(1, 0, 100), clarity_row(1, 5, 101)])


def test_two_files_in_one_series_are_refused():
    with pytest.raises(normalise.NormaliseError, match="one normalised series is one"):
        normalise.normalise([clarity_row(1, 0, 100), {**clarity_row(2, 5, 101),
                                                       "source_file": "other.csv"}])


def test_an_empty_series_is_refused():
    with pytest.raises(normalise.NormaliseError, match="no rows"):
        normalise.normalise([])


# --- CLI ----------------------------------------------------------------------------


def initialised(tmp_path: Path) -> Path:
    path = tmp_path / "cli.sqlite"
    assert store.main(["init", "--db", str(path)]) == 0
    connection = store.connect(path)
    try:
        importer.import_file(connection, CSV_PATH, ingested_at=INGESTED_AT)
    finally:
        connection.close()
    return path


def test_cli_prints_the_normalised_series_as_json(tmp_path, capsys):
    path = tmp_path / "cli.sqlite"
    assert store.main(["init", "--db", str(path)]) == 0
    capsys.readouterr()
    connection = store.connect(path)
    try:
        importer.import_file(connection, CSV_PATH, ingested_at=INGESTED_AT)
    finally:
        connection.close()

    assert normalise.main(["--db", str(path)]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "normalise"
    assert payload["source"] == "import"
    assert payload["code_version"] == store.CODE_VERSION
    assert payload["schema_version"] == store.LATEST_VERSION
    assert len(payload["series"]) == 1
    series = payload["series"][0]
    assert series["source_file"] == "lingo_export.csv"
    assert series["readings"] == 286
    assert series["unvalued"] == 2
    assert series["entries"][0]["_id"] == "import:lingo_export.csv:000001"
    assert series["entries"][0]["source"] == "import"


def test_cli_text_view_is_readable_and_passes_the_wording_guard(tmp_path, capsys):
    path = tmp_path / "cli.sqlite"
    assert store.main(["init", "--db", str(path)]) == 0
    capsys.readouterr()
    connection = store.connect(path)
    try:
        importer.import_file(connection, CSV_PATH, ingested_at=INGESTED_AT)
    finally:
        connection.close()

    assert normalise.main(["--db", str(path), "--format", "text"]) == 0

    text = capsys.readouterr().out
    assert "source=import" in text
    assert "lingo_export.csv (lingo): 286 of 288 rows as entries, 2 unvalued" in text
    assert "2026-11-11 00:00 -> 2026-11-11 23:55" in text
    assert wording.scan(text) == ()


def test_cli_source_file_narrows_to_one_file(tmp_path, capsys):
    path = tmp_path / "cli.sqlite"
    assert store.main(["init", "--db", str(path)]) == 0
    capsys.readouterr()
    connection = store.connect(path)
    try:
        importer.import_file(connection, CSV_PATH, ingested_at=INGESTED_AT)
        importer.import_text(
            connection, CSV_PATH.read_text(encoding="utf-8"), source_file="second.csv",
            ingested_at=INGESTED_AT,
        )
    finally:
        connection.close()

    assert normalise.main(["--db", str(path), "--source-file", "second.csv"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert [item["source_file"] for item in payload["series"]] == ["second.csv"]


def test_cli_refuses_an_unknown_source_file(tmp_path, capsys):
    path = initialised(tmp_path)
    capsys.readouterr()

    assert normalise.main(["--db", str(path), "--source-file", "nope.csv"]) == 2

    captured = capsys.readouterr()
    assert "import the CSV first" in captured.err
    assert captured.out == ""


def test_cli_refuses_a_missing_database_and_creates_nothing(tmp_path, capsys):
    absent = tmp_path / "absent.sqlite"

    assert normalise.main(["--db", str(absent)]) == 2

    captured = capsys.readouterr()
    assert "db-init" in captured.err
    assert captured.out == ""
    assert not absent.exists()


def test_cli_with_no_imports_reports_an_empty_list(tmp_path, capsys):
    path = tmp_path / "empty.sqlite"
    assert store.main(["init", "--db", str(path)]) == 0
    capsys.readouterr()

    assert normalise.main(["--db", str(path)]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["series"] == []

    assert normalise.main(["--db", str(path), "--format", "text"]) == 0
    assert "no imported files in imports_raw" in capsys.readouterr().out


def test_the_module_entry_point_actually_runs(tmp_path):
    """``python -m`` needs the ``__main__`` guard; calling ``main()`` in-process hides that."""
    path = initialised(tmp_path)
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}

    completed = subprocess.run(
        [sys.executable, "-m", "glucoseledger.normalise", "--db", str(path)],
        capture_output=True, text=True, timeout=120, env=env,
    )

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["series"][0]["readings"] == 286
    assert payload["series"][0]["entries"][0]["source"] == "import"
