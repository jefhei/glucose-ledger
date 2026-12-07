"""M3-T4 — the writer: one row per ``_id``, no overwrite, no silent drop.

The pager here is the same shape as the one in ``test_nightscout`` (it honours ``count`` and
``find[_id][$gt]``), plus a ``replay`` switch that ignores the filter — which is what a
second ETL run over a store that has not advanced looks like. Every test runs against a real
SQLite file created by ``make db-init``'s own migration code, so the append-only triggers and
the CHECK constraints are in force while the writer is exercised.

What is pinned:

* one sync mirrors every fixture row and nothing else;
* a second sync resumes at ``max(_id)`` and changes no count, and a replay of the same pages
  is absorbed by ``INSERT OR IGNORE`` with the stored bytes untouched (first copy wins);
* a row the schema would refuse raises instead of being silently ignored — ``OR IGNORE``
  must not become a hole in the data;
* ``fetched_at`` is the caller's, required, and validated; two runs over the same input
  serialise identically, and the module reads no clock;
* both pulls complete before either table is written, so a broken page on either endpoint
  leaves the mirror exactly as it was;
* the gap day stays a gap in the mirror — 216 rows and a 6 h 05 m hole, no filler.
"""

from __future__ import annotations

import json
import sqlite3
import urllib.parse
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from glucoseledger import ingest, store
from glucoseledger.authprobe import Response
from glucoseledger.config import SecretConfig
from glucoseledger.ingest import SyncReport, WriteError, watermark
from glucoseledger.nightscout import (
    NightscoutClient,
    ParseError,
    ProtocolError,
    parse_entries,
    parse_treatments,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
CHICAGO = ZoneInfo("America/Chicago")

CLEAN = json.loads((FIXTURES / "entries_clean_day.json").read_text(encoding="utf-8"))
GAP = json.loads((FIXTURES / "entries_gap_day.json").read_text(encoding="utf-8"))
TREATMENTS = json.loads((FIXTURES / "treatments_sensor_start.json").read_text(encoding="utf-8"))

#: Fixed instants, supplied by the "caller" exactly as the CLI will: nothing here reads a
#: clock, and neither may the code under test.
FETCHED_AT = 1_765_000_000_000
LATER = FETCHED_AT + 86_400_000

TOKEN = "5a" * 8
DUMMY_SECRET = "dummy-secret-no-client-reads-this-value-ever"


def _config() -> SecretConfig:
    return SecretConfig(
        api_secret=DUMMY_SECRET,
        read_token=TOKEN,
        bind_ip="192.168.0.10",
        host="192.168.0.10",
        port=1337,
        units="mg/dl",
        source_path=Path("/nonexistent/secret.env"),
    )


class FakeStore:
    """A Nightscout pager; ``replay`` ignores the watermark, as an unmoving store would."""

    def __init__(self, entries, treatments=None, *, replay: bool = False):
        self.entries = list(entries)
        self.treatments = list(treatments or [])
        self.replay = replay
        self.calls: list[str] = []
        self.broken: dict[str, str] = {}

    def __call__(self, url: str, timeout: float) -> Response:
        self.calls.append(url)
        parts = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qs(parts.query)
        count = int(query["count"][0])
        mark = query.get("find[_id][$gt]", [None])[0]
        rows = self.entries if parts.path == "/api/v1/entries.json" else self.treatments
        if self.replay or mark is None:
            page = rows[:count]
        else:
            page = [row for row in rows if row["_id"] > mark][:count]
        body = self.broken.get(parts.path, json.dumps(page))
        return Response(status=200, body=body)


class Sleeps:
    def __init__(self):
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def _client(store_: FakeStore, *, page_size: int = 100) -> NightscoutClient:
    return NightscoutClient(
        _config(), page_size=page_size, transport=store_, sleep=Sleeps(), max_attempts=2
    )


@pytest.fixture()
def conn(tmp_path):
    connection = store.connect(tmp_path / "mirror.sqlite")
    store.apply_migrations(connection)
    yield connection
    connection.close()


def count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])


def rows(conn: sqlite3.Connection, table: str, order: str = "_id") -> list[dict]:
    cursor = conn.execute(f"SELECT * FROM {table} ORDER BY {order}")
    return [dict(row) for row in cursor.fetchall()]


def next_object_id(base: str, step: int) -> str:
    return f"{int(base, 16) + step:024x}"


# --- the happy path --------------------------------------------------------------


def test_one_sync_mirrors_every_fixture_row_and_nothing_else(conn):
    report = ingest.sync(conn, _client(FakeStore(CLEAN, TREATMENTS)), fetched_at=FETCHED_AT)

    assert isinstance(report, SyncReport)
    assert report.entries.fetched == len(CLEAN) == 288
    assert report.entries.inserted == 288
    assert report.entries.already_present == 0
    assert report.entries.watermark_before is None
    assert report.entries.watermark_after == CLEAN[-1]["_id"]
    assert report.treatments.inserted == 1
    assert report.inserted == 289

    assert count(conn, "entries_raw") == 288
    assert count(conn, "treatments_raw") == 1
    assert count(conn, "imports_raw") == 0  # the live path never touches the import table

    stored = rows(conn, "entries_raw")
    assert [(row["_id"], row["sgv"], row["date"]) for row in stored] == [
        (row["_id"], row["sgv"], row["date"]) for row in CLEAN
    ]
    assert {row["fetched_at"] for row in stored} == {FETCHED_AT}


def test_the_mirror_holds_the_gap_day_as_a_gap(conn):
    ingest.sync(conn, _client(FakeStore(GAP)), fetched_at=FETCHED_AT)

    stored = rows(conn, "entries_raw", order="date")
    assert len(stored) == len(GAP) == 216

    stamps = [row["date"] for row in stored]
    biggest_hole = max(
        later - earlier for earlier, later in zip(stamps, stamps[1:], strict=False)
    )
    assert biggest_hole == 6 * 3600 * 1000 + 5 * 60 * 1000  # 01:55 -> 08:00, untouched

    inside_the_hole = [
        row
        for row in stored
        if 2 <= datetime.fromtimestamp(row["date"] / 1000, tz=CHICAGO).hour < 8
    ]
    assert inside_the_hole == []  # no placeholder, no interpolation, no forward fill


def test_an_empty_pull_reports_the_unchanged_watermark_and_writes_nothing(conn):
    ingest.sync(conn, _client(FakeStore(CLEAN)), fetched_at=FETCHED_AT)
    before = watermark(conn, "entries")

    report = ingest.sync(conn, _client(FakeStore([])), fetched_at=LATER)

    assert report.entries.fetched == 0
    assert report.entries.inserted == 0
    assert report.entries.watermark_before == before
    assert report.entries.watermark_after == before
    assert count(conn, "entries_raw") == 288


# --- idempotency -----------------------------------------------------------------


def test_a_second_sync_resumes_at_the_mirror_watermark_and_changes_nothing(conn):
    first = FakeStore(CLEAN, TREATMENTS)
    ingest.sync(conn, _client(first), fetched_at=FETCHED_AT)
    counts_before = (count(conn, "entries_raw"), count(conn, "treatments_raw"))

    second = FakeStore(CLEAN, TREATMENTS)
    report = ingest.sync(conn, _client(second), fetched_at=LATER)

    assert (count(conn, "entries_raw"), count(conn, "treatments_raw")) == counts_before
    assert report.entries.fetched == 0
    assert report.treatments.fetched == 0
    assert report.inserted == 0

    # The resume cursor is the highest _id, sent as find[_id][$gt] — not a date.
    for call in second.calls[:2]:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(call).query)
        mark = query["find[_id][$gt]"][0]
        assert mark == (CLEAN[-1]["_id"] if "entries" in call else TREATMENTS[-1]["_id"])


def test_replaying_the_same_rows_is_absorbed_without_a_single_new_row(conn):
    entries = parse_entries(json.dumps(CLEAN))
    treatments = parse_treatments(json.dumps(TREATMENTS))
    ingest.write_entries(conn, entries, fetched_at=FETCHED_AT)
    ingest.write_treatments(conn, treatments, fetched_at=FETCHED_AT)
    snapshot = (rows(conn, "entries_raw"), rows(conn, "treatments_raw"))

    # The same rows again — a store that keeps answering the same page, or a hand re-run.
    entry_result = ingest.write_entries(conn, entries, fetched_at=LATER)
    treatment_result = ingest.write_treatments(conn, treatments, fetched_at=LATER)

    assert entry_result.fetched == 288
    assert entry_result.inserted == 0
    assert entry_result.already_present == 288
    assert treatment_result.fetched == 1
    assert treatment_result.inserted == 0
    assert (rows(conn, "entries_raw"), rows(conn, "treatments_raw")) == snapshot
    # Including fetched_at: the first copy keeps its stamp, a replay cannot restamp history.
    assert {row["fetched_at"] for row in rows(conn, "entries_raw")} == {FETCHED_AT}


def test_a_changed_payload_for_a_known_id_cannot_rewrite_history(conn):
    entries = parse_entries(json.dumps(CLEAN))
    ingest.write_entries(conn, entries, fetched_at=FETCHED_AT)
    before = rows(conn, "entries_raw")[7]

    edited = [dict(row) for row in entries]
    edited[7]["sgv"] = 42
    ingest.write_entries(conn, edited, fetched_at=LATER)

    after = {row["_id"]: row for row in rows(conn, "entries_raw")}[before["_id"]]
    assert after["sgv"] == before["sgv"] != 42
    assert after["fetched_at"] == FETCHED_AT


def test_only_rows_past_the_watermark_are_added(conn):
    entries = parse_entries(json.dumps(CLEAN))
    ingest.write_entries(conn, entries, fetched_at=FETCHED_AT)

    extra = []
    for step in (1, 2):
        row = dict(entries[-1])
        row["_id"] = next_object_id(entries[-1]["_id"], step)
        row["date"] += step * 5 * 60 * 1000
        row["sgv"] = 150 + step
        extra.append(row)

    report = ingest.write_entries(conn, entries + extra, fetched_at=LATER)

    assert report.fetched == len(entries) + 2
    assert report.inserted == 2
    assert report.already_present == len(entries)
    assert count(conn, "entries_raw") == len(entries) + 2


def test_a_replayed_treatment_is_counted_not_duplicated(conn):
    treatments = parse_treatments(json.dumps(TREATMENTS))
    ingest.write_treatments(conn, treatments, fetched_at=FETCHED_AT)
    report = ingest.write_treatments(conn, treatments, fetched_at=LATER)

    assert report.fetched == 1
    assert report.inserted == 0
    assert report.already_present == 1
    assert count(conn, "treatments_raw") == 1


def test_a_store_that_ignores_the_watermark_stops_the_sync_before_any_write(conn):
    ingest.sync(conn, _client(FakeStore(CLEAN)), fetched_at=FETCHED_AT)
    snapshot = rows(conn, "entries_raw")

    with pytest.raises(ProtocolError, match="does not advance the watermark"):
        ingest.sync(conn, _client(FakeStore(CLEAN, replay=True)), fetched_at=LATER)

    assert rows(conn, "entries_raw") == snapshot
    assert count(conn, "treatments_raw") == 0


# --- no silent drops -------------------------------------------------------------


def test_a_row_the_schema_refuses_raises_instead_of_disappearing(conn):
    # A zero-filled sgv fails entries_raw's CHECK. OR IGNORE would skip it silently, so the
    # writer proves the row landed and rolls the whole batch back when it did not.
    bad = dict(CLEAN[0], sgv=0)

    with pytest.raises(WriteError, match="rejected by the schema"):
        ingest.write_entries(conn, [bad], fetched_at=FETCHED_AT)

    assert count(conn, "entries_raw") == 0
    assert not conn.in_transaction


def test_a_bad_row_does_not_take_the_good_rows_with_it(conn):
    batch = [dict(row) for row in CLEAN[:10]]
    batch[5]["sgv"] = -1

    with pytest.raises(WriteError, match="rejected by the schema"):
        ingest.write_entries(conn, batch, fetched_at=FETCHED_AT)

    assert count(conn, "entries_raw") == 0


def test_a_duplicated_id_inside_one_batch_is_refused(conn):
    with pytest.raises(WriteError, match="appears twice in one batch"):
        ingest.write_entries(conn, [CLEAN[0], dict(CLEAN[0])], fetched_at=FETCHED_AT)

    assert count(conn, "entries_raw") == 0


def test_a_row_missing_a_column_is_refused(conn):
    incomplete = {key: value for key, value in CLEAN[0].items() if key != "date"}

    with pytest.raises(WriteError, match="missing column"):
        ingest.write_entries(conn, [incomplete], fetched_at=FETCHED_AT)

    assert count(conn, "entries_raw") == 0


@pytest.mark.parametrize("value", [0, -1, True, "1765000000000", 1.5, None])
def test_fetched_at_must_be_a_positive_integer_from_the_caller(conn, value):
    with pytest.raises(WriteError, match="fetched_at"):
        ingest.write_entries(conn, CLEAN[:1], fetched_at=value)

    assert count(conn, "entries_raw") == 0


def test_fetched_at_has_no_default_so_no_clock_can_be_read(conn):
    with pytest.raises(TypeError):
        ingest.sync(conn, _client(FakeStore(CLEAN)))  # type: ignore[call-arg]


def test_the_writer_module_cannot_read_a_clock():
    # The caller stamps the run; this module must not own time. A future edit that imports
    # time/datetime onto the write path fails here rather than silently varying output.
    assert not hasattr(ingest, "time")
    assert not hasattr(ingest, "datetime")


# --- ordering: fetches complete before anything is written -------------------------


def test_a_broken_entries_page_leaves_the_mirror_untouched(conn):
    store_ = FakeStore(CLEAN, TREATMENTS)
    store_.broken["/api/v1/entries.json"] = "<html>login</html>"

    with pytest.raises(ParseError, match="not JSON"):
        ingest.sync(conn, _client(store_), fetched_at=FETCHED_AT)

    assert count(conn, "entries_raw") == 0
    assert count(conn, "treatments_raw") == 0


def test_a_broken_treatments_page_also_holds_back_the_entries(conn):
    store_ = FakeStore(CLEAN, TREATMENTS)
    store_.broken["/api/v1/treatments.json"] = json.dumps([{"_id": "6" * 24}])

    with pytest.raises(ParseError, match="neither"):
        ingest.sync(conn, _client(store_), fetched_at=FETCHED_AT)

    assert count(conn, "entries_raw") == 0
    assert count(conn, "treatments_raw") == 0


def test_a_second_run_that_then_fails_keeps_the_first_run_intact(conn):
    ingest.sync(conn, _client(FakeStore(CLEAN[:50])), fetched_at=FETCHED_AT)
    snapshot = rows(conn, "entries_raw")

    broken = FakeStore(CLEAN, TREATMENTS)
    broken.broken["/api/v1/treatments.json"] = "not json at all"
    with pytest.raises(ParseError):
        ingest.sync(conn, _client(broken), fetched_at=LATER)

    assert rows(conn, "entries_raw") == snapshot


# --- determinism and the schema's own guards --------------------------------------


def test_two_runs_over_the_same_input_serialise_identically(tmp_path):
    reports = []
    for name in ("a.sqlite", "b.sqlite"):
        connection = store.connect(tmp_path / name)
        store.apply_migrations(connection)
        try:
            reports.append(
                ingest.sync(
                    connection, _client(FakeStore(CLEAN, TREATMENTS)), fetched_at=FETCHED_AT
                ).to_json()
            )
        finally:
            connection.close()
    assert reports[0] == reports[1]
    payload = json.loads(reports[0])
    assert set(payload) == {"fetched_at", "entries", "treatments"}
    assert set(payload["entries"]) == {
        "kind", "fetched", "inserted", "already_present", "watermark_before", "watermark_after"
    }


def test_raw_rows_are_still_append_only_after_a_write(conn):
    ingest.sync(conn, _client(FakeStore(CLEAN[:5])), fetched_at=FETCHED_AT)

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE entries_raw SET sgv = 1")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM entries_raw")
    assert count(conn, "entries_raw") == 5


def test_watermark_is_none_until_rows_arrive_and_rejects_unknown_kinds(conn):
    assert watermark(conn, "entries") is None
    assert watermark(conn, "treatments") is None
    ingest.sync(conn, _client(FakeStore(CLEAN[:5], TREATMENTS)), fetched_at=FETCHED_AT)
    assert watermark(conn, "entries") == CLEAN[4]["_id"]
    assert watermark(conn, "treatments") == TREATMENTS[0]["_id"]

    with pytest.raises(WriteError, match="unknown kind"):
        watermark(conn, "entries_raw")


def test_the_writer_refuses_a_database_that_was_never_migrated(tmp_path):
    connection = sqlite3.connect(tmp_path / "empty.sqlite", isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        with pytest.raises(store.SchemaError, match="db-init"):
            ingest.write_entries(connection, CLEAN[:1], fetched_at=FETCHED_AT)
    finally:
        connection.close()
