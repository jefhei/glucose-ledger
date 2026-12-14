"""M4-T5 — determinism: same raw tables in, byte-identical JSON out, stamped with the code.

BUILD_PLAN M4-T5 and PRD §Closed-World Invariants: "Every derived number is reproducible:
same raw tables in → byte-identical JSON out, with the code version stamped in the output."

The per-module tests already check that one function is idempotent. This file is the
end-to-end gate, and it tries to fail for the reasons a single-process test cannot see:

* **The same mirror rebuilt twice** — every derived table (``metrics_daily``,
  ``quality_flags``) and every CLI JSON payload (``metrics``, ``flags``, ``status``) prints
  the same bytes on the second run as on the first.
* **Two independent mirrors from the same fixtures** — built in different row orders, so a
  result cannot depend on SQLite row order or on the order the ETL happened to load pages.
* **Different ``PYTHONHASHSEED`` values in separate processes** — a ``set`` or ``dict`` whose
  iteration order leaked into an output would differ here and pass in-process.
* **A trapped clock** — ``time.time``, ``datetime.now`` and ``datetime.today`` raise while
  the derived layer recomputes; a wall-clock read is a failure, not a flaky number.
* **The code-version stamp** — the package, ``pyproject.toml`` and ``store.CODE_VERSION``
  agree, every stored row and every JSON payload carries it, and a changed stamp reaches
  both the row and the payload (one definition, read at build time).

Nothing here weakens a number: the expected values stay pinned by M4-T4's golden file. This
is only about whether asking for them twice gives the same answer.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import tomllib
from datetime import datetime as RealDatetime
from pathlib import Path

import glucoseledger
from glucoseledger import cli, flags, ingest, metrics, store

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"

#: Supplied by the caller, as the ETL does: nothing under test reads a clock.
FETCHED_AT = 1_765_000_000_000

ENTRY_FILES = (
    "entries_clean_day.json",
    "entries_gap_day.json",
    "entries_warmup_day.json",
    "entries_compression_day.json",
)
TREATMENT_FILES = ("treatments_sensor_start.json",)

METRICS_QUERY = (
    "SELECT date_local, n, n_excluded, coverage_pct, gap_count, mean, tir_pct, "
    "below_pct, above_pct, cv_pct, gmi_pct, insufficient_data, code_version "
    "FROM metrics_daily ORDER BY date_local"
)
FLAGS_QUERY = (
    "SELECT q.entry_id, q.flag, q.detail FROM quality_flags AS q "
    "JOIN entries_raw AS e ON e._id = q.entry_id "
    "ORDER BY e.date, q.flag, q.entry_id"
)


def _fixture(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def seed(path: Path, *, reverse: bool = False) -> Path:
    """Mirror the four fixture days through the production writers and rebuild once.

    ``reverse`` flips both the file order and the row order inside each file: the input
    rows are identical, only the order they were handed to the ETL differs. A correct
    pipeline cannot tell the difference.
    """
    conn = store.connect(path)
    try:
        store.apply_migrations(conn)
        names = list(ENTRY_FILES)
        if reverse:
            names.reverse()
        for name in names:
            rows = _fixture(name)
            if reverse:
                rows = list(reversed(rows))
            ingest.write_entries(conn, rows, fetched_at=FETCHED_AT)
        treatments = [{**row, "carbs": None} for row in _fixture(TREATMENT_FILES[0])]
        if reverse:
            treatments.reverse()
        ingest.write_treatments(conn, treatments, fetched_at=FETCHED_AT)
        metrics.rebuild_daily(conn)
    finally:
        conn.close()
    return path


def _derived_json(path: Path) -> str:
    """Every derived row as one canonical JSON string — no table order relied on."""
    conn = store.connect(path, create_parents=False)
    try:
        payload = {
            "metrics_daily": [list(row) for row in conn.execute(METRICS_QUERY)],
            "quality_flags": [list(row) for row in conn.execute(FLAGS_QUERY)],
        }
    finally:
        conn.close()
    return json.dumps(payload, indent=2, sort_keys=True)


# --- the same input, twice ----------------------------------------------------------


def test_two_independent_mirrors_from_the_same_fixtures_are_byte_identical(tmp_path):
    first = seed(tmp_path / "first.sqlite")
    second = seed(tmp_path / "second.sqlite")

    payload = json.loads(_derived_json(first))
    assert len(payload["metrics_daily"]) == 4
    assert len(payload["quality_flags"]) == 12
    assert _derived_json(first) == _derived_json(second)


def test_the_raw_insertion_order_does_not_change_a_number(tmp_path):
    ordered = seed(tmp_path / "ordered.sqlite")
    reversed_order = seed(tmp_path / "reversed.sqlite", reverse=True)

    assert _derived_json(ordered) == _derived_json(reversed_order)

    def snapshot(path: Path) -> str:
        conn = store.connect(path, create_parents=False)
        try:
            return json.dumps(
                {
                    "days": [row.as_json() for row in metrics.compute_daily(conn)],
                    "flags": flags.compute(conn).as_json(),
                },
                sort_keys=True,
            )
        finally:
            conn.close()

    assert snapshot(ordered) == snapshot(reversed_order)


def test_rebuilding_the_same_mirror_twice_prints_the_same_bytes(tmp_path, capsys):
    path = seed(tmp_path / "mirror.sqlite")

    for module, args in (
        (metrics, ["--db", str(path), "--write"]),
        (flags, ["--db", str(path), "--write"]),
        (cli, ["status", "--db", str(path)]),
    ):
        assert module.main(args) == 0
        first = capsys.readouterr().out
        assert module.main(args) == 0
        second = capsys.readouterr().out
        assert first == second, f"{module.__name__} printed different bytes on the second run"
        json.loads(first)  # it is JSON, not merely stable text


def test_an_empty_mirror_is_deterministic_too(tmp_path, capsys):
    path = tmp_path / "empty.sqlite"
    conn = store.connect(path)
    try:
        store.apply_migrations(conn)
    finally:
        conn.close()

    assert metrics.main(["--db", str(path), "--write"]) == 0
    first = capsys.readouterr().out
    assert metrics.main(["--db", str(path), "--write"]) == 0
    assert capsys.readouterr().out == first

    payload = json.loads(first)
    assert payload["days"] == []
    assert payload["written"] == 0
    assert payload["code_version"] == store.CODE_VERSION


# --- separate processes, different hash seeds ----------------------------------------


def _run_module(module: str, args: list[str], *, hash_seed: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT / "src") + (os.pathsep + existing if existing else "")
    env["PYTHONHASHSEED"] = hash_seed
    return subprocess.run(
        [sys.executable, "-m", module, *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_the_cli_prints_byte_identical_json_under_different_hash_seeds(tmp_path):
    path = seed(tmp_path / "mirror.sqlite")
    commands = (
        ("glucoseledger.metrics", ["--db", str(path), "--write"]),
        ("glucoseledger.flags", ["--db", str(path), "--write"]),
        ("glucoseledger", ["status", "--db", str(path)]),
    )

    for module, args in commands:
        first = _run_module(module, args, hash_seed="0")
        second = _run_module(module, args, hash_seed="424242")
        assert first.returncode == 0, first.stderr
        assert second.returncode == 0, second.stderr
        assert first.stdout == second.stdout, f"{module} output depends on PYTHONHASHSEED"
        assert json.loads(first.stdout)["code_version"] == store.CODE_VERSION


# --- no clock ----------------------------------------------------------------------


class _ClockTrap(RealDatetime):
    """A ``datetime`` whose clock reads fail; ``fromtimestamp`` still works."""

    @classmethod
    def now(cls, tz=None):
        raise AssertionError("the derived layer read the wall clock (datetime.now)")

    @classmethod
    def today(cls):
        raise AssertionError("the derived layer read the wall clock (datetime.today)")

    @classmethod
    def utcnow(cls):
        raise AssertionError("the derived layer read the wall clock (datetime.utcnow)")


def _refuse_clock(*args, **kwargs):
    raise AssertionError("the derived layer read the wall clock (time.time)")


def test_the_derived_layer_reads_no_clock(tmp_path, monkeypatch):
    path = seed(tmp_path / "mirror.sqlite")
    conn = store.connect(path, create_parents=False)
    try:
        baseline = {
            "metrics": json.dumps(
                [row.as_json() for row in metrics.compute_daily(conn)], sort_keys=True
            ),
            "flags": json.dumps(flags.compute(conn).as_json(), sort_keys=True),
            "status": json.dumps(cli.status_report(conn, database=str(path)), sort_keys=True),
        }

        monkeypatch.setattr(metrics, "datetime", _ClockTrap)
        monkeypatch.setattr(flags, "datetime", _ClockTrap)
        monkeypatch.setattr(cli, "datetime", _ClockTrap)
        monkeypatch.setattr(time, "time", _refuse_clock)
        monkeypatch.setattr(time, "time_ns", _refuse_clock)

        after = {
            "metrics": json.dumps(
                [row.as_json() for row in metrics.compute_daily(conn)], sort_keys=True
            ),
            "flags": json.dumps(flags.compute(conn).as_json(), sort_keys=True),
            "status": json.dumps(cli.status_report(conn, database=str(path)), sort_keys=True),
        }
    finally:
        conn.close()

    assert after == baseline


# --- the code-version stamp --------------------------------------------------------


def test_package_and_pyproject_declare_one_code_version():
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert pyproject["project"]["version"] == glucoseledger.__version__ == store.CODE_VERSION
    assert store.CODE_VERSION
    assert store.CODE_VERSION.strip() == store.CODE_VERSION


def test_every_derived_output_carries_the_code_version_stamp(tmp_path, capsys):
    path = seed(tmp_path / "mirror.sqlite")

    assert metrics.main(["--db", str(path), "--write"]) == 0
    metrics_payload = json.loads(capsys.readouterr().out)
    assert metrics_payload["code_version"] == store.CODE_VERSION
    assert metrics_payload["days"]
    assert {row["code_version"] for row in metrics_payload["days"]} == {store.CODE_VERSION}

    assert flags.main(["--db", str(path), "--write"]) == 0
    flags_payload = json.loads(capsys.readouterr().out)
    assert flags_payload["code_version"] == store.CODE_VERSION

    assert cli.main(["status", "--db", str(path)]) == 0
    status_payload = json.loads(capsys.readouterr().out)
    assert status_payload["code_version"] == store.CODE_VERSION

    conn = store.connect(path, create_parents=False)
    try:
        stored = {row[0] for row in conn.execute("SELECT DISTINCT code_version FROM metrics_daily")}
    finally:
        conn.close()
    assert stored == {store.CODE_VERSION}


def test_a_changed_code_version_stamp_reaches_the_rows_and_the_payload(
    tmp_path, monkeypatch, capsys
):
    path = seed(tmp_path / "mirror.sqlite")
    monkeypatch.setattr(store, "CODE_VERSION", "9.9.9-test")

    assert metrics.main(["--db", str(path), "--write"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["code_version"] == "9.9.9-test"
    assert {row["code_version"] for row in payload["days"]} == {"9.9.9-test"}

    assert flags.main(["--db", str(path), "--write"]) == 0
    assert json.loads(capsys.readouterr().out)["code_version"] == "9.9.9-test"

    conn = store.connect(path, create_parents=False)
    try:
        stored = {row[0] for row in conn.execute("SELECT DISTINCT code_version FROM metrics_daily")}
    finally:
        conn.close()
    assert stored == {"9.9.9-test"}
