"""M5-T1 — the report contract and its markdown rendering.

BUILD_PLAN M5-T1, PRD F7 and §Data Contracts ("Report contract"). What is pinned here,
each as an independent reading of the same claim:

* **The four fixture days as a four-day window** — every contract field is re-derived in
  the test from the fixture JSON (no import of the module's formulas): presence count,
  coverage over ``window_days * 288``, the eight compression readings excluded by clock,
  mean, TIR/TBR/TAR, sample CV, GMI, gap count, meal counts and the flag list. The
  contract must equal the table's own per-day numbers for a single-day window.
* **Coverage first, then metrics, then flags** — the markdown's sections appear in that
  order, and the coverage numbers precede every metric line.
* **The gate holds** — the default 7-day window over only four fixture days is 52.3 %
  coverage, so ``insufficient_data`` is true, every metric field is NULL, the markdown
  still renders (coverage, the refusal line, the flags) and prints no number.
* **A dark day counts against coverage** — a window anchored on an explicit end date past
  the last reading contains empty days in the denominator.
* **imports_raw is never read** — importing the full-day Lingo CSV leaves the report
  byte-identical.
* **Determinism** — the CLI prints byte-identical markdown and JSON twice and across
  different ``PYTHONHASHSEED`` values, stamps the code version and reads no clock.
* **Wording** — descriptive only: no advice, no diagnosis, no good/bad labels.
* **The versioned caveat block (M5-T2)** — pinned verbatim for a sufficient window, a refused
  window and an empty mirror; the block is rendered from the contract (a changed version,
  coverage or count changes the lines), carried in the JSON output as ``caveats``, closes
  the markdown after the flags, and is unchanged by a CSV import.
"""

from __future__ import annotations

import json
import math
import os
import statistics
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from glucoseledger import importer, ingest, postprandial, report, store

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
FETCHED_AT = 1_765_000_000_000

ENTRY_FILES = (
    "entries_clean_day.json",
    "entries_gap_day.json",
    "entries_warmup_day.json",
    "entries_compression_day.json",
)
TREATMENT_FILES = ("treatments_sensor_start.json", "treatments_meals.json")

#: The compression episode as fixtures/README.md describes it; excluded here by clock,
#: never by asking the code which rows it dropped.
COMPRESSION_WINDOW = ("2026-11-13", "02:45", "03:20")


def load(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def seed(conn) -> None:
    store.apply_migrations(conn)
    for name in ENTRY_FILES:
        ingest.write_entries(conn, load(name), fetched_at=FETCHED_AT)
    for name in TREATMENT_FILES:
        rows = [{**row, "carbs": row.get("carbs")} for row in load(name)]
        ingest.write_treatments(conn, rows, fetched_at=FETCHED_AT)


def fixture_series() -> list[tuple[str, str, int]]:
    """``(local_day, local_clock, sgv)`` for every live fixture reading."""
    series = []
    for name in ENTRY_FILES:
        for row in load(name):
            series.append((row["dateString"][:10], row["dateString"][11:16], row["sgv"]))
    return series


def in_compression_episode(day: str, clock: str) -> bool:
    target_day, start, end = COMPRESSION_WINDOW
    return day == target_day and start <= clock <= end


# --- the contract on the four fixture days ------------------------------------------


def test_four_day_window_contract_matches_a_hand_derivation():
    conn = store.connect(":memory:")
    try:
        seed(conn)
        contract = report.compute_report(conn, window_days=4)
    finally:
        conn.close()

    series = fixture_series()
    on_window = [row for row in series if "2026-11-10" <= row[0] <= "2026-11-13"]
    present = len(on_window)
    values = [sgv for day, clock, sgv in on_window if not in_compression_episode(day, clock)]
    n = len(values)
    mean = math.fsum(values) / n
    below = sum(1 for value in values if value < 70)
    above = sum(1 for value in values if value > 180)
    in_range = n - below - above

    assert present == 1055, "four fixture days present"
    assert n == 1047, "eight compression readings excluded"
    assert contract.window_days == 4
    assert contract.window_start == "2026-11-10"
    assert contract.window_end == "2026-11-13"
    assert contract.n_entries == present
    assert contract.n_analysed == n
    assert contract.n_excluded == present - n == 8
    assert contract.coverage_pct == round(100.0 * present / (4 * 288), 1) == 91.6
    assert contract.gap_count == 2
    assert contract.insufficient_data is False
    assert contract.reasons == ()
    assert contract.mean == round(mean, 1) == 128.3
    assert contract.tir_pct == round(100.0 * in_range / n, 1)
    assert contract.below_pct == round(100.0 * below / n, 1)
    assert contract.above_pct == round(100.0 * above / n, 1)
    assert contract.cv_pct == round(100.0 * statistics.stdev(values) / mean, 1)
    assert contract.gmi_pct == round(3.31 + 0.02392 * mean, 1)

    # Every fixture meal is in the window; the Note is not a meal.
    assert contract.meals_logged == 5
    assert contract.meals_analysed == 5

    assert contract.flags == (
        "gap:2026-11-11T01:55/08:00",
        "gap:2026-11-11T23:55/2026-11-12T02:05",
        "sensor_change:2026-11-12T00:00",
        "warmup:2026-11-12T00:00/02:00",
        "compression_suspect:2026-11-13T02:45/03:20",
    )
    assert contract.caveat_version == report.CAVEAT_VERSION
    assert contract.code_version == store.CODE_VERSION


def test_a_single_day_window_matches_that_day_in_the_golden_table():
    golden = json.loads((REPO_ROOT / "tests" / "golden" / "metrics_daily.json").read_text())
    by_day = {row["date_local"]: row for row in golden["days"]}

    conn = store.connect(":memory:")
    try:
        seed(conn)
        for day, expected in by_day.items():
            contract = report.compute_report(conn, window_days=1, end_date=day)
            assert contract.window_start == contract.window_end == day
            assert contract.n_entries == expected["n"] + expected["n_excluded"]
            assert contract.n_analysed == expected["n"]
            assert contract.n_excluded == expected["n_excluded"]
            assert contract.coverage_pct == expected["coverage_pct"]
            assert contract.gap_count == expected["gap_count"]
            assert contract.mean == expected["mean"]
            assert contract.tir_pct == expected["tir_pct"]
            assert contract.below_pct == expected["below_pct"]
            assert contract.above_pct == expected["above_pct"]
            assert contract.cv_pct == expected["cv_pct"]
            assert contract.gmi_pct == expected["gmi_pct"]
    finally:
        conn.close()


def test_a_window_before_any_data_is_insufficient_and_keeps_a_dark_day_in_the_denominator():
    conn = store.connect(":memory:")
    try:
        seed(conn)
        contract = report.compute_report(conn, window_days=2, end_date="2026-11-15")
    finally:
        conn.close()

    # 2026-11-14 and 2026-11-15 are dark: zero present, coverage zero, nothing emitted.
    assert contract.window_start == "2026-11-14"
    assert contract.window_end == "2026-11-15"
    assert contract.n_entries == 0
    assert contract.n_analysed == 0
    assert contract.coverage_pct == 0.0
    assert contract.insufficient_data is True
    assert set(contract.reasons) == {"coverage_below_min", "n_below_min"}
    for field_name in ("mean", "tir_pct", "below_pct", "above_pct", "cv_pct", "gmi_pct"):
        assert getattr(contract, field_name) is None
    assert contract.meals_logged == 0
    assert contract.flags == ()


# --- the gate -----------------------------------------------------------------------


def test_default_seven_day_window_over_four_fixture_days_is_refused_by_coverage():
    conn = store.connect(":memory:")
    try:
        seed(conn)
        contract = report.compute_report(conn)
    finally:
        conn.close()

    assert contract.window_days == 7
    assert contract.window_start == "2026-11-07"
    assert contract.window_end == "2026-11-13"
    assert contract.coverage_pct == round(100.0 * 1055 / (7 * 288), 1) == 52.3
    assert contract.n_analysed == 1047, "n is sufficient; the coverage half is what failed"
    assert contract.insufficient_data is True
    assert contract.reasons == ("coverage_below_min",)
    for field_name in ("mean", "tir_pct", "below_pct", "above_pct", "cv_pct", "gmi_pct"):
        assert getattr(contract, field_name) is None

    markdown = report.render_markdown(contract)
    assert "52.3%" in markdown
    assert "insufficient_data" in markdown
    assert "coverage_below_min" in markdown
    assert "Mean:" not in markdown
    assert "Time in range" not in markdown
    # Coverage and flags still render: the refusal is a section, not a silent skip.
    assert "## Coverage" in markdown and "## Flags" in markdown


def test_an_empty_mirror_renders_insufficient_data_without_inventing_a_window():
    conn = store.connect(":memory:")
    try:
        store.apply_migrations(conn)
        contract = report.compute_report(conn)
    finally:
        conn.close()

    assert contract.window_start is None and contract.window_end is None
    assert contract.n_entries == 0
    assert contract.coverage_pct == 0.0
    assert contract.insufficient_data is True
    assert contract.flags == ()

    markdown = report.render_markdown(contract)
    assert "no readings in the mirror" in markdown
    assert "insufficient_data" in markdown
    assert "Mean:" not in markdown


# --- coverage first, then metrics, then flags ---------------------------------------


def test_markdown_prints_coverage_then_metrics_then_flags_then_caveats():
    conn = store.connect(":memory:")
    try:
        seed(conn)
        contract = report.compute_report(conn, window_days=4)
    finally:
        conn.close()

    markdown = report.render_markdown(contract)
    coverage_at = markdown.index("## Coverage")
    metrics_at = markdown.index("## Metrics")
    flags_at = markdown.index("## Flags")
    caveats_at = markdown.index("## Caveats")
    assert coverage_at < metrics_at < flags_at < caveats_at
    assert markdown.index("Coverage: 91.6%") < markdown.index("Mean: 128.3")

    assert markdown.startswith("# GlucoseLedger report")
    assert "2026-11-10 to 2026-11-13 (4 day(s), America/Chicago)" in markdown
    for line in (
        "- Coverage: 91.6% (1055 of 1152 expected 5-minute readings present)",
        "- Readings present: 1055 (analysed: 1047, excluded by flags: 8)",
        "- Gaps > 30 min: 2",
        "- Mean: 128.3 mg/dL",
        "- Time in range (70-180 mg/dL): 97.6%",
        "- Below 70 mg/dL: 0.0%",
        "- Above 180 mg/dL: 2.4%",
        "- CV: 18.8%",
        "- GMI: 6.4%",
        "- Meals logged: 5 (analysed: 5)",
        "- gap:2026-11-11T01:55/08:00",
        "- warmup:2026-11-12T00:00/02:00",
        "- compression_suspect:2026-11-13T02:45/03:20",
    ):
        assert line in markdown, f"missing from rendered report: {line}"
    flags_section = markdown.split("## Flags", 1)[1].split("## Caveats", 1)[0]
    assert flags_section.rstrip().endswith("- compression_suspect:2026-11-13T02:45/03:20")
    # The caveat block closes the report: nothing is rendered after it.
    assert markdown.split("## Caveats", 1)[1].rstrip().splitlines()[-1] == (
        "- " + contract.caveats()[-1]
    )


def test_markdown_of_a_clean_window_says_so_when_there_are_no_flags():
    clean = report.ReportContract(
        window_days=1,
        window_start="2026-11-10",
        window_end="2026-11-10",
        n_entries=288,
        n_analysed=288,
        n_excluded=0,
        coverage_pct=100.0,
        gap_count=0,
        mean=124.6,
        tir_pct=97.9,
        below_pct=0.0,
        above_pct=2.1,
        cv_pct=20.3,
        gmi_pct=6.3,
        meals_logged=3,
        meals_analysed=3,
        flags=(),
        insufficient_data=False,
        reasons=(),
    )
    markdown = report.render_markdown(clean)
    assert "No flags in this window." in markdown
    assert "## Coverage\n- Coverage: 100.0% (288 of 288 expected" in markdown


# --- imports are not in the report's world ------------------------------------------


def test_importing_the_lingo_csv_changes_nothing_in_the_report():
    conn = store.connect(":memory:")
    try:
        seed(conn)
        before = json.dumps(report.compute_report(conn, window_days=4).as_json(), sort_keys=True)
        markdown_before = report.render_markdown(report.compute_report(conn, window_days=4))

        importer.import_file(conn, FIXTURES / "lingo_export.csv", ingested_at=FETCHED_AT)
        assert conn.execute("SELECT count(*) FROM imports_raw").fetchone()[0] == 288

        after = json.dumps(report.compute_report(conn, window_days=4).as_json(), sort_keys=True)
        markdown_after = report.render_markdown(report.compute_report(conn, window_days=4))
    finally:
        conn.close()

    assert after == before
    assert markdown_after == markdown_before


# --- determinism and version stamp --------------------------------------------------


def _run_module(args: list[str], *, hash_seed: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONHASHSEED"] = hash_seed
    return subprocess.run(
        [sys.executable, "-m", "glucoseledger.report", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_cli_json_is_deterministic_across_runs_and_hash_seeds(tmp_path):
    path = tmp_path / "mirror.sqlite"
    conn = store.connect(path)
    try:
        seed(conn)
    finally:
        conn.close()

    args = ["--db", str(path), "--window-days", "4", "--format", "json"]
    first = _run_module(args, hash_seed="0")
    second = _run_module(args, hash_seed="424242")
    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    assert first.stdout == second.stdout

    payload = json.loads(first.stdout)
    assert payload["action"] == "report"
    assert payload["code_version"] == store.CODE_VERSION
    assert payload["report"]["code_version"] == store.CODE_VERSION
    assert payload["report"]["caveat_version"] == report.CAVEAT_VERSION
    assert payload["report"]["coverage_pct"] == 91.6
    assert payload["report"]["mean"] == 128.3

    md_first = _run_module(["--db", str(path), "--window-days", "4"], hash_seed="0")
    md_second = _run_module(["--db", str(path), "--window-days", "4"], hash_seed="77")
    assert md_first.returncode == 0, md_first.stderr
    assert md_first.stdout == md_second.stdout
    assert md_first.stdout.startswith("# GlucoseLedger report\n")


def test_main_prints_the_same_markdown_twice(tmp_path, capsys):
    path = tmp_path / "mirror.sqlite"
    conn = store.connect(path)
    try:
        seed(conn)
    finally:
        conn.close()

    assert report.main(["--db", str(path), "--window-days", "4"]) == 0
    first = capsys.readouterr().out
    assert report.main(["--db", str(path), "--window-days", "4"]) == 0
    second = capsys.readouterr().out
    assert first == second


def test_bad_arguments_and_a_missing_mirror_fail_loudly(tmp_path, capsys):
    assert report.main(["--db", str(tmp_path / "nope.sqlite")]) == 2
    assert "no database" in capsys.readouterr().err

    path = tmp_path / "mirror.sqlite"
    conn = store.connect(path)
    try:
        seed(conn)
    finally:
        conn.close()

    assert report.main(["--db", str(path), "--window-days", "0"]) == 2
    assert "window_days" in capsys.readouterr().err
    assert report.main(["--db", str(path), "--end-date", "not-a-date"]) == 2
    assert "end_date" in capsys.readouterr().err


# --- wording: descriptive, never prescriptive ---------------------------------------


@pytest.mark.parametrize("window_days", [1, 4, 7])
def test_rendered_report_avoids_prescriptive_wording(window_days):
    conn = store.connect(":memory:")
    try:
        seed(conn)
        markdown = report.render_markdown(
            report.compute_report(conn, window_days=window_days)
        )
    finally:
        conn.close()

    lowered = markdown.lower()
    for banned in (
        "you should",
        "should ",
        "recommend",
        "diagnos",
        "insulin",
        "dose",
        "dosage",
        "good",
        "bad",
        "healthy",
        "unhealthy",
        "warning",
        "danger",
        "risk",
        "spike",
    ):
        assert banned not in lowered, f"prescriptive label in report: {banned!r}"
    # The date is rendered in America/Chicago, named explicitly in the header.
    assert "America/Chicago" in markdown


def test_compute_report_reads_no_clock(tmp_path, monkeypatch):
    from datetime import datetime as RealDatetime

    class _ClockTrap(RealDatetime):
        @classmethod
        def now(cls, tz=None):
            raise AssertionError("report read the wall clock (datetime.now)")

        @classmethod
        def today(cls):
            raise AssertionError("report read the wall clock (datetime.today)")

        @classmethod
        def utcnow(cls):
            raise AssertionError("report read the wall clock (datetime.utcnow)")

    conn = store.connect(":memory:")
    try:
        seed(conn)
        baseline = json.dumps(
            report.compute_report(conn, window_days=4).as_json(), sort_keys=True
        )
        monkeypatch.setattr(report, "datetime", _ClockTrap)
        after = json.dumps(report.compute_report(conn, window_days=4).as_json(), sort_keys=True)
    finally:
        conn.close()
    assert after == baseline


def test_postprandial_meal_counts_are_the_m4_t6_rows_in_the_window():
    conn = store.connect(":memory:")
    try:
        seed(conn)
        contract = report.compute_report(conn, window_days=4)
        meals = postprandial.compute(conn)
    finally:
        conn.close()

    assert contract.meals_logged == len(meals) == 5
    assert contract.meals_analysed == sum(1 for row in meals if not row.insufficient_data)
    # The Note treatment is not in the treatment files' meal vocabulary; the 5 rows are all
    # Meal Bolus / Carb Correction with local dates inside the four-day window.
    assert all(row.event_type in ("Meal Bolus", "Carb Correction") for row in meals)
    local_dates = {row.meal_local[:10] for row in meals}
    assert local_dates <= {"2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13"}


# --- the versioned caveat block (M5-T2) ---------------------------------------------

STANDING_CAVEATS = (
    "Gaps: a gap is reported as a gap; no value is interpolated, forward-filled or "
    "zero-filled.",
    "Imports: offline CSV rows (imports_raw) are never joined into these live numbers.",
    "Scope: descriptive statistics of the stored series only; not a medical device, "
    "and not a basis for a treatment decision.",
)


def test_caveat_version_is_an_iso_date_and_stamped_in_the_contract():
    from datetime import date as Date

    assert Date.fromisoformat(report.CAVEAT_VERSION)  # raises on a non-date version
    assert report.CAVEAT_VERSION == "2026-11-24"

    conn = store.connect(":memory:")
    try:
        store.apply_migrations(conn)
        seed(conn)
        contract = report.compute_report(conn, window_days=4)
    finally:
        conn.close()
    assert contract.caveat_version == report.CAVEAT_VERSION
    assert contract.caveats()[0] == (
        f"Caveat block version {report.CAVEAT_VERSION}; code version {store.CODE_VERSION}."
    )


def test_sufficient_window_caveat_block_is_pinned_verbatim():
    conn = store.connect(":memory:")
    try:
        seed(conn)
        contract = report.compute_report(conn, window_days=4)
        markdown = report.render_markdown(contract)
    finally:
        conn.close()

    assert contract.caveats() == (
        f"Caveat block version 2026-11-24; code version {store.CODE_VERSION}.",
        "Window: 4 local day(s) ending 2026-11-13 (America/Chicago); 91.6% coverage, "
        "1055 of 1152 expected 5-minute readings present.",
        "Data gate: open at 91.6% coverage and 1047 analysed readings "
        "(thresholds 70.0% coverage and 12 analysed readings).",
        "Flags: 8 of 1055 present readings were excluded from the statistics; every "
        "flagged reading stays in the flag list and no reading is deleted.",
        *STANDING_CAVEATS,
    )
    # The markdown carries the same lines, in the same order, as the output's block.
    block_at = markdown.index("## Caveats")
    assert markdown[:block_at].rstrip().endswith("- compression_suspect:2026-11-13T02:45/03:20")
    rendered = markdown[block_at:].splitlines()
    assert rendered[0] == "## Caveats"
    assert rendered[1:] == [f"- {line}" for line in contract.caveats()]


def test_insufficient_window_caveat_block_states_the_closed_gate_verbatim():
    conn = store.connect(":memory:")
    try:
        seed(conn)
        contract = report.compute_report(conn)  # default 7 days over 4 fixture days
        markdown = report.render_markdown(contract)
    finally:
        conn.close()

    assert contract.insufficient_data is True
    assert contract.caveats() == (
        f"Caveat block version 2026-11-24; code version {store.CODE_VERSION}.",
        "Window: 7 local day(s) ending 2026-11-13 (America/Chicago); 52.3% coverage, "
        "1055 of 2016 expected 5-minute readings present.",
        "Data gate: closed at 52.3% coverage and 1047 analysed readings "
        "(thresholds 70.0% coverage and 12 analysed readings; reasons: coverage_below_min); "
        "no metric is emitted.",
        "Flags: 8 of 1055 present readings were excluded from the statistics; every "
        "flagged reading stays in the flag list and no reading is deleted.",
        *STANDING_CAVEATS,
    )
    # The refusal ships as text: the caveat block renders even when no metric does.
    for line in contract.caveats():
        assert f"- {line}" in markdown
    assert "Mean:" not in markdown


def test_empty_mirror_caveat_block_invents_no_window():
    conn = store.connect(":memory:")
    try:
        store.apply_migrations(conn)
        contract = report.compute_report(conn)
        markdown = report.render_markdown(contract)
    finally:
        conn.close()

    caveats = contract.caveats()
    assert caveats[0] == (
        f"Caveat block version 2026-11-24; code version {store.CODE_VERSION}."
    )
    assert caveats[1] == (
        "Window: no readings in the mirror, so there is no window to describe and no "
        "reading is invented to fill one."
    )
    assert caveats[2] == (
        "Data gate: closed at 0.0% coverage and 0 analysed readings "
        "(thresholds 70.0% coverage and 12 analysed readings; reasons: "
        "coverage_below_min, n_below_min); no metric is emitted."
    )
    assert caveats[3] == (
        "Flags: 0 of 0 present readings were excluded from the statistics; every flagged "
        "reading stays in the flag list and no reading is deleted."
    )
    assert caveats[4:] == STANDING_CAVEATS
    assert "## Caveats" in markdown and f"- {caveats[1]}" in markdown


def test_caveat_block_is_rendered_from_the_contract_not_a_fixed_string():
    """Different contract in -> different block: the numbers are read off the output."""
    base = report.ReportContract(
        window_days=1,
        window_start="2026-11-10",
        window_end="2026-11-10",
        n_entries=288,
        n_analysed=288,
        n_excluded=0,
        coverage_pct=100.0,
        gap_count=0,
        mean=124.6,
        tir_pct=97.9,
        below_pct=0.0,
        above_pct=2.1,
        cv_pct=20.3,
        gmi_pct=6.3,
        meals_logged=3,
        meals_analysed=3,
        flags=(),
        insufficient_data=False,
        reasons=(),
    )
    other = replace(
        base,
        window_days=3,
        window_start="2026-11-08",
        window_end="2026-11-10",
        n_entries=300,
        n_analysed=296,
        n_excluded=4,
        coverage_pct=34.7,
        insufficient_data=True,
        reasons=("coverage_below_min",),
        caveat_version="2099-01-01",
        code_version="9.9.9-test",
    )

    first = base.caveats()
    second = other.caveats()
    assert first[0] == (
        f"Caveat block version {report.CAVEAT_VERSION}; code version {store.CODE_VERSION}."
    )
    assert first[1] == (
        "Window: 1 local day(s) ending 2026-11-10 (America/Chicago); 100.0% coverage, "
        "288 of 288 expected 5-minute readings present."
    )
    assert first[2] == (
        "Data gate: open at 100.0% coverage and 288 analysed readings "
        "(thresholds 70.0% coverage and 12 analysed readings)."
    )
    assert first[3].startswith("Flags: 0 of 288 present readings were excluded")

    # The version stamp and every stated number follow the contract they were rendered from.
    assert second[0] == "Caveat block version 2099-01-01; code version 9.9.9-test."
    assert "3 local day(s) ending 2026-11-10" in second[1]
    assert "34.7% coverage, 300 of 864 expected" in second[1]
    assert second[2] == (
        "Data gate: closed at 34.7% coverage and 296 analysed readings "
        "(thresholds 70.0% coverage and 12 analysed readings; reasons: coverage_below_min); "
        "no metric is emitted."
    )
    assert "4 of 300 present readings" in second[3]
    assert second[4:] == first[4:] == STANDING_CAVEATS


def test_caveat_block_ships_in_the_json_output_and_is_deterministic(tmp_path):
    path = tmp_path / "mirror.sqlite"
    conn = store.connect(path)
    try:
        seed(conn)
    finally:
        conn.close()

    args = ["--db", str(path), "--window-days", "4", "--format", "json"]
    first = _run_module(args, hash_seed="0")
    second = _run_module(args, hash_seed="31337")
    assert first.returncode == 0, first.stderr
    assert first.stdout == second.stdout

    payload = json.loads(first.stdout)
    assert payload["report"]["caveats"] == [
        f"Caveat block version 2026-11-24; code version {store.CODE_VERSION}.",
        "Window: 4 local day(s) ending 2026-11-13 (America/Chicago); 91.6% coverage, "
        "1055 of 1152 expected 5-minute readings present.",
        "Data gate: open at 91.6% coverage and 1047 analysed readings "
        "(thresholds 70.0% coverage and 12 analysed readings).",
        "Flags: 8 of 1055 present readings were excluded from the statistics; every "
        "flagged reading stays in the flag list and no reading is deleted.",
        *STANDING_CAVEATS,
    ]

    md = _run_module(["--db", str(path), "--window-days", "4"], hash_seed="9")
    assert md.returncode == 0, md.stderr
    for line in payload["report"]["caveats"]:
        assert f"- {line}" in md.stdout


def test_importing_the_lingo_csv_leaves_the_caveat_block_unchanged():
    conn = store.connect(":memory:")
    try:
        seed(conn)
        before = report.compute_report(conn, window_days=4).caveats()
        importer.import_file(conn, FIXTURES / "lingo_export.csv", ingested_at=FETCHED_AT)
        after = report.compute_report(conn, window_days=4).caveats()
    finally:
        conn.close()
    assert after == before
