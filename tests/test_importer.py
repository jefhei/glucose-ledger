"""M3-T5 — the CSV importer: provenance in, nothing out into the live series.

Every test here runs against a real SQLite file built by the same migration code the
deployment uses, so the append-only triggers and the CHECK constraints are in force while
the importer is exercised. The fixture is the one that is deliberately dangerous: a Lingo
export of the *same day* as the 6-hour gap, with all 288 samples present, from a different
device (every overlapping value differs by 1–2 mg/dL).

What is pinned:

* provenance is ``(source_file, row_no)`` and the name is a bare file name, so the same
  export imported from two directories is one series, and re-importing is a no-op;
* a *changed* file under a name already imported is refused, not merged — the first copy of
  a row wins, exactly as the live layer behaves;
* a blank glucose cell becomes ``NULL`` and is counted, never ``0`` and never filled;
* the offset-free wall clock is attached to ``America/Chicago`` explicitly, and an ambiguous
  DST instant resolves with ``fold=0`` rather than the system default;
* importing the trap file leaves ``entries_raw`` and ``v_live_entries`` byte-identical — the
  live day stays at 216 rows and 75 % coverage, and the six-hour hole stays open;
* the importer cannot name a live table at all, so it has nothing to leak into;
* nothing here reads a clock: ``ingested_at`` is the caller's, and two runs over the same
  file serialise identically.
"""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from glucoseledger import importer, store

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
CSV_PATH = FIXTURES / "lingo_export.csv"
CSV_TEXT = CSV_PATH.read_text(encoding="utf-8")
GAP = json.loads((FIXTURES / "entries_gap_day.json").read_text(encoding="utf-8"))
CHICAGO = ZoneInfo("America/Chicago")

#: Fixed instants supplied by the "caller" exactly as the CLI will. Nothing here — and
#: nothing under test — reads a clock.
INGESTED_AT = 1_765_100_000_000
LATER = INGESTED_AT + 86_400_000

HEADER = "Timestamp,Glucose (mg/dL)"

LIVE_INSERT = """
INSERT INTO entries_raw
    (_id, sgv, date, dateString, type, direction, device, delta, fetched_at)
VALUES
    (:_id, :sgv, :date, :dateString, :type, :direction, :device, :delta, :fetched_at)
"""


@pytest.fixture()
def conn(tmp_path):
    connection = store.connect(tmp_path / "mirror.sqlite")
    store.apply_migrations(connection)
    yield connection
    connection.close()


def count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])


def imports(conn: sqlite3.Connection) -> list[dict]:
    cursor = conn.execute("SELECT * FROM imports_raw ORDER BY row_no")
    return [dict(row) for row in cursor.fetchall()]


def live(conn: sqlite3.Connection) -> list[dict]:
    cursor = conn.execute("SELECT * FROM v_live_entries ORDER BY date")
    return [dict(row) for row in cursor.fetchall()]


def insert_live(conn: sqlite3.Connection, rows: list[dict]) -> None:
    conn.executemany(LIVE_INSERT, [{**row, "fetched_at": INGESTED_AT} for row in rows])


def csv_of(*rows: str) -> str:
    return "\n".join((HEADER, *rows)) + "\n"


def first_line(conn: sqlite3.Connection) -> dict:
    return dict(conn.execute("SELECT * FROM imports_raw ORDER BY row_no").fetchone())


def replace_glucose(text: str, line_index: int, new_value: str) -> str:
    lines = text.splitlines()
    stamp = lines[line_index].split(",")[0]
    lines[line_index] = f"{stamp},{new_value}"
    return "\n".join(lines) + "\n"


# --- the export lands, with provenance --------------------------------------------


def test_importing_the_fixture_stores_every_sample_with_provenance(conn):
    result = importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    assert result.rows_read == 288
    assert result.inserted == 288
    assert result.already_present == 0
    assert result.unvalued == 2
    assert result.source_file == "lingo_export.csv"
    assert result.source == "lingo"
    assert result.ingested_at == INGESTED_AT

    stored = imports(conn)
    assert len(stored) == 288
    assert [row["row_no"] for row in stored] == list(range(1, 289))
    assert {row["source_file"] for row in stored} == {"lingo_export.csv"}
    assert {row["source"] for row in stored} == {"lingo"}
    assert {row["tz"] for row in stored} == {"America/Chicago"}
    assert {row["ingested_at"] for row in stored} == {INGESTED_AT}
    assert stored[0]["ts_local"] == "2026-11-11 00:00"
    assert stored[-1]["ts_local"] == "2026-11-11 23:55"
    assert result.first_ts_utc_ms == stored[0]["ts_utc_ms"]
    assert result.last_ts_utc_ms == stored[-1]["ts_utc_ms"]

    assert count(conn, "entries_raw") == 0  # an import never seeds the live table


def test_the_default_provenance_is_the_bare_file_name(conn, tmp_path):
    nested = tmp_path / "exports" / "2026-11-11"
    nested.mkdir(parents=True)
    copy = nested / "lingo_export.csv"
    copy.write_text(CSV_TEXT, encoding="utf-8")

    result = importer.import_file(conn, copy, ingested_at=INGESTED_AT)

    assert result.source_file == "lingo_export.csv"
    assert "exports" not in json.dumps(result.as_json())


def test_the_same_export_from_another_directory_is_the_same_series(conn, tmp_path):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    copy = tmp_path / "lingo_export.csv"
    copy.write_text(CSV_TEXT, encoding="utf-8")
    result = importer.import_file(conn, copy, ingested_at=LATER)

    assert result.inserted == 0
    assert result.already_present == 288
    assert count(conn, "imports_raw") == 288


@pytest.mark.parametrize("value", ["", "   ", "exports/lingo.csv", "C:\\\\exports\\\\lingo.csv"])
def test_a_path_is_not_accepted_as_provenance(value):
    with pytest.raises(importer.CsvImportError, match="source_file"):
        importer.parse_csv(CSV_TEXT, source_file=value)


def test_two_different_files_are_two_series(conn):
    first = importer.import_text(conn, CSV_TEXT, source_file="day1.csv", ingested_at=INGESTED_AT)
    second = importer.import_text(conn, CSV_TEXT, source_file="day2.csv", ingested_at=INGESTED_AT)

    assert first.inserted == 288
    assert second.inserted == 288
    assert second.already_present == 0
    assert count(conn, "imports_raw") == 576
    assert {row["source_file"] for row in imports(conn)} == {"day1.csv", "day2.csv"}


# --- idempotency and the refusal to rewrite history -------------------------------


def test_reimporting_the_same_file_changes_nothing(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    snapshot = imports(conn)

    result = importer.import_file(conn, CSV_PATH, ingested_at=LATER)

    assert result.rows_read == 288
    assert result.inserted == 0
    assert result.already_present == 288
    assert imports(conn) == snapshot
    # Including ingested_at: the first import keeps its stamp; a re-run cannot restamp it.
    assert {row["ingested_at"] for row in imports(conn)} == {INGESTED_AT}


def test_a_changed_export_under_a_known_name_is_refused_not_rewritten(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    before = imports(conn)

    changed = replace_glucose(CSV_TEXT, 2, "999")
    with pytest.raises(importer.ImportConflict, match="different content"):
        importer.import_text(conn, changed, source_file="lingo_export.csv", ingested_at=LATER)

    assert imports(conn) == before
    assert count(conn, "imports_raw") == 288
    assert not conn.in_transaction


def test_a_conflict_names_the_row_so_the_file_can_be_found(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    changed = replace_glucose(CSV_TEXT, 3, "999")
    with pytest.raises(importer.ImportConflict, match="row\\(s\\) 3"):
        importer.import_text(conn, changed, source_file="lingo_export.csv", ingested_at=LATER)


def test_a_longer_export_appends_only_the_rows_it_adds(conn):
    short = "\n".join(CSV_TEXT.splitlines()[:101]) + "\n"  # header + 100 samples
    importer.import_text(conn, short, source_file="day.csv", ingested_at=INGESTED_AT)
    before = imports(conn)
    assert len(before) == 100

    result = importer.import_text(conn, CSV_TEXT, source_file="day.csv", ingested_at=LATER)

    assert result.inserted == 188
    assert result.already_present == 100
    assert imports(conn)[:100] == before
    assert [row["row_no"] for row in imports(conn)] == list(range(1, 289))


def test_an_export_with_no_samples_writes_nothing(conn):
    result = importer.import_text(conn, csv_of(), source_file="empty.csv", ingested_at=INGESTED_AT)

    assert result.rows_read == 0
    assert result.inserted == 0
    assert result.first_ts_utc_ms is None
    assert count(conn, "imports_raw") == 0


# --- a blank is a blank -----------------------------------------------------------


def test_a_blank_glucose_cell_is_stored_as_null_never_zero(conn):
    result = importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    stored = imports(conn)

    blanks = [row for row in stored if row["glucose_mgdl"] is None]
    assert [row["ts_local"] for row in blanks] == ["2026-11-11 14:35", "2026-11-11 14:40"]
    assert [row["row_no"] for row in blanks] == [176, 177]
    assert result.unvalued == 2
    assert conn.execute(
        "SELECT count(*) FROM imports_raw WHERE glucose_mgdl = 0"
    ).fetchone()[0] == 0


def test_a_blank_does_not_shift_the_row_numbers_after_it(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)
    stored = {row["row_no"]: row for row in imports(conn)}

    assert stored[175]["glucose_mgdl"] is not None
    assert stored[176]["glucose_mgdl"] is None
    assert stored[177]["glucose_mgdl"] is None
    assert stored[178]["ts_local"] == "2026-11-11 14:45"
    assert stored[178]["glucose_mgdl"] == 133


# --- the live series is untouched -------------------------------------------------


def test_importing_the_trap_file_leaves_the_live_series_byte_identical(conn):
    insert_live(conn, GAP)
    before = live(conn)
    assert len(before) == 216

    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    assert live(conn) == before
    assert count(conn, "entries_raw") == 216
    assert count(conn, "imports_raw") == 288

    # Coverage is a property of the live view, and it does not move: 216 / 288 = 75 %.
    coverage = count(conn, "entries_raw") / 288 * 100
    assert coverage == 75.0

    by_clock = {row["dateString"][11:16]: row["date"] for row in GAP}
    start, end = by_clock["01:55"], by_clock["08:00"]
    inside_live = conn.execute(
        "SELECT count(*) FROM entries_raw WHERE date > ? AND date < ?", (start, end)
    ).fetchone()[0]
    inside_imports = conn.execute(
        "SELECT count(*) FROM imports_raw WHERE ts_utc_ms > ? AND ts_utc_ms < ?", (start, end)
    ).fetchone()[0]
    assert inside_live == 0, "an imported row reached the live table"
    assert inside_imports == 72, "the CSV covers the hole — that is the trap"


def test_no_imported_value_equals_the_live_reading_at_the_same_minute(conn):
    insert_live(conn, GAP)
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    live_by_ms = {row["date"]: row["sgv"] for row in GAP}
    shared = [
        (row["ts_utc_ms"], row["glucose_mgdl"])
        for row in imports(conn)
        if row["glucose_mgdl"] is not None and row["ts_utc_ms"] in live_by_ms
    ]
    assert len(shared) == len(GAP) - 2, "the CSV must overlap the live day, not replace it"
    assert all(value != live_by_ms[stamp] for stamp, value in shared)


def test_the_importer_cannot_name_a_live_table():
    """Prose may explain the boundary; the module's *code* must not be able to cross it."""
    source = (REPO_ROOT / "src" / "glucoseledger" / "importer.py").read_text(encoding="utf-8")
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
    for forbidden in ("entries_raw", "treatments_raw", "v_live_entries", "quality_flags"):
        offenders = [text for text in literals if forbidden in text]
        assert offenders == [], f"the importer can name {forbidden}: {offenders}"

    assert importer.TABLE == "imports_raw"
    assert "imports_raw" in importer._INSERT_SQL


# --- time: labelled, explicit, deterministic --------------------------------------


def test_the_offset_free_wall_clock_is_labelled_chicago_not_utc(conn):
    importer.import_text(
        conn, csv_of("2026-11-11 00:00,91"), source_file="one.csv", ingested_at=INGESTED_AT
    )
    stored = first_line(conn)

    expected = int(datetime(2026, 11, 11, tzinfo=CHICAGO).timestamp() * 1000)
    utc_midnight = int(datetime(2026, 11, 11, tzinfo=ZoneInfo("UTC")).timestamp() * 1000)
    assert stored["ts_utc_ms"] == expected
    assert stored["ts_utc_ms"] != utc_midnight  # six hours is the whole point
    assert stored["tz"] == "America/Chicago"

    live_row = next(row for row in GAP if row["dateString"].startswith("2026-11-11T00:00"))
    assert stored["ts_utc_ms"] == live_row["date"]


def test_an_ambiguous_wall_clock_resolves_to_the_first_occurrence(conn):
    # 2026-11-01 01:30 happens twice in Chicago. fold=0 is the first (daylight) pass.
    parsed = importer.parse_csv(csv_of("2026-11-01 01:30,100"), source_file="dst.csv")
    stored = parsed.rows[0].ts_utc_ms

    first = int(datetime(2026, 11, 1, 1, 30, tzinfo=CHICAGO, fold=0).timestamp() * 1000)
    second = int(datetime(2026, 11, 1, 1, 30, tzinfo=CHICAGO, fold=1).timestamp() * 1000)
    assert stored == first
    assert stored != second
    assert importer.parse_csv(csv_of("2026-11-01 01:30,100"), source_file="dst.csv").rows[
        0
    ].ts_utc_ms == stored


def test_a_wall_clock_that_never_happened_still_resolves_deterministically():
    # 2026-03-08 02:30 is skipped by the spring-forward. Determinism beats guessing.
    once = importer.parse_csv(csv_of("2026-03-08 02:30,100"), source_file="dst.csv").rows[0]
    twice = importer.parse_csv(csv_of("2026-03-08 02:30,100"), source_file="dst.csv").rows[0]

    assert once.ts_utc_ms == twice.ts_utc_ms
    assert once.ts_utc_ms == int(
        datetime(2026, 3, 8, 2, 30, tzinfo=CHICAGO, fold=0).timestamp() * 1000
    )


@pytest.mark.parametrize(
    "stamp", ["2026-11-11T00:00:00-06:00", "2026-11-11 00:00:00+0000", "11/11/2026 00:00"]
)
def test_a_timestamp_with_an_offset_or_another_format_is_refused(stamp):
    with pytest.raises(importer.CsvImportError, match="local wall clock"):
        importer.parse_csv(csv_of(f"{stamp},100"), source_file="x.csv")


# --- format refusals: loud, and nothing written -----------------------------------


def test_a_mmol_header_is_refused_rather_than_reinterpreted():
    text = "\n".join(("Timestamp,Glucose (mmol/L)", "2026-11-11 00:00,5.1")) + "\n"
    with pytest.raises(importer.CsvImportError, match="unrecognised CSV header"):
        importer.parse_csv(text, source_file="mmol.csv")


def test_an_unknown_header_is_refused():
    text = "\n".join(("Time,Value", "2026-11-11 00:00,100")) + "\n"
    with pytest.raises(importer.CsvImportError, match="unrecognised CSV header"):
        importer.parse_csv(text, source_file="x.csv")


def test_an_empty_file_cannot_say_which_exporter_it_came_from():
    with pytest.raises(importer.CsvImportError, match="no header row"):
        importer.parse_csv("", source_file="x.csv")


def test_a_row_with_the_wrong_number_of_columns_is_refused():
    text = "\n".join((HEADER, "2026-11-11 00:00,100,extra")) + "\n"
    with pytest.raises(importer.CsvImportError, match="column"):
        importer.parse_csv(text, source_file="x.csv")


@pytest.mark.parametrize(
    ("value", "message"),
    [("0", "never as zero"), ("-5", "whole number"), ("91.5", "whole number"), ("low", "whole")],
)
def test_a_fabricated_or_rounded_value_is_refused(conn, value, message):
    text = csv_of("2026-11-11 00:00,100", f"2026-11-11 00:05,{value}")

    with pytest.raises(importer.CsvImportError, match=message):
        importer.import_text(conn, text, source_file="bad.csv", ingested_at=INGESTED_AT)

    assert count(conn, "imports_raw") == 0, "a refused file writes nothing at all"


def test_the_error_names_the_row_number_that_failed():
    bad = csv_of("2026-11-11 00:00,100", "2026-11-11 00:05,101", "2026-11-11 00:10,abc")
    with pytest.raises(importer.CsvImportError, match="row 3"):
        importer.parse_csv(bad, source_file="x.csv")


def test_the_same_instant_twice_in_one_file_is_refused(conn):
    text = csv_of("2026-11-11 00:00,100", "2026-11-11 00:00,101")

    with pytest.raises(importer.CsvImportError, match="same instant twice"):
        importer.import_text(conn, text, source_file="dup.csv", ingested_at=INGESTED_AT)

    assert count(conn, "imports_raw") == 0


def test_a_file_that_is_not_utf8_is_refused_not_guessed(tmp_path):
    path = tmp_path / "latin1.csv"
    path.write_bytes(b"Timestamp,Glucose (mg/dL)\n2026-11-11 00:00,\xff\n")

    with pytest.raises(importer.CsvImportError, match="not UTF-8"):
        importer.read_csv(path)


def test_a_missing_file_says_so(tmp_path):
    with pytest.raises(importer.CsvImportError, match="cannot read"):
        importer.read_csv(tmp_path / "nope.csv")


def test_blank_lines_do_not_shift_the_row_numbers():
    text = f"{HEADER}\n2026-11-11 00:00,100\n\n2026-11-11 00:05,101\n"
    parsed = importer.parse_csv(text, source_file="x.csv")

    assert [row.row_no for row in parsed.rows] == [1, 2]
    assert [row.ts_local for row in parsed.rows] == ["2026-11-11 00:00", "2026-11-11 00:05"]


# --- the schema still has the last word -------------------------------------------


def test_a_row_the_schema_refuses_rolls_the_whole_file_back(conn):
    # Bypass the parser on purpose: OR IGNORE would skip a CHECK failure silently, so the
    # writer has to prove every row landed and fail loudly when one did not.
    parsed = importer.ParsedFile(
        source_file="crafted.csv",
        source="lingo",
        rows=(importer.ImportRow(1, "2026-11-11 00:00", 1_794_376_800_000, 0),),
    )

    with pytest.raises(importer.CsvImportError, match="rejected by the schema"):
        importer.write_parsed(conn, parsed, ingested_at=INGESTED_AT)

    assert count(conn, "imports_raw") == 0
    assert not conn.in_transaction


def test_imported_rows_are_append_only_after_the_import(conn):
    importer.import_file(conn, CSV_PATH, ingested_at=INGESTED_AT)

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE imports_raw SET glucose_mgdl = 300")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM imports_raw")
    assert count(conn, "imports_raw") == 288


def test_the_importer_refuses_a_database_that_was_never_migrated(tmp_path):
    connection = sqlite3.connect(tmp_path / "empty.sqlite", isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        with pytest.raises(store.SchemaError, match="db-init"):
            importer.import_text(
                connection, csv_of("2026-11-11 00:00,100"), source_file="x.csv",
                ingested_at=INGESTED_AT,
            )
    finally:
        connection.close()


# --- ingested_at is the caller's clock -------------------------------------------


@pytest.mark.parametrize("value", [0, -1, True, "1765100000000", 1.5, None])
def test_ingested_at_must_be_a_positive_integer_from_the_caller(conn, value):
    with pytest.raises(importer.CsvImportError, match="ingested_at"):
        importer.import_file(conn, CSV_PATH, ingested_at=value)

    assert count(conn, "imports_raw") == 0


def test_ingested_at_has_no_default_so_no_clock_can_be_read(conn):
    with pytest.raises(TypeError):
        importer.import_file(conn, CSV_PATH)  # type: ignore[call-arg]


def test_the_importer_module_never_reads_a_clock_or_a_random_source():
    source = (REPO_ROOT / "src" / "glucoseledger" / "importer.py").read_text(encoding="utf-8")

    for forbidden in ("datetime.now(", "utcnow(", "time.time(", "today(", "random.", "uuid4"):
        assert forbidden not in source, f"importer.py uses {forbidden}"


def test_two_imports_of_the_same_file_serialise_identically(tmp_path):
    reports = []
    dumps = []
    for name in ("a.sqlite", "b.sqlite"):
        connection = store.connect(tmp_path / name)
        store.apply_migrations(connection)
        try:
            result = importer.import_file(connection, CSV_PATH, ingested_at=INGESTED_AT)
            reports.append(result.to_json())
            dumps.append(
                [dict(row) for row in connection.execute(
                    "SELECT * FROM imports_raw ORDER BY row_no"
                ).fetchall()]
            )
        finally:
            connection.close()

    assert reports[0] == reports[1]
    assert dumps[0] == dumps[1]
    assert set(json.loads(reports[0])) == {
        "source_file", "source", "rows_read", "inserted", "already_present", "unvalued",
        "first_ts_utc_ms", "last_ts_utc_ms", "ingested_at",
    }


# --- CLI ------------------------------------------------------------------------


def test_cli_imports_and_prints_a_report(tmp_path, capsys):
    path = tmp_path / "cli.sqlite"
    assert store.main(["init", "--db", str(path)]) == 0
    capsys.readouterr()

    assert importer.main([str(CSV_PATH), "--db", str(path), "--ingested-at", str(INGESTED_AT)]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "import"
    assert payload["dry_run"] is False
    assert payload["inserted"] == 288
    assert payload["unvalued"] == 2
    assert payload["source_file"] == "lingo_export.csv"
    assert payload["code_version"] == store.CODE_VERSION


def test_cli_requires_the_caller_to_supply_ingested_at(tmp_path, capsys):
    path = tmp_path / "cli.sqlite"

    assert importer.main([str(CSV_PATH), "--db", str(path)]) == 2

    captured = capsys.readouterr()
    assert "--ingested-at" in captured.err
    assert captured.out == ""
    assert not path.exists(), "a refused run must not even create the database"


def test_cli_dry_run_parses_without_a_database(tmp_path, capsys):
    path = tmp_path / "absent.sqlite"

    assert importer.main([str(CSV_PATH), "--dry-run", "--db", str(path)]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["rows_read"] == 288
    assert payload["unvalued"] == 2
    assert "inserted" not in payload
    assert not path.exists()


def test_cli_reports_a_bad_file_and_writes_nothing(tmp_path, capsys):
    bad = tmp_path / "bad.csv"
    bad.write_text("\n".join(("Time,Value", "2026-11-11 00:00,100")) + "\n", encoding="utf-8")
    path = tmp_path / "cli.sqlite"
    assert store.main(["init", "--db", str(path)]) == 0
    capsys.readouterr()

    assert importer.main([str(bad), "--db", str(path), "--ingested-at", str(INGESTED_AT)]) == 2

    captured = capsys.readouterr()
    assert "unrecognised CSV header" in captured.err
    assert captured.out == ""
    connection = store.connect(path)
    try:
        assert count(connection, "imports_raw") == 0
    finally:
        connection.close()


def test_the_module_entry_point_actually_runs(tmp_path):
    """``python -m`` needs the ``__main__`` guard; calling ``main()`` in-process hides that."""
    path = tmp_path / "entry.sqlite"
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    init = subprocess.run(
        [sys.executable, "-m", "glucoseledger.store", "init", "--db", str(path)],
        capture_output=True, text=True, timeout=120, env=env,
    )
    assert init.returncode == 0, init.stderr

    completed = subprocess.run(
        [sys.executable, "-m", "glucoseledger.importer", str(CSV_PATH), "--db", str(path),
         "--ingested-at", str(INGESTED_AT)],
        capture_output=True, text=True, timeout=120, env=env,
    )

    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["inserted"] == 288
    assert payload["source_file"] == "lingo_export.csv"
