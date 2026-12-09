"""M3-T6 — the CLI: one ETL run, and an offline description of what the mirror holds.

Every test drives ``cli.main`` (or ``python -m glucoseledger``) rather than the helpers, so
the argument parsing, the exit codes and the printed JSON are part of what is pinned. The
fake Nightscout pager is scripted from the committed fixtures, and the clock is always
supplied through ``--now-ms`` — no test reads the wall clock, and ``status`` has no clock to
read at all.

What is pinned here:

* ``sync`` mirrors a fixture day through the real client, parser and writer, and exits 0;
* a second run resumes at the watermark and inserts nothing;
* ``status`` reports rows, readings, the last watermark per stream, the import files, and
  the gap day as one 365-minute hole — not a filled line;
* imports are counted in their own section and never in the live series;
* two ``status`` runs print byte-identical JSON with no clock-derived key in it;
* operator errors (missing database, unmigrated database, missing secrets, rejected token,
  unparsable page) exit non-zero with a message, and the token is never echoed;
* the gap rule is strictly "more than 30 minutes", and the list is capped but says so.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import urllib.parse
from pathlib import Path

import pytest

from glucoseledger import cli, config, importer, store
from glucoseledger.authprobe import Response
from glucoseledger.nightscout import NightscoutClient

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"

CLEAN = json.loads((FIXTURES / "entries_clean_day.json").read_text(encoding="utf-8"))
GAP = json.loads((FIXTURES / "entries_gap_day.json").read_text(encoding="utf-8"))
TREATMENTS = json.loads((FIXTURES / "treatments_sensor_start.json").read_text(encoding="utf-8"))

#: Supplied by the "caller", exactly as cron will: nothing under test reads a clock.
FETCHED_AT = 1_765_000_000_000
LATER = FETCHED_AT + 86_400_000

TOKEN = "5a" * 8
#: Composed rather than written as one literal: the loader demands 32+ characters, and a
#: 32+ character literal next to the name ``API_SECRET`` is exactly the shape the repo's
#: leak guard exists to fail on. Tests still get a value long enough to validate.
API_SECRET = "cli-test-api-" + "secret-value-no-client-ever-uses"


# --- harness ----------------------------------------------------------------------


class FakeStore:
    """A Nightscout pager that honours ``count`` and ``find[_id][$gt]``."""

    def __init__(self, entries, treatments=None):
        self.entries = list(entries)
        self.treatments = list(treatments or [])
        self.calls: list[str] = []
        self.broken: dict[str, str] = {}

    def __call__(self, url: str, timeout: float) -> Response:
        self.calls.append(url)
        parts = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qs(parts.query)
        count = int(query["count"][0])
        mark = query.get("find[_id][$gt]", [None])[0]
        rows = self.entries if parts.path == "/api/v1/entries.json" else self.treatments
        if mark is None:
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


def _factory(transport):
    """Build a client with a scripted transport and a sleep that never sleeps."""

    def build(secret_config):
        return NightscoutClient(
            secret_config,
            page_size=100,
            transport=transport,
            sleep=Sleeps(),
            max_attempts=2,
        )

    return build


def write_secrets(tmp_path: Path) -> Path:
    path = tmp_path / "secret.env"
    path.write_text(
        f"API_SECRET={API_SECRET}\n"
        f"GLUCOSE_READ_TOKEN={TOKEN}\n"
        "GLUCOSE_BIND_IP=192.168.0.10\n",
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "mirror.sqlite"
    connection = store.connect(path)
    store.apply_migrations(connection)
    connection.close()
    return path


def sync(db: Path, secrets: Path, transport, *, now: int = FETCHED_AT) -> int:
    return cli.main(
        ["sync", "--db", str(db), "--secret-env", str(secrets), "--now-ms", str(now)],
        client_factory=_factory(transport),
    )


def count(db: Path, table: str) -> int:
    connection = store.connect(db)
    try:
        return int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
    finally:
        connection.close()


# --- sync: the happy path ---------------------------------------------------------


def test_sync_mirrors_the_clean_day_and_status_reads_it_back(db, tmp_path, capsys):
    assert sync(db, write_secrets(tmp_path), FakeStore(CLEAN, TREATMENTS)) == 0
    report = json.loads(capsys.readouterr().out)

    assert report["action"] == "sync"
    assert report["database"] == str(db)
    assert report["code_version"] == store.CODE_VERSION
    assert report["entries"]["fetched"] == 288
    assert report["entries"]["inserted"] == 288
    assert report["entries"]["watermark_after"] == CLEAN[-1]["_id"]
    assert report["treatments"]["inserted"] == 1
    assert count(db, "entries_raw") == 288

    assert cli.main(["status", "--db", str(db)]) == 0
    status = json.loads(capsys.readouterr().out)

    assert status["action"] == "status"
    assert status["schema_version"] == store.LATEST_VERSION
    assert status["local_timezone"] == "America/Chicago"
    assert status["entries"]["rows"] == 288
    assert status["entries"]["readings"] == 288
    assert status["entries"]["first_reading_local"] == "2026-11-10T00:00-06:00"
    assert status["entries"]["last_reading_local"] == "2026-11-10T23:55-06:00"
    assert status["entries"]["last_watermark"] == CLEAN[-1]["_id"]
    assert status["entries"]["last_fetched_at"] == FETCHED_AT
    assert status["treatments"]["rows"] == 1
    assert status["treatments"]["last_watermark"] == TREATMENTS[0]["_id"]
    assert status["imports"] == {"rows": 0, "files": []}
    assert status["gaps"]["count"] == 0
    assert status["gaps"]["items"] == []


def test_a_second_sync_through_the_cli_is_a_no_op(db, tmp_path, capsys):
    secrets = write_secrets(tmp_path)
    assert sync(db, secrets, FakeStore(CLEAN, TREATMENTS), now=FETCHED_AT) == 0
    capsys.readouterr()

    assert sync(db, secrets, FakeStore(CLEAN, TREATMENTS), now=LATER) == 0
    second = json.loads(capsys.readouterr().out)

    assert second["fetched_at"] == LATER
    assert second["entries"]["fetched"] == 0
    assert second["entries"]["inserted"] == 0
    assert second["treatments"]["inserted"] == 0
    assert count(db, "entries_raw") == 288


# --- status: the numbers ----------------------------------------------------------


def test_status_reports_the_gap_day_as_one_unfilled_hole(db, tmp_path, capsys):
    assert sync(db, write_secrets(tmp_path), FakeStore(GAP)) == 0
    capsys.readouterr()

    assert cli.main(["status", "--db", str(db)]) == 0
    status = json.loads(capsys.readouterr().out)
    gaps = status["gaps"]

    assert status["entries"]["readings"] == 216
    assert gaps["threshold_min"] == 30
    assert gaps["expected_cadence_min"] == 5
    assert gaps["count"] == 1
    assert gaps["longest_minutes"] == 365.0
    assert gaps["total_minutes"] == 365.0
    assert gaps["truncated"] is False
    assert gaps["items"] == [
        {
            "after_utc_ms": 1794383700000,
            "after_local": "2026-11-11T01:55-06:00",
            "resume_utc_ms": 1794405600000,
            "resume_local": "2026-11-11T08:00-06:00",
            "minutes": 365.0,
        }
    ]


def test_imports_are_counted_separately_and_never_in_the_live_series(db, capsys):
    connection = store.connect(db)
    try:
        importer.import_file(
            connection, FIXTURES / "lingo_export.csv", ingested_at=FETCHED_AT
        )
    finally:
        connection.close()

    assert cli.main(["status", "--db", str(db)]) == 0
    status = json.loads(capsys.readouterr().out)

    assert status["entries"]["rows"] == 0
    assert status["entries"]["readings"] == 0
    assert status["entries"]["last_watermark"] is None
    assert status["gaps"]["count"] == 0
    assert status["imports"]["rows"] == 288
    assert [entry["source_file"] for entry in status["imports"]["files"]] == [
        "lingo_export.csv"
    ]
    assert status["imports"]["files"][0]["source"] == "lingo"


def test_status_on_an_empty_mirror_reports_zeros(db, capsys):
    assert cli.main(["status", "--db", str(db)]) == 0
    status = json.loads(capsys.readouterr().out)

    assert status["entries"]["rows"] == 0
    assert status["entries"]["readings"] == 0
    assert status["entries"]["first_reading_local"] is None
    assert status["entries"]["last_fetched_local"] is None
    assert status["treatments"] == {
        "rows": 0,
        "first_event_utc_ms": None,
        "first_event_local": None,
        "last_event_utc_ms": None,
        "last_event_local": None,
        "last_watermark": None,
        "last_fetched_at": None,
        "last_fetched_local": None,
    }
    assert status["quality_flags"] == {"rows": 0, "by_flag": {}}
    assert status["gaps"]["count"] == 0
    assert status["gaps"]["longest_minutes"] == 0.0
    assert status["gaps"]["total_minutes"] == 0.0


def test_a_pause_of_exactly_thirty_minutes_is_not_a_gap_but_a_longer_one_is(db):
    base = 1_794_000_000_000
    connection = store.connect(db)
    try:
        for index, date in enumerate((base, base + 1_800_000, base + 1_800_000 + 1_800_001)):
            connection.execute(
                "INSERT INTO entries_raw (_id, sgv, date, type, fetched_at) "
                "VALUES (?, ?, ?, 'sgv', ?)",
                (f"{index + 1:024x}", 120, date, FETCHED_AT),
            )
        payload = cli.status_report(connection, database=str(db))
    finally:
        connection.close()

    gaps = payload["gaps"]
    assert gaps["count"] == 1
    # The 30-minute pause is not a gap; the 30-minute-plus-1 ms one is.
    assert gaps["items"][0]["after_utc_ms"] == base + 1_800_000
    assert gaps["items"][0]["minutes"] == pytest.approx(30.0000167, abs=1e-6)


def test_long_gap_lists_are_capped_but_report_they_are_truncated(db):
    base = 1_794_000_000_000
    hour = 3_600_000
    connection = store.connect(db)
    try:
        for index in range(13):
            connection.execute(
                "INSERT INTO entries_raw (_id, sgv, date, type, fetched_at) "
                "VALUES (?, ?, ?, 'sgv', ?)",
                (f"{index + 1:024x}", 120, base + index * hour, FETCHED_AT),
            )
        first = cli.status_report(connection, database=str(db))
        second = cli.status_report(connection, database=str(db))
    finally:
        connection.close()

    assert first == second  # same database, same bytes: the report reads no clock
    gaps = first["gaps"]
    assert gaps["count"] == 12
    assert gaps["shown"] == cli.GAPS_SHOWN == 10
    assert gaps["truncated"] is True
    assert [gap["after_utc_ms"] for gap in gaps["items"]] == sorted(
        gap["after_utc_ms"] for gap in gaps["items"]
    )


def test_status_is_byte_identical_twice_and_carries_no_clock(db, tmp_path, capsys):
    assert sync(db, write_secrets(tmp_path), FakeStore(CLEAN)) == 0
    capsys.readouterr()

    assert cli.main(["status", "--db", str(db)]) == 0
    first = capsys.readouterr().out
    assert cli.main(["status", "--db", str(db)]) == 0
    second = capsys.readouterr().out

    assert first == second
    payload = json.loads(first)
    assert not {"now", "generated_at", "reported_at", "timestamp", "run_at"} & set(payload)


def test_status_needs_no_secrets_file(db, monkeypatch, capsys):
    monkeypatch.setenv(config.ENV_OVERRIDE, str(Path("/nonexistent/secret.env")))
    assert cli.main(["status", "--db", str(db)]) == 0
    assert json.loads(capsys.readouterr().out)["entries"]["rows"] == 0


def test_text_status_is_plain_and_names_the_hole(db, tmp_path, capsys):
    assert sync(db, write_secrets(tmp_path), FakeStore(GAP)) == 0
    capsys.readouterr()

    assert cli.main(["status", "--db", str(db), "--format", "text"]) == 0
    text = capsys.readouterr().out

    assert "entries_raw: 216 rows (216 readings)" in text
    assert "treatments_raw: 0 rows" in text
    assert "2026-11-11 01:55 -> 2026-11-11 08:00 (365 min)" in text
    assert "gaps over 30 min: 1 · 365 min total · longest 365 min" in text
    assert "imports_raw: 0 rows from 0 files" in text
    assert "you should" not in text.lower()
    assert "normal" not in text.lower()


# --- operator errors --------------------------------------------------------------


def test_status_refuses_a_missing_database_and_creates_nothing(tmp_path, capsys):
    missing = tmp_path / "nope.sqlite"

    assert cli.main(["status", "--db", str(missing)]) == 2
    captured = capsys.readouterr()

    assert missing.exists() is False
    assert captured.out == ""
    assert "no database at" in captured.err
    assert "make db-init" in captured.err


def test_status_refuses_a_database_that_was_never_migrated(tmp_path, capsys):
    path = tmp_path / "empty.sqlite"
    sqlite3.connect(path).close()

    assert cli.main(["status", "--db", str(path)]) == 2
    captured = capsys.readouterr()

    assert "db-init" in captured.err
    assert "Traceback" not in captured.err


def test_sync_names_the_missing_secrets_file_and_writes_nothing(db, tmp_path, capsys):
    missing = tmp_path / "absent.env"

    code = cli.main(
        ["sync", "--db", str(db), "--secret-env", str(missing), "--now-ms", str(FETCHED_AT)],
        client_factory=_factory(FakeStore(CLEAN)),
    )
    captured = capsys.readouterr()

    assert code == 2
    assert str(missing) in captured.err
    assert "no secrets file" in captured.err
    assert captured.out == ""
    assert count(db, "entries_raw") == 0


def test_a_rejected_token_exits_1_without_echoing_the_token(db, tmp_path, capsys):
    def denied(url: str, timeout: float) -> Response:
        return Response(status=401, body='{"status":401}')

    assert sync(db, write_secrets(tmp_path), denied) == 1
    captured = capsys.readouterr()

    assert "rejected the read token" in captured.err
    assert TOKEN not in captured.err
    assert TOKEN not in captured.out
    assert captured.out == ""
    assert count(db, "entries_raw") == 0


def test_a_page_that_does_not_parse_exits_1_and_writes_nothing(db, tmp_path, capsys):
    broken = FakeStore(CLEAN, TREATMENTS)
    broken.broken["/api/v1/entries.json"] = "<html>login</html>"

    assert sync(db, write_secrets(tmp_path), broken) == 1
    captured = capsys.readouterr()

    assert "sync failed" in captured.err
    assert "not JSON" in captured.err
    assert count(db, "entries_raw") == 0
    assert count(db, "treatments_raw") == 0


def test_a_non_positive_stamp_is_refused_before_any_read(db, tmp_path, capsys):
    transport = FakeStore(CLEAN)

    code = cli.main(
        ["sync", "--db", str(db), "--secret-env", str(write_secrets(tmp_path)), "--now-ms", "0"],
        client_factory=_factory(transport),
    )
    captured = capsys.readouterr()

    assert code == 2
    assert "--now-ms" in captured.err
    assert transport.calls == []


# --- the real entry point ---------------------------------------------------------


def test_python_m_glucoseledger_is_the_same_entry_point(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}

    status = subprocess.run(
        [sys.executable, "-m", "glucoseledger", "status", "--db", str(tmp_path / "none.sqlite")],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
        check=False,
    )
    assert status.returncode == 2
    assert "no database at" in status.stderr

    usage = subprocess.run(
        [sys.executable, "-m", "glucoseledger", "--help"],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
        check=False,
    )
    assert usage.returncode == 0
    assert "sync" in usage.stdout and "status" in usage.stdout
