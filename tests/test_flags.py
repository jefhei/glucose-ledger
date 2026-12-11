"""M4-T2 — ``quality_flags``: what the rules must catch, and what they must leave alone.

The fixtures are the specification again. Each test pins a rule against the day that was
built for it (a hole, a warmup, an artefactual night dip) and — just as importantly — pins
the cases the rule must *not* fire on, because a flag that changes a statistic is the one
thing here that can silently move a number.

What is pinned:

* a gap is flagged on the reading before it, names its window, and excludes nothing;
* warmup is dated by the ``Sensor Start`` treatment, never guessed from the curve, and the
  readings inside its window leave the statistics — the mean of a day is unchanged by adding
  an excluded reading;
* a second session's start marks the seam without deleting either side;
* a night-time compression dip is flagged as one episode, excluded, and still in
  ``entries_raw`` with every low intact;
* the same dip shape at noon, a dip that keeps falling, and a dip that follows a descent are
  not flagged;
* imports raise nothing, a rebuild is idempotent, and the JSON is byte-identical across runs.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from glucoseledger import cli, flags, importer, ingest, metrics, store

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
CHICAGO = ZoneInfo("America/Chicago")

CLEAN = json.loads((FIXTURES / "entries_clean_day.json").read_text(encoding="utf-8"))
GAP = json.loads((FIXTURES / "entries_gap_day.json").read_text(encoding="utf-8"))
WARMUP = json.loads((FIXTURES / "entries_warmup_day.json").read_text(encoding="utf-8"))
COMPRESSION = json.loads(
    (FIXTURES / "entries_compression_day.json").read_text(encoding="utf-8")
)
SENSOR_START = json.loads(
    (FIXTURES / "treatments_sensor_start.json").read_text(encoding="utf-8")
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


def sensor_start(connection: sqlite3.Connection, *, at: str | None = None) -> None:
    """Mirror the fixture's ``Sensor Start``, or a synthetic one at a local ISO instant.

    The treatment writer requires every documented column to be present, even when NULL.
    """
    rows = [{**row, "carbs": None} for row in SENSOR_START]
    if at is not None:
        rows = [{**rows[0], "_id": "feedfacefeedfacefeed0001", "date": local_ms(at)}]
    ingest.write_treatments(connection, rows, fetched_at=FETCHED_AT)


def local_ms(text: str) -> int:
    """Epoch ms for a ``YYYY-MM-DDTHH:MM`` wall clock in ``America/Chicago``."""
    return int(datetime.fromisoformat(text).replace(tzinfo=CHICAGO).timestamp() * 1000)


def row_at(rows, local_time: str) -> dict:
    """The fixture row whose local wall clock reads ``HH:MM`` on its own date."""
    for row in rows:
        if row["dateString"][11:16] == local_time:
            return row
    raise AssertionError(f"no fixture row at {local_time}")


def synthetic(
    values,
    *,
    start: str,
    day: str = "2026-11-13",
    prefix: str = "c0ffee",
) -> list[dict]:
    """A hand-built 5-minute series, for the shapes no fixture provides."""
    base = local_ms(start)
    rows = []
    for index, value in enumerate(values):
        ms = base + index * 5 * 60 * 1000
        rows.append(
            {
                "_id": f"{prefix}{ms:012x}{index:04x}",
                "sgv": value,
                "date": ms,
                "dateString": datetime.fromtimestamp(ms / 1000, tz=CHICAGO).isoformat(
                    timespec="milliseconds"
                ),
                "type": "sgv",
                "direction": "Flat",
                "device": "xDrip-LimiTTer",
                "delta": None,
            }
        )
    assert rows[0]["date"] == base
    assert day in rows[0]["dateString"]
    return rows


def ids(rows) -> set[str]:
    return {row["_id"] for row in rows}


def flagged(flag_set: flags.FlagSet, name: str) -> list[flags.Flag]:
    return [flag for flag in flag_set.flags if flag.flag == name]


# --- gaps ---------------------------------------------------------------------------


def test_a_gap_is_flagged_on_the_reading_before_it_and_excludes_nothing(conn):
    load(conn, GAP)
    flag_set = flags.compute(conn)

    (gap,) = flagged(flag_set, "gap")
    before = row_at(GAP, "01:55")
    assert gap.entry_id == before["_id"]
    assert gap.detail == "2026-11-11T01:55/08:00"
    # A hole is absence, not a biased value: nothing is left out of the denominator.
    assert flag_set.excluded == frozenset()
    assert conn.execute("SELECT count(*) FROM entries_raw").fetchone()[0] == len(GAP)


def test_a_full_csv_day_cannot_suppress_or_raise_a_flag(conn):
    importer.import_file(conn, FIXTURES / "lingo_export.csv", ingested_at=FETCHED_AT)
    assert flags.compute(conn).flags == ()

    load(conn, GAP)
    assert len(flagged(flags.compute(conn), "gap")) == 1


# --- warmup -------------------------------------------------------------------------


def test_warmup_is_dated_by_the_treatment_and_the_boundary_is_the_first_reading(conn):
    load(conn, WARMUP)
    sensor_start(conn)
    flag_set = flags.compute(conn)

    (warmup,) = flagged(flag_set, "warmup")
    assert warmup.entry_id == WARMUP[0]["_id"]  # 02:05, the first reading after warmup
    assert warmup.detail == "2026-11-12T00:00/02:00"
    # Stelo reports nothing during its warmup, so no reading is inside the window here.
    assert flag_set.excluded == frozenset()
    assert flagged(flag_set, "sensor_change") == []
    assert flagged(flag_set, "compression_suspect") == []


def test_a_reading_inside_the_warmup_window_leaves_the_statistics(conn):
    early = dict(WARMUP[0])
    early["_id"] = "aaaabbbbccccddddeeee0001"
    early["date"] = local_ms("2026-11-12T01:00")
    early["dateString"] = "2026-11-12T01:00:00.000-06:00"
    load(conn, [early])
    load(conn, WARMUP)
    sensor_start(conn)

    flag_set = flags.compute(conn)
    assert flag_set.excluded == frozenset({early["_id"]})
    assert [flag.entry_id for flag in flagged(flag_set, "warmup")] == [early["_id"]]

    (row,) = metrics.compute_daily(conn)
    # Presence grows by one; the numbers do not move, because the added value is excluded.
    assert row.n == 263
    assert row.n_excluded == 1
    assert row.coverage_pct == 91.7  # 264 / 288
    assert row.mean == 132.1
    assert row.gap_count == 1  # 01:00 -> 02:05 is 65 minutes
    # The excluded reading is still there; exclusion is not deletion.
    assert conn.execute(
        "SELECT count(*) FROM entries_raw WHERE _id = ?", (early["_id"],)
    ).fetchone()[0] == 1


def test_a_sensor_start_that_stays_dark_is_not_called_a_warmup(conn):
    """The first reading arrives a day later: that is a coverage story, not a warmup flag."""
    load(conn, COMPRESSION)
    sensor_start(conn)  # 2026-11-12 00:00, ~22 h before the first reading

    flag_set = flags.compute(conn)
    assert flagged(flag_set, "warmup") == []
    assert len(flag_set.excluded) == 8  # the compression episode only, dated 2026-11-13


# --- sensor-change seam -------------------------------------------------------------


def test_a_second_start_marks_the_seam_and_neither_side_is_deleted(conn):
    load(conn, CLEAN)
    sensor_start(conn, at="2026-11-10T12:00")

    flag_set = flags.compute(conn)

    (seam,) = flagged(flag_set, "sensor_change")
    assert seam.entry_id == row_at(CLEAN, "11:55")["_id"]
    assert seam.detail == "2026-11-10T12:00"

    (warmup,) = flagged(flag_set, "warmup")
    assert warmup.entry_id == row_at(CLEAN, "12:00")["_id"]
    assert warmup.detail == "2026-11-10T12:00/14:00"

    inside = [row for row in CLEAN if "2026-11-10T12:00" <= row["dateString"] < "2026-11-10T14:00"]
    assert flag_set.excluded == frozenset(ids(inside))
    assert len(inside) == 24

    (row,) = metrics.compute_daily(conn)
    assert row.n == 288 - 24
    assert row.n_excluded == 24
    assert row.coverage_pct == 100.0  # presence, not analysis
    kept = [entry["sgv"] for entry in CLEAN if entry["_id"] not in flag_set.excluded]
    assert row.mean == round(sum(kept) / len(kept), 1)
    assert conn.execute("SELECT count(*) FROM entries_raw").fetchone()[0] == 288


def test_two_starts_seconds_apart_cannot_double_flag_a_reading(conn):
    """``quality_flags`` is keyed on ``(entry_id, flag)``: a duplicated event must not collide."""
    load(conn, CLEAN)
    noon = local_ms("2026-11-10T12:00")
    rows = [
        {
            **SENSOR_START[0],
            "carbs": None,
            "_id": f"feedfacefeedfacefeed{i:04d}",
            "date": noon + 30_000 + i * 10_000,
        }
        for i in (1, 2)
    ]
    ingest.write_treatments(conn, rows, fetched_at=FETCHED_AT)

    flag_set = flags.compute(conn)
    # Both starts see the 12:05 reading as their first, so they agree on one warmup flag.
    assert [(flag.entry_id, flag.detail) for flag in flagged(flag_set, "warmup")] == [
        (row_at(CLEAN, "12:05")["_id"], "2026-11-10T12:00/14:00")
    ]
    assert flags.write(conn, flag_set.flags) == len(flag_set.flags)


# --- compression-suspect ------------------------------------------------------------


def test_the_night_dip_is_one_episode_excluded_and_still_in_the_table(conn):
    load(conn, COMPRESSION)
    flag_set = flags.compute(conn)

    episode = flagged(flag_set, "compression_suspect")
    assert len(episode) == 8
    assert {flag.detail for flag in episode} == {"2026-11-13T02:45/03:20"}
    assert flag_set.excluded == frozenset(flag.entry_id for flag in episode)

    lows = [row for row in COMPRESSION if row["sgv"] < 70]
    assert len(lows) == 4
    for low in lows:
        assert low["_id"] in flag_set.excluded
        stored = conn.execute(
            "SELECT sgv FROM entries_raw WHERE _id = ?", (low["_id"],)
        ).fetchone()
        assert stored["sgv"] == low["sgv"], "a flagged reading was deleted or rewritten"

    (row,) = metrics.compute_daily(conn)
    assert row.n == 280
    assert row.n_excluded == 8
    assert row.coverage_pct == 100.0
    # The artefactual lows are out of the statistics; they are still in the flag list.
    assert row.below_pct == 0.0
    assert row.tir_pct == 97.9


def test_the_same_dip_at_noon_is_not_flagged(conn):
    shape = [95, 93, 92, 71, 56, 48, 52, 66, 78, 86, 92, 95]
    load(conn, synthetic(shape, start="2026-11-13T12:00"))

    flag_set = flags.compute(conn)
    assert flagged(flag_set, "compression_suspect") == []
    assert flag_set.excluded == frozenset()


def test_a_dip_that_keeps_falling_is_not_flagged(conn):
    """A trend has no recovery, and a trend is not an artefact."""
    shape = [95, 95, 92, 71, 56, 48, 45, 43, 42, 41, 40, 39]
    load(conn, synthetic(shape, start="2026-11-13T02:45"))

    flag_set = flags.compute(conn)
    assert flagged(flag_set, "compression_suspect") == []


def test_a_dip_after_a_descent_has_no_stable_stretch_and_is_not_flagged(conn):
    load(
        conn,
        synthetic(
            [140, 120, 100, 80, 60, 48, 52, 66, 78, 86, 92, 95],
            start="2026-11-13T02:15",
        ),
    )

    flag_set = flags.compute(conn)
    assert flagged(flag_set, "compression_suspect") == []


# --- the derived table --------------------------------------------------------------


def test_rebuilding_is_idempotent_and_byte_identical(conn):
    load(conn, GAP)
    load(conn, WARMUP)
    load(conn, COMPRESSION)
    sensor_start(conn)

    first = flags.rebuild(conn)
    first_json = json.dumps(first.as_json(), sort_keys=True)
    first_rows = conn.execute(
        "SELECT entry_id, flag, detail FROM quality_flags ORDER BY entry_id, flag"
    ).fetchall()

    second = flags.rebuild(conn)
    assert json.dumps(second.as_json(), sort_keys=True) == first_json
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT entry_id, flag, detail FROM quality_flags ORDER BY entry_id, flag"
        )
    ] == [tuple(row) for row in first_rows]
    assert len(first_rows) == len(first.flags)


def test_a_rebuild_replaces_stale_flags_and_never_touches_the_raw_tables(conn):
    load(conn, GAP)
    conn.execute(
        "INSERT INTO quality_flags (entry_id, flag, detail) VALUES ('stale', 'warmup', '')"
    )
    before = conn.execute("SELECT count(*) FROM entries_raw").fetchone()[0]

    flag_set = flags.rebuild(conn)

    stored = [tuple(row) for row in conn.execute("SELECT entry_id, flag FROM quality_flags")]
    assert ("stale", "warmup") not in stored
    assert len(stored) == len(flag_set.flags)
    assert conn.execute("SELECT count(*) FROM entries_raw").fetchone()[0] == before


def test_status_reports_the_flag_counts(conn):
    load(conn, COMPRESSION)
    flags.rebuild(conn)

    payload = cli.status_report(conn, database=":memory:")
    assert payload["quality_flags"]["rows"] == 8
    assert payload["quality_flags"]["by_flag"] == {"compression_suspect": 8}


def test_the_flag_counts_cover_the_whole_vocabulary():
    assert flags.FLAGS == store.FLAGS
    empty = flags.FlagSet(flags=(), excluded=frozenset())
    assert empty.counts == {"warmup": 0, "gap": 0, "compression_suspect": 0, "sensor_change": 0}


# --- CLI ------------------------------------------------------------------------------


def test_the_cli_previews_without_writing_and_writes_on_request(tmp_path, capsys):
    path = tmp_path / "mirror.sqlite"
    connection = store.connect(path)
    store.apply_migrations(connection)
    load(connection, COMPRESSION)
    connection.close()

    assert flags.main(["--db", str(path)]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["action"] == "flags"
    assert preview["written"] == 0
    assert preview["excluded"] == 8
    assert preview["by_flag"]["compression_suspect"] == 8

    connection = store.connect(path, create_parents=False)
    try:
        assert connection.execute("SELECT count(*) FROM quality_flags").fetchone()[0] == 0
    finally:
        connection.close()

    assert flags.main(["--db", str(path), "--write"]) == 0
    written = json.loads(capsys.readouterr().out)
    assert written["written"] == 8
    assert written["flags"] == preview["flags"]

    connection = store.connect(path, create_parents=False)
    try:
        assert connection.execute("SELECT count(*) FROM quality_flags").fetchone()[0] == 8
    finally:
        connection.close()


def test_the_text_render_is_plain_and_names_the_exclusions(tmp_path, capsys):
    path = tmp_path / "mirror.sqlite"
    connection = store.connect(path)
    store.apply_migrations(connection)
    load(connection, COMPRESSION)
    connection.close()

    assert flags.main(["--db", str(path), "--format", "text"]) == 0
    text = capsys.readouterr().out

    assert "compression_suspect" in text
    assert "2026-11-13T02:45/03:20" in text
    assert "8 excluded reading(s)" in text
    assert "|" not in text


def test_a_missing_mirror_is_an_operator_error(tmp_path, capsys):
    assert flags.main(["--db", str(tmp_path / "absent.sqlite")]) == 2
    assert "no database at" in capsys.readouterr().err


# --- one definition, two writers ------------------------------------------------------


def test_a_metrics_rebuild_writes_the_flags_it_used(conn):
    load(conn, GAP)
    load(conn, COMPRESSION)

    rows = metrics.rebuild_daily(conn)
    stored = sorted(
        tuple(row) for row in conn.execute("SELECT entry_id, flag, detail FROM quality_flags")
    )
    expected = sorted(
        (flag.entry_id, flag.flag, flag.detail) for flag in flags.compute(conn).flags
    )
    assert stored == expected
    day = {row.date_local: row for row in rows}["2026-11-13"]
    assert (day.n, day.n_excluded) == (280, 8)


def test_metrics_does_not_read_a_stale_flag_table(conn):
    """A stale table must never be able to change a number: the rules are recomputed."""
    load(conn, COMPRESSION)
    conn.execute(
        "INSERT INTO quality_flags (entry_id, flag, detail) "
        "SELECT _id, 'warmup', '' FROM entries_raw LIMIT 50"
    )

    (row,) = metrics.compute_daily(conn)
    assert (row.n, row.n_excluded) == (280, 8)


def test_a_dark_year_with_no_readings_is_a_no_op(conn):
    assert flags.compute(conn) == flags.FlagSet(flags=(), excluded=frozenset())
    assert flags.write(conn, ()) == 0


def test_no_wall_clock_no_random_source():
    source = (REPO_ROOT / "src" / "glucoseledger" / "flags.py").read_text(encoding="utf-8")
    for forbidden in ("time.time(", "datetime.now(", "utcnow(", "random.", "uuid4"):
        assert forbidden not in source, f"flags.py uses {forbidden}"
    assert "America/Chicago" in source
