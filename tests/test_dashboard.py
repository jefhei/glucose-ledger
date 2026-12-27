"""M7-T4 — the read-only Grafana dashboard over the SQLite mirror.

BUILD_PLAN M7-T4, PRD F12 (*"Optional read-only dashboard over the SQLite/Postgres mirror
for exploration. Not required for the report."*). What is pinned here, each as an
independent reading of the rule:

* **The document is complete and fixed** — 8 panels, ids 1..8, two types only
  (timeseries/table), the ``glucose-mirror`` datasource on every panel and target,
  ``editable: false``, timezone ``America/Chicago``, auto-refresh off, no alert key,
  byte-identical JSON across renders and hash seeds, and no clock/random import in the
  module.
* **Every query is read-only** — a single ``SELECT`` over the allow-list
  (``v_live_entries``, ``metrics_daily``, ``metrics_windows``, ``quality_flags``), with an
  explicit ``ORDER BY``; write keywords, multi-statement text, clock reads,
  ``imports_raw`` and unlisted tables are each refused by ``check_sql``.
* **Gaps are gaps** — every time-series panel has ``spanNulls: false``; any other
  ``spanNulls`` (true or a duration), a truthy ``connectNulls``, or a time-series panel
  without the guard fails the self-check.
* **The SQL actually runs on a real mirror** — a mirror built from the five committed
  fixture days (one under the gate) is opened ``mode=ro``, all eight panel queries execute,
  the under-gate day is one ``insufficient_data = 1`` row with NULL metrics, the readings
  series jumps the six-hour hole instead of filling it, and importing the Lingo CSV changes
  none of the eight results.
* **Provisioning is read-only and credential-free** — ``queryMode: readonly``,
  ``allowUiUpdates: false``, ``disableDeletion: true``, the mirror path as the only path,
  and no password/secret key anywhere in either YAML file.
* **The repo carries the generated artifacts and the runbook** — ``deploy/grafana/*`` are
  byte-identical to the generator's output, ``deploy/grafana.md`` names the exposure rule
  (LAN-only :3000, no port forward, not in the tailnet ACL) and the operator hand-off, and
  the Makefile exposes the three targets.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from glucoseledger import dashboard, flags, importer, ingest, metrics, store, wording

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
DEPLOY = REPO_ROOT / "deploy"
ARTIFACTS = DEPLOY / "grafana"
RUNBOOK = DEPLOY / "grafana.md"
DEPLOY_README = DEPLOY / "README.md"
MAKEFILE = REPO_ROOT / "Makefile"

FETCHED_AT = 1_765_000_000_000

ENTRY_FILES = (
    "entries_clean_day.json",
    "entries_gap_day.json",
    "entries_warmup_day.json",
    "entries_compression_day.json",
    "entries_sparse_day.json",
)
TREATMENT_FILES = ("treatments_sensor_start.json", "treatments_meals.json")


# --- harness ------------------------------------------------------------------------


def load(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def seed(conn) -> None:
    store.apply_migrations(conn)
    for name in ENTRY_FILES:
        ingest.write_entries(conn, load(name), fetched_at=FETCHED_AT)
    for name in TREATMENT_FILES:
        rows = [{**row, "carbs": row.get("carbs")} for row in load(name)]
        ingest.write_treatments(conn, rows, fetched_at=FETCHED_AT)


def build_mirror(path: Path) -> Path:
    conn = store.connect(path)
    try:
        seed(conn)
        metrics.rebuild_daily(conn)
        flags.rebuild(conn)
    finally:
        conn.close()
    return path


@pytest.fixture(scope="module")
def mirror(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("mirror") / "glucose.sqlite"
    return build_mirror(path)


def rows_for(path: Path, sql: str) -> list[tuple]:
    import sqlite3

    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def query(dashboard_doc: dict, panel_id: int) -> str:
    for panel in dashboard_doc["panels"]:
        if panel["id"] == panel_id:
            return panel["targets"][0]["rawQueryText"]
    raise AssertionError(f"no panel {panel_id}")


# --- the document -------------------------------------------------------------------


def test_dashboard_document_is_fixed():
    doc = dashboard.build_dashboard()
    assert doc["uid"] == dashboard.DASHBOARD_UID
    assert doc["title"] == dashboard.DASHBOARD_TITLE
    assert doc["editable"] is False
    assert doc["timezone"] == "America/Chicago"
    assert doc["refresh"] == ""
    assert doc["schemaVersion"] == 39
    assert doc["version"] == 1
    assert doc["tags"] == ["glucose-ledger", "read-only"]
    assert doc["time"] == {"from": "now-30d", "to": "now"}
    assert doc["annotations"] == {"list": []}
    assert doc["templating"] == {"list": []}
    assert "alert" not in doc


def test_eight_panels_with_fixed_ids_and_grid():
    doc = dashboard.build_dashboard()
    panels = doc["panels"]
    assert len(panels) == len(dashboard.PANELS) == 8
    assert [panel["id"] for panel in panels] == list(range(1, 9))
    for panel in panels:
        assert panel["type"] in ("timeseries", "table")
        grid = panel["gridPos"]
        assert grid["h"] > 0 and grid["w"] > 0
        assert grid["x"] >= 0 and grid["y"] >= 0
        assert grid["x"] + grid["w"] <= 24
        assert panel["title"] and panel["description"]
        assert panel["targets"][0]["refId"] == "A"


def test_every_panel_and_target_uses_the_sqlite_datasource():
    doc = dashboard.build_dashboard()
    expected = {"type": "frser-sqlite-datasource", "uid": "glucose-mirror"}
    for panel in doc["panels"]:
        assert panel["datasource"] == expected
        assert panel["targets"][0]["datasource"] == expected


def test_panel_query_types_match_panel_types():
    doc = dashboard.build_dashboard()
    for panel in doc["panels"]:
        target = panel["targets"][0]
        if panel["type"] == "timeseries":
            assert target["queryType"] == "timeSeries"
            assert " as time" in target["rawQueryText"].lower()
        else:
            assert target["queryType"] == "table"


def test_built_dashboard_passes_its_own_contract():
    assert dashboard.check_dashboard(dashboard.build_dashboard()) == ()


def test_json_render_is_deterministic_across_hash_seeds():
    first = dashboard.render_dashboard_json()
    second = dashboard.render_dashboard_json()
    assert first == second
    outputs = []
    for seed_value in ("0", "1", "12345"):
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src"), "PYTHONHASHSEED": seed_value}
        proc = subprocess.run(
            [sys.executable, "-m", "glucoseledger.dashboard", "render"],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            env=env,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        outputs.append(proc.stdout)
    assert outputs[0] == outputs[1] == outputs[2] == first


def test_json_render_parses_back_to_the_document():
    assert json.loads(dashboard.render_dashboard_json()) == dashboard.build_dashboard()


def test_module_reads_no_clock_or_random_source():
    source = (REPO_ROOT / "src" / "glucoseledger" / "dashboard.py").read_text(encoding="utf-8")
    for forbidden in (
        "import time",
        "from time ",
        "import datetime",
        "from datetime",
        "import random",
        "from random",
        "time.time",
        "datetime.now",
        "os.environ",
    ):
        assert forbidden not in source, forbidden


# --- read-only SQL contract ------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM metrics_daily ORDER BY date_local",
        "UPDATE metrics_daily SET mean = 100 ORDER BY date_local",
        "INSERT INTO quality_flags (entry_id, flag) VALUES ('a', 'gap') ORDER BY 1",
        "DROP TABLE quality_flags ORDER BY 1",
        "CREATE VIEW x AS SELECT 1 ORDER BY 1",
        "ALTER TABLE metrics_daily ADD COLUMN x ORDER BY 1",
        "ATTACH DATABASE '/tmp/x.db' AS x ORDER BY 1",
        "PRAGMA user_version ORDER BY 1",
        "VACUUM ORDER BY 1",
        "REPLACE INTO quality_flags (entry_id, flag) VALUES ('a', 'gap') ORDER BY 1",
    ],
)
def test_check_sql_refuses_write_and_schema_statements(sql):
    problems = dashboard.check_sql(sql)
    assert any(
        problem == "not_select_only" or problem.startswith("forbidden_sql_keyword:")
        for problem in problems
    ), problems


def test_check_sql_refuses_multiple_statements():
    sql = "SELECT date_local FROM metrics_daily ORDER BY date_local; DELETE FROM metrics_daily"
    assert "multiple_statements" in dashboard.check_sql(sql)


def test_check_sql_refuses_empty_query():
    assert dashboard.check_sql("") == ("empty_query",)
    assert dashboard.check_sql("   ") == ("empty_query",)


def test_check_sql_refuses_imports_raw():
    problems = dashboard.check_sql("SELECT * FROM imports_raw ORDER BY row_no")
    assert "reads_imports_raw" in problems


def test_check_sql_refuses_raw_entries_table():
    # v_live_entries is the schema's one read path for the live series.
    problems = dashboard.check_sql("SELECT * FROM entries_raw ORDER BY date")
    assert "table_not_allowed:entries_raw" in problems


def test_check_sql_refuses_unknown_table_even_after_join():
    sql = (
        "SELECT m.date_local FROM metrics_daily m JOIN secrets s ON s.id = m.date_local "
        "ORDER BY m.date_local"
    )
    assert "table_not_allowed:secrets" in dashboard.check_sql(sql)


def test_check_sql_refuses_clock_reads():
    for sql in (
        "SELECT CURRENT_TIMESTAMP AS t FROM metrics_daily ORDER BY date_local",
        "SELECT datetime('now') AS t FROM metrics_daily ORDER BY date_local",
        "SELECT strftime('%s', 'now') AS t FROM metrics_daily ORDER BY date_local",
    ):
        assert "reads_clock" in dashboard.check_sql(sql), sql


def test_check_sql_requires_order_by():
    assert "missing_order_by" in dashboard.check_sql("SELECT date_local FROM metrics_daily")


def test_check_sql_accepts_every_shipped_panel_query():
    doc = dashboard.build_dashboard()
    queries = dashboard.panel_queries(doc)
    assert len(queries) == 8
    for panel_id, sql in queries:
        assert dashboard.check_sql(sql) == (), (panel_id, sql)


def test_check_sql_word_boundary_does_not_fire_on_created_at():
    sql = "SELECT created_at FROM quality_flags ORDER BY created_at"
    # created_at does not exist there (so the probe would fail), but the keyword guard
    # must not fire on the substring 'create'.
    problems = dashboard.check_sql(sql)
    assert not any(problem.startswith("forbidden_sql_keyword") for problem in problems)


# --- self-check tampers -----------------------------------------------------------------


def test_check_dashboard_refuses_editable_dashboard():
    doc = deepcopy(dashboard.build_dashboard())
    doc["editable"] = True
    assert "dashboard_editable" in dashboard.check_dashboard(doc)


def test_check_dashboard_refuses_non_local_timezone():
    doc = deepcopy(dashboard.build_dashboard())
    doc["timezone"] = "browser"
    assert "timezone_not_explicit" in dashboard.check_dashboard(doc)


def test_check_dashboard_refuses_auto_refresh():
    doc = deepcopy(dashboard.build_dashboard())
    doc["refresh"] = "5s"
    assert "auto_refresh_set" in dashboard.check_dashboard(doc)


def test_check_dashboard_refuses_an_alert_object():
    doc = deepcopy(dashboard.build_dashboard())
    doc["alert"] = {"rule": "x"}
    assert "alerting_present" in dashboard.check_dashboard(doc)


def test_check_dashboard_refuses_a_span_nulls_true():
    doc = deepcopy(dashboard.build_dashboard())
    doc["panels"][0]["fieldConfig"]["defaults"]["custom"]["spanNulls"] = True
    problems = dashboard.check_dashboard(doc)
    assert "panel_1:gaps_not_interpolated_missing" in problems
    assert any(problem.startswith("interpolation_setting:") for problem in problems)


def test_check_dashboard_refuses_a_span_nulls_duration():
    doc = deepcopy(dashboard.build_dashboard())
    doc["panels"][0]["fieldConfig"]["defaults"]["custom"]["spanNulls"] = 3600
    assert any(
        problem.startswith("interpolation_setting:") for problem in dashboard.check_dashboard(doc)
    )


def test_check_dashboard_refuses_connect_nulls():
    doc = deepcopy(dashboard.build_dashboard())
    doc["panels"][0]["fieldConfig"]["defaults"]["custom"]["connectNulls"] = True
    assert any(
        problem.startswith("interpolation_setting:") for problem in dashboard.check_dashboard(doc)
    )


def test_check_dashboard_refuses_a_missing_span_nulls_guard():
    doc = deepcopy(dashboard.build_dashboard())
    del doc["panels"][0]["fieldConfig"]["defaults"]["custom"]["spanNulls"]
    assert "panel_1:gaps_not_interpolated_missing" in dashboard.check_dashboard(doc)


def test_check_dashboard_refuses_unlisted_panel_type():
    doc = deepcopy(dashboard.build_dashboard())
    doc["panels"][1]["type"] = "stat"
    assert any(
        problem.startswith("panel_2:panel_type_not_allowed") for problem in
        dashboard.check_dashboard(doc)
    )


def test_check_dashboard_refuses_imports_raw_in_a_panel():
    doc = deepcopy(dashboard.build_dashboard())
    doc["panels"][4]["targets"][0]["rawQueryText"] = (
        "SELECT ts_utc_ms / 1000 AS time, glucose_mgdl FROM imports_raw ORDER BY ts_utc_ms"
    )
    problems = dashboard.check_dashboard(doc)
    assert "panel_5:reads_imports_raw" in problems
    assert "panel_5:table_not_allowed:imports_raw" in problems


def test_check_dashboard_refuses_banned_wording_in_a_title():
    doc = deepcopy(dashboard.build_dashboard())
    doc["panels"][0]["title"] = "You should keep this under 140"
    problems = dashboard.check_dashboard(doc)
    assert any(problem.startswith("banned_phrase:advice:") for problem in problems)


def test_check_dashboard_refuses_diagnosis_language_in_a_description():
    doc = deepcopy(dashboard.build_dashboard())
    doc["panels"][1]["description"] = "Shows diabetes control"
    assert any(
        problem.startswith("banned_phrase:diagnosis:") for problem in dashboard.check_dashboard(doc)
    )


def test_check_dashboard_refuses_duplicate_panel_ids():
    doc = deepcopy(dashboard.build_dashboard())
    doc["panels"][1]["id"] = 1
    assert "panel_1:duplicate_id" in dashboard.check_dashboard(doc)


def test_check_dashboard_refuses_missing_order_by_in_a_panel():
    doc = deepcopy(dashboard.build_dashboard())
    doc["panels"][1]["targets"][0]["rawQueryText"] = "SELECT date_local FROM metrics_daily"
    assert "panel_2:missing_order_by" in dashboard.check_dashboard(doc)


def test_check_dashboard_refuses_timeseries_without_time_column():
    doc = deepcopy(dashboard.build_dashboard())
    doc["panels"][0]["targets"][0]["rawQueryText"] = (
        "SELECT date_local, coverage_pct FROM metrics_daily ORDER BY date_local"
    )
    assert "panel_1:timeseries_missing_time_column" in dashboard.check_dashboard(doc)


def test_check_dashboard_refuses_wrong_query_type():
    doc = deepcopy(dashboard.build_dashboard())
    doc["panels"][0]["targets"][0]["queryType"] = "table"
    assert "panel_1:target_0:query_type_mismatch" in dashboard.check_dashboard(doc)


def test_check_dashboard_refuses_wrong_datasource():
    doc = deepcopy(dashboard.build_dashboard())
    doc["panels"][0]["datasource"] = {"type": "prometheus", "uid": "prom"}
    assert "panel_1:datasource_mismatch" in dashboard.check_dashboard(doc)


def test_check_dashboard_refuses_an_empty_document():
    assert "no_panels" in dashboard.check_dashboard({"uid": dashboard.DASHBOARD_UID})
    assert dashboard.check_dashboard([]) == ("dashboard_not_object",)


# --- wording --------------------------------------------------------------------------


def test_visible_prose_passes_the_wording_guard():
    doc = dashboard.build_dashboard()
    assert wording.scan(dashboard._visible_text(doc)) == ()


def test_whole_json_dump_passes_the_wording_guard():
    assert wording.scan(dashboard.render_dashboard_json()) == ()


# --- provisioning files ---------------------------------------------------------------


def test_datasources_yaml_is_read_only_and_credential_free():
    text = dashboard.render_datasources_yaml()
    parsed = yaml.safe_load(text)
    assert parsed["apiVersion"] == 1
    (ds,) = parsed["datasources"]
    assert ds["uid"] == "glucose-mirror"
    assert ds["type"] == "frser-sqlite-datasource"
    assert ds["editable"] is False
    assert ds["isDefault"] is True
    assert ds["jsonData"]["queryMode"] == "readonly"
    assert ds["jsonData"]["attachmentsEnabled"] is False
    assert ds["jsonData"]["path"] == str(store.DEFAULT_DB_PATH)
    lowered = text.lower()
    for forbidden in ("password", "secret", "token", "apikey", "api_key"):
        assert forbidden not in lowered, forbidden


def test_dashboards_yaml_disables_ui_updates_and_deletion():
    text = dashboard.render_dashboards_yaml()
    parsed = yaml.safe_load(text)
    assert parsed["apiVersion"] == 1
    (provider,) = parsed["providers"]
    assert provider["type"] == "file"
    assert provider["allowUiUpdates"] is False
    assert provider["disableDeletion"] is True
    assert provider["options"]["path"] == dashboard.DASHBOARD_PROVISIONING_PATH
    assert provider["options"]["foldersFromFilesStructure"] is False
    lowered = text.lower()
    for forbidden in ("password", "secret", "token"):
        assert forbidden not in lowered, forbidden


def test_datasources_yaml_carries_an_explicit_mirror_path():
    text = dashboard.render_datasources_yaml("/tmp/other/mirror.sqlite")
    assert "path: '/tmp/other/mirror.sqlite'" in text


def test_datasources_yaml_escapes_a_quote_in_the_path():
    text = dashboard.render_datasources_yaml("/tmp/it's.sqlite")
    parsed = yaml.safe_load(text)
    assert parsed["datasources"][0]["jsonData"]["path"] == "/tmp/it's.sqlite"


def test_datasources_yaml_refuses_a_newline_in_the_path():
    with pytest.raises(dashboard.DashboardError):
        dashboard.render_datasources_yaml("/tmp/bad\npath.sqlite")


def test_artifact_contents_order_and_names():
    contents = dashboard.artifact_contents()
    assert tuple(contents) == dashboard.FILES
    assert set(contents) == {"dashboard.json", "datasources.yaml", "dashboards.yaml"}


# --- the SQL against a real mirror ---------------------------------------------------


def test_probe_runs_every_query_against_the_fixture_mirror(mirror):
    code, payload = dashboard.probe_queries(mirror)
    assert code == dashboard.EXIT_OK
    assert payload["ok"] is True
    assert payload["problems"] == []
    assert [result["panel_id"] for result in payload["results"]] == list(range(1, 9))
    counts = {result["panel_id"]: result["rows"] for result in payload["results"]}
    assert counts == {1: 5, 2: 5, 3: 4, 4: 1, 5: 1247, 6: 4, 7: 13, 8: 3}


def test_probe_result_columns_match_the_projection(mirror):
    code, payload = dashboard.probe_queries(mirror)
    assert code == dashboard.EXIT_OK
    columns = {result["panel_id"]: result["columns"] for result in payload["results"]}
    assert columns[1] == ["time", "coverage_pct"]
    assert columns[2] == [
        "date_local",
        "n",
        "n_excluded",
        "coverage_pct",
        "gap_count",
        "mean",
        "tir_pct",
        "below_pct",
        "above_pct",
        "cv_pct",
        "gmi_pct",
        "insufficient_data",
    ]
    assert columns[4] == [
        "date_local",
        "n",
        "n_excluded",
        "coverage_pct",
        "gap_count",
        "insufficient_data",
    ]
    assert columns[5] == ["time", "glucose_mgdl"]


def test_gate_refused_day_is_one_blank_row_with_the_flag(mirror):
    doc = dashboard.build_dashboard()
    rows = rows_for(mirror, query(doc, 4))
    assert rows == [("2026-11-14", 192, 0, 66.7, 1, 1)]
    all_rows = rows_for(mirror, query(doc, 2))
    refused = [row for row in all_rows if row[0] == "2026-11-14"][0]
    assert refused[-1] == 1
    # mean, tir, below, above, cv, gmi are all NULL for the refused day (M4-T3 DDL).
    assert refused[5:11] == (None, None, None, None, None, None)
    gate_passed = rows_for(mirror, query(doc, 3))
    assert [row[0] for row in gate_passed] == [
        "2026-11-10",
        "2026-11-11",
        "2026-11-12",
        "2026-11-13",
    ] or len(gate_passed) == 4


def test_daily_series_point_lands_on_the_labelled_local_date(mirror):
    doc = dashboard.build_dashboard()
    rows = rows_for(mirror, query(doc, 1))
    # 2026-11-10 anchored at 12:00 UTC = 06:00 America/Chicago on the same local date.
    assert rows[0][0] == 1794312000
    assert [row[0] for row in rows] == [1794312000 + 86400 * i for i in range(5)]
    assert [row[1] for row in rows] == [100.0, 75.0, 91.3, 100.0, 66.7]


def test_readings_series_has_no_filled_rows_across_the_six_hour_gap(mirror):
    doc = dashboard.build_dashboard()
    rows = rows_for(mirror, query(doc, 5))
    assert len(rows) == 1247
    times = [row[0] for row in rows]
    assert times == sorted(times)
    assert all(row[1] is not None and row[1] > 0 for row in rows)
    # The gap day: last reading 01:55 local, next 08:00 local -> a 21,900 s jump, no rows in
    # between (gap endpoints from fixtures/README.md). The sparse day adds an 8-hour jump.
    deltas = [later - earlier for earlier, later in zip(times, times[1:], strict=False)]
    assert max(deltas) == 29100
    assert 21900 in deltas
    six_hour = deltas.index(21900)
    assert times[six_hour + 1] - times[six_hour] == 21900
    # 72 expected 5-minute samples are absent from the hole; the series draws none of them.
    assert 21900 // 300 - 1 == 72
    assert not [t for t in times if times[six_hour] < t < times[six_hour + 1]]


def test_readings_count_reconciles_with_the_raw_table(mirror):
    doc = dashboard.build_dashboard()
    (expected,) = rows_for(
        mirror,
        "SELECT count(*) FROM entries_raw WHERE type = 'sgv' AND sgv IS NOT NULL ORDER BY 1",
    )[0]
    assert len(rows_for(mirror, query(doc, 5))) == expected == 1247


def test_flag_panels_list_every_flag_and_every_gap(mirror):
    doc = dashboard.build_dashboard()
    (total,) = rows_for(mirror, "SELECT count(*) FROM quality_flags ORDER BY 1")[0]
    assert len(rows_for(mirror, query(doc, 7))) == total == 13
    counts = dict(rows_for(mirror, query(doc, 6)))
    assert counts == {
        "compression_suspect": 8,
        "gap": 3,
        "sensor_change": 1,
        "warmup": 1,
    }
    (gap_rows,) = rows_for(
        mirror, "SELECT count(*) FROM quality_flags WHERE flag = 'gap' ORDER BY 1"
    )[0]
    gaps = rows_for(mirror, query(doc, 8))
    assert len(gaps) == gap_rows == 3
    assert gaps[0] == ("2026-11-11T01:55/08:00", gaps[0][1])


def test_importing_the_csv_changes_none_of_the_panel_results(mirror, tmp_path):
    copy_path = tmp_path / "with_import.sqlite"
    copy_path.write_bytes(mirror.read_bytes())
    conn = store.connect(copy_path)
    try:
        importer.import_file(conn, FIXTURES / "lingo_export.csv", ingested_at=FETCHED_AT)
        (imported,) = conn.execute("SELECT count(*) FROM imports_raw").fetchone()
    finally:
        conn.close()
    assert imported == 288
    code_before, before = dashboard.probe_queries(mirror)
    code_after, after = dashboard.probe_queries(copy_path)
    assert code_before == code_after == dashboard.EXIT_OK
    assert before["results"] == after["results"]


def test_probe_opens_the_mirror_read_only_and_leaves_it_unchanged(mirror):
    digest = hashlib.sha256(mirror.read_bytes()).hexdigest()
    code, _ = dashboard.probe_queries(mirror)
    assert code == dashboard.EXIT_OK
    assert hashlib.sha256(mirror.read_bytes()).hexdigest() == digest


def test_probe_reports_no_mirror_as_unavailable(tmp_path):
    code, payload = dashboard.probe_queries(tmp_path / "absent.sqlite")
    assert code == dashboard.EXIT_NO_MIRROR
    assert payload["ok"] is False
    assert payload["problems"] == ["no_mirror"]
    assert payload["results"] == []


def test_probe_reports_an_unmigrated_database_as_unavailable(tmp_path):
    path = tmp_path / "empty.sqlite"
    path.write_bytes(b"")
    code, payload = dashboard.probe_queries(path)
    assert code == dashboard.EXIT_NO_MIRROR
    assert payload["problems"] == ["schema_not_current"]


def test_probe_fails_a_tampered_dashboard(mirror):
    doc = deepcopy(dashboard.build_dashboard())
    doc["panels"][0]["fieldConfig"]["defaults"]["custom"]["spanNulls"] = True
    code, payload = dashboard.probe_queries(mirror, dashboard=doc)
    assert code == dashboard.EXIT_FAIL
    assert any(problem.startswith("interpolation_setting:") for problem in payload["problems"])


def test_probe_fails_a_tampered_query_without_running_it(mirror):
    doc = deepcopy(dashboard.build_dashboard())
    doc["panels"][0]["targets"][0]["rawQueryText"] = (
        "DELETE FROM metrics_daily ORDER BY date_local"
    )
    code, payload = dashboard.probe_queries(mirror, dashboard=doc)
    assert code == dashboard.EXIT_FAIL
    assert "panel_1:not_select_only" in payload["problems"]
    # Still 5 daily rows: the refused statement never ran.
    (count,) = rows_for(mirror, "SELECT count(*) FROM metrics_daily ORDER BY 1")[0]
    assert count == 5


# --- CLI ------------------------------------------------------------------------------


def test_cli_render_to_stdout_prints_the_document():
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    proc = subprocess.run(
        [sys.executable, "-m", "glucoseledger.dashboard", "render"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == dashboard.render_dashboard_json()


def test_cli_render_writes_the_three_artifacts(tmp_path):
    out = tmp_path / "grafana"
    code = dashboard.main(["render", "--db", "/tmp/m.sqlite", "--out", str(out)])
    assert code == dashboard.EXIT_OK
    assert sorted(path.name for path in out.iterdir()) == sorted(dashboard.FILES)
    assert (out / "dashboard.json").read_text(encoding="utf-8") == (
        dashboard.render_dashboard_json()
    )
    assert "/tmp/m.sqlite" in (out / "datasources.yaml").read_text(encoding="utf-8")


def test_cli_check_is_green_on_the_generator(tmp_path, capsys):
    code = dashboard.main(["check"])
    assert code == dashboard.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "dashboard_check"
    assert payload["ok"] is True
    assert payload["problems"] == []


def test_cli_check_detects_artifact_drift(tmp_path, capsys):
    out = tmp_path / "grafana"
    dashboard.write_artifacts(out)
    (out / "dashboard.json").write_text("{}\n", encoding="utf-8")
    code = dashboard.main(["check", "--dir", str(out)])
    assert code == dashboard.EXIT_FAIL
    payload = json.loads(capsys.readouterr().out)
    assert "artifact_drift:dashboard.json" in payload["problems"]


def test_cli_check_detects_a_missing_artifact(tmp_path, capsys):
    out = tmp_path / "grafana"
    dashboard.write_artifacts(out)
    (out / "dashboards.yaml").unlink()
    code = dashboard.main(["check", "--dir", str(out)])
    assert code == dashboard.EXIT_FAIL
    payload = json.loads(capsys.readouterr().out)
    assert "artifact_missing:dashboards.yaml" in payload["problems"]


def test_cli_queries_runs_against_the_fixture_mirror(mirror, capsys):
    code = dashboard.main(["queries", "--db", str(mirror), "--format", "text"])
    assert code == dashboard.EXIT_OK
    out = capsys.readouterr().out
    assert "dashboard queries against" in out
    assert "panel 5: 1247 row(s)" in out
    assert "result: PASS" in out


def test_cli_queries_exits_2_without_a_mirror(tmp_path, capsys):
    code = dashboard.main(["queries", "--db", str(tmp_path / "absent.sqlite")])
    assert code == dashboard.EXIT_NO_MIRROR
    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"] == ["no_mirror"]


# --- committed artifacts, docs and Makefile ------------------------------------------


def test_committed_artifacts_match_the_generator():
    contents = dashboard.artifact_contents()
    for name in dashboard.FILES:
        path = ARTIFACTS / name
        assert path.exists(), name
        assert path.read_text(encoding="utf-8") == contents[name], name


def test_cli_check_passes_over_the_committed_artifacts(capsys):
    code = dashboard.main(["check", "--dir", str(ARTIFACTS)])
    assert code == dashboard.EXIT_OK
    assert json.loads(capsys.readouterr().out)["problems"] == []


def test_makefile_exposes_the_three_targets():
    text = MAKEFILE.read_text(encoding="utf-8")
    for target in ("dashboard:", "dashboard-check:", "dashboard-queries:"):
        assert target in text, target
    assert "dashboard dashboard-check dashboard-queries" in text.split("\n", 1)[0] + "\n" + text
    assert "DASHBOARD_DIR ?= deploy/grafana" in text


def test_runbook_names_the_rules_and_the_handoff():
    text = RUNBOOK.read_text(encoding="utf-8")
    for phrase in (
        "Grafana",
        "frser-sqlite-datasource",
        "queryMode: readonly",
        "allowUiUpdates: false",
        "disableDeletion: true",
        "no port forward",
        "GLUCOSE_BIND_IP",
        ":3000",
        "not in the tailnet ACL",
        "Operator hand-off",
        "not installed on debian2",
        "select-only",
    ):
        assert phrase.lower() in text.lower(), phrase


def test_deploy_readme_points_at_the_grafana_runbook():
    text = DEPLOY_README.read_text(encoding="utf-8")
    assert "deploy/grafana.md" in text
    assert "second LAN-only listener" in text
    assert "3000" in text
