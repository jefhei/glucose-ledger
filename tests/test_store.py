"""M3-T2 — the schema's job is to refuse things, so the tests insert bad rows on purpose.

Every assertion here is one of the PRD §Closed-World Invariants that the DDL can enforce:
raw rows are append-only, a zero-filled reading cannot exist, imports cannot be unioned
into the live series, and no metric row can carry a number below the coverage gate. The
fixtures are loaded verbatim so the schema is proved against the real payload shapes rather
than against hand-written rows that agree with whatever the schema happens to accept.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from glucoseledger import store

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
CHICAGO = ZoneInfo("America/Chicago")

#: A fixed instant. Nothing in the store may read a clock, so nothing here does either.
FETCHED_AT = 1_765_000_000_000

ENTRY_FILES = (
    "entries_clean_day.json",
    "entries_gap_day.json",
    "entries_warmup_day.json",
    "entries_compression_day.json",
)

ENTRY_INSERT = """
INSERT INTO entries_raw
    (_id, sgv, date, dateString, type, direction, device, delta, fetched_at)
VALUES
    (:_id, :sgv, :date, :dateString, :type, :direction, :device, :delta, :fetched_at)
"""

TREATMENT_INSERT = """
INSERT INTO treatments_raw
    (_id, eventType, created_at, date, carbs, notes, enteredBy, fetched_at)
VALUES
    (:_id, :eventType, :created_at, :date, :carbs, :notes, :enteredBy, :fetched_at)
"""

IMPORT_INSERT = """
INSERT INTO imports_raw
    (source_file, source, row_no, ts_local, tz, ts_utc_ms, glucose_mgdl, ingested_at)
VALUES
    (:source_file, :source, :row_no, :ts_local, :tz, :ts_utc_ms, :glucose_mgdl, :ingested_at)
"""

DAILY_INSERT = """
INSERT INTO metrics_daily
    (date_local, n, coverage_pct, gap_count, mean, tir_pct, below_pct, above_pct,
     cv_pct, gmi_pct, insufficient_data, code_version)
VALUES
    (:date_local, :n, :coverage_pct, :gap_count, :mean, :tir_pct, :below_pct, :above_pct,
     :cv_pct, :gmi_pct, :insufficient_data, :code_version)
"""

WINDOW_INSERT = """
INSERT INTO metrics_windows
    (window_start, window_days, n, coverage_pct, gap_count, mean, tir_pct, below_pct,
     above_pct, cv_pct, gmi_pct, insufficient_data, code_version)
VALUES
    (:window_start, :window_days, :n, :coverage_pct, :gap_count, :mean, :tir_pct,
     :below_pct, :above_pct, :cv_pct, :gmi_pct, :insufficient_data, :code_version)
"""


@pytest.fixture()
def conn(tmp_path):
    connection = store.connect(tmp_path / "mirror.sqlite")
    store.apply_migrations(connection)
    yield connection
    connection.close()


def load(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def insert_entries(conn: sqlite3.Connection, rows: list[dict]) -> None:
    conn.executemany(ENTRY_INSERT, [{**row, "fetched_at": FETCHED_AT} for row in rows])


def insert_treatments(conn: sqlite3.Connection, rows: list[dict]) -> None:
    defaults = {"carbs": None, "notes": None, "enteredBy": None}
    conn.executemany(
        TREATMENT_INSERT,
        [{**defaults, **row, "fetched_at": FETCHED_AT} for row in rows],
    )


def csv_pairs() -> list[tuple[str, str]]:
    lines = (FIXTURES / "lingo_export.csv").read_text(encoding="utf-8").splitlines()
    assert lines[0] == "Timestamp,Glucose (mg/dL)"
    pairs: list[tuple[str, str]] = []
    for line in lines[1:]:
        stamp, _, glucose = line.partition(",")
        pairs.append((stamp, glucose))
    return pairs


def import_rows() -> list[dict]:
    rows = []
    for index, (stamp, glucose) in enumerate(csv_pairs(), start=1):
        moment = datetime.strptime(stamp, "%Y-%m-%d %H:%M").replace(tzinfo=CHICAGO)
        rows.append(
            {
                "source_file": "lingo_export.csv",
                "source": "lingo",
                "row_no": index,
                "ts_local": stamp,
                "tz": "America/Chicago",
                "ts_utc_ms": int(moment.timestamp() * 1000),
                "glucose_mgdl": int(glucose) if glucose else None,
                "ingested_at": FETCHED_AT,
            }
        )
    return rows


def insert_imports(conn: sqlite3.Connection) -> None:
    conn.executemany(IMPORT_INSERT, import_rows())


def daily_row(**overrides) -> dict:
    row = {
        "date_local": "2026-11-10",
        "n": 288,
        "coverage_pct": 100.0,
        "gap_count": 0,
        "mean": 124.6,
        "tir_pct": 88.0,
        "below_pct": 0.0,
        "above_pct": 12.0,
        "cv_pct": 20.2,
        "gmi_pct": 5.9,
        "insufficient_data": 0,
        "code_version": store.CODE_VERSION,
    }
    row.update(overrides)
    return row


def window_row(**overrides) -> dict:
    row = {
        "window_start": "2026-11-10",
        "window_days": 7,
        "n": 1934,
        "coverage_pct": 95.9,
        "gap_count": 2,
        "mean": 104.2,
        "tir_pct": 88.1,
        "below_pct": 1.2,
        "above_pct": 10.7,
        "cv_pct": 21.4,
        "gmi_pct": 5.6,
        "insufficient_data": 0,
        "code_version": store.CODE_VERSION,
    }
    row.update(overrides)
    return row


def insert_daily(conn: sqlite3.Connection, **overrides) -> None:
    conn.execute(DAILY_INSERT, daily_row(**overrides))


def insert_window(conn: sqlite3.Connection, **overrides) -> None:
    conn.execute(WINDOW_INSERT, window_row(**overrides))


# --- migrations ------------------------------------------------------------------


def test_a_fresh_database_applies_exactly_the_known_migrations(tmp_path):
    connection = store.connect(tmp_path / "fresh.sqlite")
    try:
        assert store.apply_migrations(connection) == (1, 2, 3)
        assert store.schema_version(connection) == store.MIGRATIONS[-1].version

        info = store.verify_schema(connection)
        assert info["ok"] is True
        assert info["missing_tables"] == []
        assert set(store.TABLES) <= set(info["tables"])
        assert "v_live_entries" in info["views"]
        for table in store.RAW_TABLES:
            assert f"{table}_no_update" in info["triggers"]
            assert f"{table}_no_delete" in info["triggers"]
        assert info["migrations"] == [
            {"version": 1, "name": "initial mirror schema"},
            {"version": 2, "name": "metrics_daily: record excluded readings"},
            {"version": 3, "name": "metrics: the min_n half of the data gate"},
        ]
        store.require_schema(connection)
    finally:
        connection.close()


def test_a_v1_database_upgrades_and_keeps_its_metric_rows(tmp_path):
    """M4-T2's column is additive; M4-T3's gate rebuild copies the row it still supports."""
    path = tmp_path / "v1.sqlite"
    raw = sqlite3.connect(path, isolation_level=None)
    try:
        for statement in store.MIGRATION_SQL_V1:
            raw.execute(statement)
        raw.execute(
            "INSERT INTO schema_migrations (version, name) VALUES (1, 'initial mirror schema')"
        )
        raw.execute("PRAGMA user_version = 1")
        raw.execute(
            "INSERT INTO metrics_daily (date_local, n, coverage_pct, gap_count, mean, "
            "tir_pct, below_pct, above_pct, cv_pct, gmi_pct, insufficient_data, code_version) "
            "VALUES ('2026-11-10', 288, 100.0, 0, 124.6, 97.9, 0.0, 2.1, 20.3, 6.3, 0, ?)",
            (store.CODE_VERSION,),
        )
    finally:
        raw.close()

    connection = store.connect(path, create_parents=False)
    try:
        assert store.apply_migrations(connection) == (2, 3)
        row = connection.execute(
            "SELECT date_local, n, n_excluded, mean FROM metrics_daily"
        ).fetchone()
        assert tuple(row) == ("2026-11-10", 288, 0, 124.6)
        # The new column is a count, not a licence: it cannot go negative.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO metrics_daily (date_local, n, n_excluded, coverage_pct, "
                "gap_count, insufficient_data, code_version) "
                "VALUES ('2026-11-11', 0, -1, 0.0, 0, 1, 'x')"
            )
    finally:
        connection.close()


def test_a_v2_row_that_cannot_support_a_number_becomes_the_gate_s_refusal(tmp_path):
    """The one shape v2 allowed and v3 forbids: coverage fine, but too few readings.

    A derived table is rebuilt, never trusted, so the migration cannot fail on a legacy row
    and cannot keep a claim the gate forbids. Date, ``n`` and coverage survive; the numbers
    are dropped and ``insufficient_data`` is set.
    """
    path = tmp_path / "v2.sqlite"
    raw = sqlite3.connect(path, isolation_level=None)
    try:
        for statement in store.MIGRATION_SQL_V1:
            raw.execute(statement)
        raw.execute(
            "INSERT INTO schema_migrations (version, name) VALUES (1, 'initial mirror schema')"
        )
        raw.execute(
            "ALTER TABLE metrics_daily ADD COLUMN n_excluded INTEGER NOT NULL DEFAULT 0 "
            "CHECK (n_excluded >= 0)"
        )
        raw.execute(
            "INSERT INTO schema_migrations (version, name) "
            "VALUES (2, 'metrics_daily: record excluded readings')"
        )
        raw.execute("PRAGMA user_version = 2")
        raw.execute(
            "INSERT INTO metrics_daily (date_local, n, n_excluded, coverage_pct, gap_count, "
            "mean, tir_pct, below_pct, above_pct, cv_pct, gmi_pct, insufficient_data, "
            "code_version) VALUES ('2026-11-10', 5, 283, 85.0, 1, 124.6, 100.0, 0.0, 0.0, "
            "20.3, 6.3, 0, ?)",
            (store.CODE_VERSION,),
        )
    finally:
        raw.close()

    connection = store.connect(path, create_parents=False)
    try:
        assert store.apply_migrations(connection) == (3,)
        stored = connection.execute(
            "SELECT n, n_excluded, coverage_pct, gap_count, mean, tir_pct, insufficient_data "
            "FROM metrics_daily"
        ).fetchone()
        assert tuple(stored) == (5, 283, 85.0, 1, None, None, 1)
        # And the rebuilt table is now the strict one.
        with pytest.raises(sqlite3.IntegrityError):
            insert_daily(connection, n=store.MIN_N - 1, coverage_pct=85.0)
    finally:
        connection.close()


def test_migrations_are_idempotent_and_preserve_rows(conn):
    insert_entries(conn, load("entries_clean_day.json"))
    before = conn.execute("SELECT count(*) FROM entries_raw").fetchone()[0]

    assert store.apply_migrations(conn) == (), "a second pass must apply nothing"
    assert store.schema_version(conn) == store.MIGRATIONS[-1].version
    assert conn.execute("SELECT count(*) FROM entries_raw").fetchone()[0] == before


def test_a_database_newer_than_the_code_is_refused(tmp_path):
    path = tmp_path / "future.sqlite"
    connection = store.connect(path)
    try:
        store.apply_migrations(connection)
        connection.execute("PRAGMA user_version = 99")
        with pytest.raises(store.SchemaError, match="newer than this code"):
            store.apply_migrations(connection)
        with pytest.raises(store.SchemaError):
            store.require_schema(connection)
    finally:
        connection.close()


def test_require_schema_refuses_an_empty_database(tmp_path):
    connection = store.connect(tmp_path / "empty.sqlite")
    try:
        with pytest.raises(store.SchemaError):
            store.require_schema(connection)
    finally:
        connection.close()


def test_schema_construction_is_byte_identical_across_databases(tmp_path):
    """No clock, no randomness, no environment: the DDL is a pure function of the code."""
    def snapshot(path: Path) -> list[tuple]:
        connection = store.connect(path)
        try:
            store.apply_migrations(connection)
            return [
                (row["type"], row["name"], row["sql"])
                for row in connection.execute(
                    "SELECT type, name, sql FROM sqlite_master"
                    " WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
                )
            ]
        finally:
            connection.close()

    assert snapshot(tmp_path / "a.sqlite") == snapshot(tmp_path / "b.sqlite")


# --- the fixtures load verbatim ---------------------------------------------------


@pytest.mark.parametrize("name", ENTRY_FILES)
def test_fixture_days_load_verbatim(conn, name):
    rows = load(name)
    insert_entries(conn, rows)

    stored = conn.execute(
        "SELECT _id, sgv, date, dateString, type, direction, device, delta"
        " FROM v_live_entries ORDER BY date"
    ).fetchall()
    assert [tuple(row) for row in stored] == [
        (row["_id"], row["sgv"], row["date"], row["dateString"], row["type"],
         row["direction"], row["device"], row["delta"])
        for row in rows
    ]


def test_the_treatment_fixture_loads_and_dates_the_warmup(conn):
    insert_treatments(conn, load("treatments_sensor_start.json"))

    (event,) = conn.execute(
        "SELECT eventType, created_at, date FROM treatments_raw"
    ).fetchall()
    assert event["eventType"] == "Sensor Start"
    assert event["created_at"] == "2026-11-12T00:00:00.000-06:00"
    assert event["date"] == int(datetime(2026, 11, 12, tzinfo=CHICAGO).timestamp() * 1000)


def test_entry_order_by_epoch_ms_matches_the_payload_and_never_uses_date_string(conn):
    rows = load("entries_gap_day.json")
    insert_entries(conn, rows)
    by_date = conn.execute("SELECT _id FROM entries_raw ORDER BY date").fetchall()
    by_string = conn.execute("SELECT _id FROM entries_raw ORDER BY dateString").fetchall()
    assert [row["_id"] for row in by_date] == [row["_id"] for row in rows]
    # The display string happens to sort the same in standard time; the instant is the
    # contract, and in DST the string would reorder. Pin the parsed value, not the text.
    for row in conn.execute("SELECT _id, date, dateString FROM entries_raw").fetchall():
        parsed = datetime.fromisoformat(row["dateString"])
        assert int(parsed.timestamp() * 1000) == row["date"]
    assert len(by_string) == len(by_date)


# --- append-only -----------------------------------------------------------------


@pytest.mark.parametrize("table", store.RAW_TABLES)
def test_raw_rows_cannot_be_updated(conn, table):
    seed(conn, table)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        if table == "entries_raw":
            conn.execute("UPDATE entries_raw SET sgv = 300")
        elif table == "treatments_raw":
            conn.execute("UPDATE treatments_raw SET carbs = 99")
        else:
            conn.execute("UPDATE imports_raw SET glucose_mgdl = 300")


@pytest.mark.parametrize("table", store.RAW_TABLES)
def test_raw_rows_cannot_be_deleted(conn, table):
    seed(conn, table)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute(f"DELETE FROM {table}")


@pytest.mark.parametrize("table", store.RAW_TABLES)
def test_insert_or_replace_cannot_overwrite_a_raw_row(conn, table):
    """``INSERT OR REPLACE`` is a silent delete+insert; ``recursive_triggers`` makes it loud.

    Without that pragma SQLite deletes the conflicting row without firing the delete
    trigger, so the row would be silently rewritten — verified against a bare table while
    writing this test: with the pragma off the value changed, with it on the write aborted
    and the original survived.
    """
    seed(conn, table)
    expected = first_value(conn, table)

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        if table == "entries_raw":
            conn.execute(
                ENTRY_INSERT.replace("INSERT INTO", "INSERT OR REPLACE INTO"),
                {**load("entries_clean_day.json")[0], "fetched_at": FETCHED_AT, "sgv": 300},
            )
        elif table == "treatments_raw":
            conn.execute(
                TREATMENT_INSERT.replace("INSERT INTO", "INSERT OR REPLACE INTO"),
                {**load("treatments_sensor_start.json")[0], "carbs": 99, "notes": None,
                 "enteredBy": None, "fetched_at": FETCHED_AT},
            )
        else:
            conn.execute(
                IMPORT_INSERT.replace("INSERT INTO", "INSERT OR REPLACE INTO"),
                {**import_rows()[0], "glucose_mgdl": 300},
            )

    assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 1
    assert first_value(conn, table) == expected


def first_value(conn: sqlite3.Connection, table: str) -> object:
    """One representative column of the single seeded row."""
    column = {
        "entries_raw": "sgv",
        "treatments_raw": "carbs",
        "imports_raw": "glucose_mgdl",
    }[table]
    return conn.execute(f"SELECT {column} FROM {table}").fetchone()[0]


@pytest.mark.parametrize("table", store.RAW_TABLES)
def test_insert_or_ignore_is_the_only_dedupe_path(conn, table):
    """The ETL's re-run path: ignored, not updated, and the original value survives."""
    seed(conn, table)
    before = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    if table == "entries_raw":
        row = {**load("entries_clean_day.json")[0], "fetched_at": FETCHED_AT, "sgv": 300}
        conn.execute(ENTRY_INSERT.replace("INSERT INTO", "INSERT OR IGNORE INTO"), row)
        stored = conn.execute("SELECT sgv FROM entries_raw").fetchone()[0]
        assert stored == load("entries_clean_day.json")[0]["sgv"]
    elif table == "treatments_raw":
        row = {**load("treatments_sensor_start.json")[0], "carbs": 99,
               "fetched_at": FETCHED_AT}
        conn.execute(TREATMENT_INSERT.replace("INSERT INTO", "INSERT OR IGNORE INTO"), row)
        stored = conn.execute("SELECT carbs FROM treatments_raw").fetchone()[0]
        assert stored is None
    else:
        row = {**import_rows()[0], "glucose_mgdl": 300}
        conn.execute(IMPORT_INSERT.replace("INSERT INTO", "INSERT OR IGNORE INTO"), row)
        stored = conn.execute("SELECT glucose_mgdl FROM imports_raw").fetchone()[0]
        assert stored == import_rows()[0]["glucose_mgdl"]

    assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == before


def seed(conn: sqlite3.Connection, table: str) -> None:
    """One valid row in the named raw table."""
    if table == "entries_raw":
        insert_entries(conn, load("entries_clean_day.json")[:1])
    elif table == "treatments_raw":
        insert_treatments(conn, load("treatments_sensor_start.json"))
    else:
        conn.execute(IMPORT_INSERT, import_rows()[0])


# --- no fabricated values ---------------------------------------------------------


@pytest.mark.parametrize("sgv", [0, -5, "abc"])
def test_a_fabricated_glucose_value_cannot_be_stored(conn, sgv):
    """A zero-fill or a forward-fill of the wrong type is a schema error, not a review note."""
    row = {**load("entries_clean_day.json")[0], "fetched_at": FETCHED_AT, "sgv": sgv}
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(ENTRY_INSERT, row)


def test_a_missing_glucose_value_is_allowed_but_a_missing_timestamp_is_not(conn):
    row = {**load("entries_clean_day.json")[0], "fetched_at": FETCHED_AT, "sgv": None}
    conn.execute(ENTRY_INSERT, row)  # a cal/mbg row may carry no sgv
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(ENTRY_INSERT, {**row, "_id": "6af600000000000000000001", "date": 0})


def test_an_unknown_entry_type_is_refused(conn):
    row = {**load("entries_clean_day.json")[0], "fetched_at": FETCHED_AT, "type": "prediction"}
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(ENTRY_INSERT, row)


# --- the coverage gate lives in the table -----------------------------------------


def test_metrics_daily_refuses_a_number_below_the_coverage_gate(conn):
    with pytest.raises(sqlite3.IntegrityError):
        insert_daily(conn, coverage_pct=69.9)
    with pytest.raises(sqlite3.IntegrityError):
        insert_daily(conn, coverage_pct=store.MIN_COVERAGE_PCT - 0.1)


def test_metrics_daily_accepts_the_gate_exactly_at_seventy(conn):
    insert_daily(conn, coverage_pct=store.MIN_COVERAGE_PCT)
    stored = conn.execute("SELECT coverage_pct, insufficient_data FROM metrics_daily").fetchone()
    assert (stored["coverage_pct"], stored["insufficient_data"]) == (70.0, 0)


def test_metrics_daily_accepts_insufficient_data_with_coverage_still_recorded(conn):
    """Coverage is printed first even when it is the reason there is no number."""
    insert_daily(
        conn, coverage_pct=42.0, n=121, insufficient_data=1,
        mean=None, tir_pct=None, below_pct=None, above_pct=None, cv_pct=None, gmi_pct=None,
    )
    stored = conn.execute(
        "SELECT coverage_pct, n, mean, insufficient_data FROM metrics_daily"
    ).fetchone()
    assert tuple(stored) == (42.0, 121, None, 1)


def test_metrics_daily_refuses_insufficient_data_that_carries_a_number(conn):
    with pytest.raises(sqlite3.IntegrityError):
        insert_daily(conn, coverage_pct=42.0, insufficient_data=1)


def test_metrics_daily_refuses_a_half_written_metric_row(conn):
    for column in ("mean", "tir_pct", "below_pct", "above_pct", "cv_pct", "gmi_pct"):
        with pytest.raises(sqlite3.IntegrityError):
            insert_daily(conn, **{column: None})


def test_metrics_daily_refuses_an_empty_day_that_claims_a_metric(conn):
    with pytest.raises(sqlite3.IntegrityError):
        insert_daily(conn, n=0)


def test_metrics_daily_refuses_a_number_with_too_few_readings(conn):
    """The min_n half is DDL since v3 — not just a constant the metrics module happens to use."""
    with pytest.raises(sqlite3.IntegrityError):
        insert_daily(conn, n=store.MIN_N - 1, coverage_pct=100.0)
    insert_daily(conn, n=store.MIN_N, coverage_pct=store.MIN_COVERAGE_PCT)
    stored = conn.execute("SELECT n, coverage_pct, insufficient_data FROM metrics_daily").fetchone()
    assert tuple(stored) == (store.MIN_N, 70.0, 0)


def test_metrics_windows_refuses_a_number_with_too_few_readings(conn):
    with pytest.raises(sqlite3.IntegrityError):
        insert_window(conn, n=store.MIN_N - 1)  # the window fixture carries a full metric row
    insert_window(conn, window_start="2026-11-17", n=store.MIN_N)


def test_metrics_windows_enforces_the_same_gate(conn):
    insert_window(conn)
    with pytest.raises(sqlite3.IntegrityError):
        insert_window(conn, window_start="2026-11-17", coverage_pct=69.9)
    with pytest.raises(sqlite3.IntegrityError):
        insert_window(conn, window_start="2026-11-17", insufficient_data=1)
    insert_window(
        conn, window_start="2026-11-17", n=12, coverage_pct=8.3, insufficient_data=1,
        mean=None, tir_pct=None, below_pct=None, above_pct=None, cv_pct=None, gmi_pct=None,
    )
    assert conn.execute("SELECT count(*) FROM metrics_windows").fetchone()[0] == 2


def test_a_local_date_is_a_date_not_a_timestamp(conn):
    with pytest.raises(sqlite3.IntegrityError):
        insert_daily(conn, date_local="2026-11-10T00:00:00-06:00")
    with pytest.raises(sqlite3.IntegrityError):
        insert_window(conn, window_start="11/10/2026")


def test_derived_tables_can_be_rebuilt_while_raw_tables_cannot(conn):
    insert_entries(conn, load("entries_clean_day.json")[:1])
    insert_daily(conn)
    conn.execute(
        "INSERT INTO quality_flags (entry_id, flag, detail) VALUES (?, 'warmup', '')",
        (load("entries_clean_day.json")[0]["_id"],),
    )

    conn.execute("DELETE FROM metrics_daily")
    conn.execute("DELETE FROM quality_flags")
    assert conn.execute("SELECT count(*) FROM metrics_daily").fetchone()[0] == 0
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM entries_raw")


def test_quality_flags_accept_the_documented_vocabulary_and_nothing_else(conn):
    entry_id = load("entries_clean_day.json")[0]["_id"]
    for flag in store.FLAGS:
        conn.execute(
            "INSERT INTO quality_flags (entry_id, flag, detail) VALUES (?, ?, '')",
            (entry_id, flag),
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO quality_flags (entry_id, flag, detail) VALUES (?, 'good', '')",
            (entry_id,),
        )


# --- imports stay out of the live series ------------------------------------------


def test_imports_cannot_close_the_live_hole(conn):
    """The gap-day fixture plus the CSV that covers it: the view must still show 75 %."""
    live = load("entries_gap_day.json")
    insert_entries(conn, live)
    insert_imports(conn)

    assert conn.execute("SELECT count(*) FROM entries_raw").fetchone()[0] == len(live)
    assert conn.execute("SELECT count(*) FROM imports_raw").fetchone()[0] == 288

    by_clock = {row["dateString"][11:16]: row["date"] for row in live}
    start, end = by_clock["01:55"], by_clock["08:00"]  # the edges of the hole

    inside_live = conn.execute(
        "SELECT count(*) FROM v_live_entries WHERE date > ? AND date < ?", (start, end)
    ).fetchone()[0]
    inside_imports = conn.execute(
        "SELECT count(*) FROM imports_raw WHERE ts_utc_ms > ? AND ts_utc_ms < ?", (start, end)
    ).fetchone()[0]
    assert inside_live == 0, "an imported row reached the live view"
    assert inside_imports == 72, "the CSV is supposed to cover the hole (that is the trap)"

    coverage = conn.execute("SELECT count(*) FROM v_live_entries").fetchone()[0] / 288 * 100
    assert coverage == 75.0


def test_the_import_clock_resolves_to_the_same_instant_as_the_live_row(conn):
    """Local wall clock without an offset, so the zone must be attached explicitly."""
    insert_imports(conn)
    stored = conn.execute(
        "SELECT ts_utc_ms FROM imports_raw WHERE ts_local = '2026-11-11 00:00'"
    ).fetchone()[0]
    live = next(
        row for row in load("entries_gap_day.json")
        if row["dateString"].startswith("2026-11-11T00:00")
    )
    assert stored == live["date"]
    # A UTC-default parse would be six hours off; that difference is the whole test.
    utc_midnight = int(datetime(2026, 11, 11, tzinfo=ZoneInfo("UTC")).timestamp() * 1000)
    assert stored != utc_midnight


def test_imports_must_name_their_exporter_and_cannot_claim_to_be_live(conn):
    for source in ("live", "nightscout", ""):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(IMPORT_INSERT, {**import_rows()[0], "source": source})


def test_a_blank_csv_value_stays_null(conn):
    insert_imports(conn)
    blanks = conn.execute(
        "SELECT ts_local, glucose_mgdl FROM imports_raw WHERE glucose_mgdl IS NULL ORDER BY row_no"
    ).fetchall()
    assert [row["ts_local"] for row in blanks] == ["2026-11-11 14:35", "2026-11-11 14:40"]
    assert all(row["glucose_mgdl"] is None for row in blanks)
    assert conn.execute(
        "SELECT count(*) FROM imports_raw WHERE glucose_mgdl = 0"
    ).fetchone()[0] == 0


def test_no_view_unions_imports_into_the_live_series(conn):
    views = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'view' ORDER BY name"
    ).fetchall()
    assert views, "the live read path is defined as a view; it must exist"
    for view in views:
        assert "imports_raw" not in view["sql"], f"{view['name']} can see imports_raw"


# --- the schema and the code agree, and neither reads a clock ---------------------


def test_the_ddl_literals_match_the_module_constants():
    ddl = "\n".join(store.MIGRATION_SQL_V1)
    assert f"coverage_pct >= {store.MIN_COVERAGE_PCT}" in ddl
    for flag in store.FLAGS:
        assert f"'{flag}'" in ddl
    for table in store.RAW_TABLES + store.DERIVED_TABLES:
        assert f"CREATE TABLE {table}" in ddl

    # v3 restates the gate with both halves; the numbers come from the same constants.
    v3 = "\n".join(store.MIGRATION_SQL_V3)
    assert v3.count(f"coverage_pct >= {store.MIN_COVERAGE_PCT} AND n >= {store.MIN_N}") == 2


def test_the_store_module_never_reads_a_clock_or_a_random_source():
    source = (REPO_ROOT / "src" / "glucoseledger" / "store.py").read_text(encoding="utf-8")
    for forbidden in ("time.time(", "datetime.now(", "utcnow(", "random.", "uuid4"):
        assert forbidden not in source, f"store.py uses {forbidden}"


# --- CLI -------------------------------------------------------------------------


def test_cli_init_is_idempotent_and_info_reports_counts(tmp_path, capsys):
    path = tmp_path / "cli.sqlite"

    assert store.main(["init", "--db", str(path)]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["applied_versions"] == [1, 2, 3]
    assert first["schema"]["ok"] is True
    assert first["row_counts"]["entries_raw"] == 0

    assert store.main(["init", "--db", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["applied_versions"] == []

    assert store.main(["info", "--db", str(path)]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["action"] == "info"
    assert info["schema"]["schema_version"] == store.LATEST_VERSION
    assert "applied_versions" not in info


def test_cli_info_refuses_a_missing_database(tmp_path, capsys):
    assert store.main(["info", "--db", str(tmp_path / "nope.sqlite")]) == 2
    captured = capsys.readouterr()
    assert "no database" in captured.err
    assert captured.out == ""


def test_the_module_entry_point_actually_runs(tmp_path):
    """``python -m`` needs the ``__main__`` guard; calling ``main()`` in-process hides that."""
    path = tmp_path / "entry.sqlite"
    completed = subprocess.run(
        [sys.executable, "-m", "glucoseledger.store", "init", "--db", str(path)],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["applied_versions"] == [1, 2, 3]
    assert payload["schema"]["schema_version"] == store.LATEST_VERSION
