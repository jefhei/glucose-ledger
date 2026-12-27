"""M7-T4 — a read-only Grafana dashboard over the SQLite mirror.

BUILD_PLAN M7-T4, PRD F12: *"Optional read-only dashboard over the SQLite/Postgres mirror
for exploration. Not required for the report."* Everything in the build plan that came
before this task defines what the mirror may contain; this module adds a **view** of it and
nothing else. The prohibitions therefore apply to the dashboard exactly as they apply to
the report:

* **Read-only, twice over.** The datasource provisioning pins the SQLite plugin to
  ``queryMode: readonly``; the dashboard itself is ``editable: false``; the file provider
  has ``allowUiUpdates: false`` and ``disableDeletion: true``; and every panel query is
  SELECT-only over an allow-list of tables. The self-check refuses a query that is not a
  single SELECT, that names a write keyword (``INSERT``/``UPDATE``/``DELETE``/``DROP``/…),
  that mentions ``imports_raw``, that reads a table outside
  :data:`ALLOWED_TABLES` (``v_live_entries``, ``metrics_daily``, ``metrics_windows``,
  ``quality_flags``), or that reads a clock (``CURRENT_TIMESTAMP``, ``datetime('now')``).
* **A gap is a gap.** Every time-series panel sets ``spanNulls: false`` and the self-check
  refuses any truthy ``spanNulls`` / ``connectNulls`` anywhere in the document. The daily
  queries return one row per stored day and no row for a day the mirror has none, so a hole
  is drawn as a hole and never joined across.
* **No number below the gate.** The daily metrics table selects the stored columns
  verbatim; a row with ``insufficient_data = 1`` has NULL metric columns by DDL (M4-T3), so
  the dashboard can only show a blank cell and the flag — it has no arithmetic of its own
  that could recompute or fill one. Days the gate refused get their own panel.
* **No metrics of its own.** The dashboard computes nothing; every panel is a SELECT over a
  column the mirror already holds. TIR/CV/GMI arrive from ``metrics_daily`` exactly as the
  report reads them.
* **Descriptive wording only.** Panel titles and descriptions are scanned by
  :func:`glucoseledger.wording.scan`; a banned phrase fails the self-check.
* **Not an alerting system.** The dashboard document is checked for an ``alert`` key and
  must not carry one (PRD anti-goal: no safety alerting, no alarms presented as
  protection). Auto-refresh is disabled (``refresh: ""``): the mirror is a nightly batch.
* **Deterministic.** Fixed ids, fixed panel order, fixed grid positions, fixed default
  time range, ``sort_keys=True`` on the JSON dump, and no clock, environment, random source
  or dict-order dependence: two renders are byte-identical.

Two artifacts are generated from this module and committed under ``deploy/grafana/``:

* ``dashboard.json`` — the dashboard document (8 panels, SQLite datasource ``glucose-mirror``);
* ``datasources.yaml`` — the datasource provider file with ``queryMode: readonly`` and the
  mirror path (``~/glucose/data/glucose.sqlite`` by default);
* ``dashboards.yaml`` — the file provider pointing Grafana at the folder ``dashboard.json``
  is copied into, with UI edits and deletion disabled.

Installing Grafana and the SQLite datasource plugin are **operator hand-offs** — this repo
never installs system packages. The runbook is ``deploy/grafana.md``. Grafana is not
installed on debian2 as of 2026-12-27, so the dashboard document has been validated
structurally and every panel query has been executed read-only against a mirror built from
the fixtures; it has not yet been rendered by a live Grafana process.

CLI (``python -m glucoseledger.dashboard``):

* ``render`` — write the three artifacts (``--out DIR``) or print ``dashboard.json``;
* ``check`` — the static contract over the generated document, plus a byte comparison
  against the committed artifacts when ``--dir`` is given (exit 0 pass, 1 broken/drifted);
* ``queries`` — execute every panel SQL read-only against the mirror (exit 0 all ran,
  1 a query failed, 2 no usable mirror on this host).
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from glucoseledger import store, wording

__all__ = [
    "ALLOWED_TABLES",
    "ARTIFACT_FILES",
    "DASHBOARD_PROVISIONING_PATH",
    "DASHBOARD_TITLE",
    "DASHBOARD_UID",
    "DATASOURCE_NAME",
    "DATASOURCE_TYPE",
    "DATASOURCE_UID",
    "EXIT_FAIL",
    "EXIT_NO_MIRROR",
    "EXIT_OK",
    "FILES",
    "PANEL_TYPES",
    "PANELS",
    "Panel",
    "DashboardError",
    "artifact_contents",
    "build_dashboard",
    "check_dashboard",
    "check_sql",
    "check_workspace",
    "main",
    "panel_queries",
    "probe_queries",
    "render_dashboard_json",
    "render_dashboards_yaml",
    "render_datasources_yaml",
    "write_artifacts",
]

#: The Grafana datasource plugin that reads a SQLite file (frser-sqlite-datasource). Pinned
#: by id in the provisioning file and in every panel target.
DATASOURCE_TYPE = "frser-sqlite-datasource"
DATASOURCE_UID = "glucose-mirror"
DATASOURCE_NAME = "GlucoseLedger mirror (read-only)"

DASHBOARD_UID = "glucose-ledger-mirror"
DASHBOARD_TITLE = "GlucoseLedger mirror (read-only)"

#: Where the file provider tells Grafana to look for ``dashboard.json``. The runbook copies
#: the artifact there; it is deliberately not inside the repo.
DASHBOARD_PROVISIONING_PATH = "/var/lib/grafana/dashboards/glucose-ledger"

#: The 8 artifacts, in write order.
FILES = ("dashboard.json", "datasources.yaml", "dashboards.yaml")
ARTIFACT_FILES = FILES

#: Panel types this module emits. Anything else (stat, gauge, alertlist…) is refused: a
#: dashboard over a nightly mirror earns its keep with tables and un-interpolated lines.
PANEL_TYPES = ("timeseries", "table")

#: The only mirror objects a panel query may read. ``imports_raw`` is absent by design
#: (PRD §Closed-World Invariants: an offline CSV must never inflate a live view), and so are
#: the raw tables: ``v_live_entries`` is the schema's one read path for the live series.
ALLOWED_TABLES = ("v_live_entries", "metrics_daily", "metrics_windows", "quality_flags")

#: SQL that would write, change schema or open a second data source. Word-bounded so
#: ``created_at`` does not fire on ``create``.
_FORBIDDEN_SQL = re.compile(
    r"\b(insert|update|delete|replace|drop|create|alter|attach|detach|vacuum|reindex|"
    r"pragma|trigger|begin|commit|rollback|savepoint|grant|revoke)\b",
    re.IGNORECASE,
)

#: Clock reads inside SQL: the dashboard is a view of a stored mirror, so it never asks for
#: the current time (PRD §Closed-World Invariants: no wall-clock reads in derived output).
_CLOCK_SQL = re.compile(
    r"\b(current_timestamp|current_time|current_date)\b"
    r"|datetime\s*\(\s*'now'"
    r"|strftime\s*\([^)]*'now'",
    re.IGNORECASE,
)

_TABLE_REF = re.compile(r"\b(?:from|join)\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)

#: Datasource reference embedded in every panel and target.
_DATASOURCE_REF: dict[str, str] = {"type": DATASOURCE_TYPE, "uid": DATASOURCE_UID}

#: Exit codes (shared vocabulary with overlay/authprobe/stackctl).
EXIT_OK = 0
EXIT_FAIL = 1
EXIT_NO_MIRROR = 2

#: Local-day panels anchor a daily point at 12:00 UTC, which is 06:00 in America/Chicago:
#: the point lands on the same local calendar date it is labelled with, for every date of
#: the year (no DST edge moves it off the day). The SQL does the conversion, never Python.
_LOCAL_NOON_SQL = "CAST(strftime('%s', date_local || 'T12:00:00Z') AS INTEGER)"


class DashboardError(Exception):
    """The artifact request itself is invalid (a path YAML cannot carry safely)."""


# --- the panel queries ----------------------------------------------------------------
#
# Every query is a fixed string with fixed column order and an explicit ORDER BY, so a
# table panel shows the same rows in the same order on every render. No query does
# arithmetic on glucose values; the numbers are the mirror's own columns.

Q_COVERAGE = (
    f"SELECT {_LOCAL_NOON_SQL} AS time, coverage_pct AS coverage_pct "
    "FROM metrics_daily ORDER BY date_local"
)

Q_DAILY = (
    "SELECT date_local, n, n_excluded, coverage_pct, gap_count, mean, tir_pct, below_pct, "
    "above_pct, cv_pct, gmi_pct, insufficient_data "
    "FROM metrics_daily ORDER BY date_local"
)

Q_RANGE = (
    f"SELECT {_LOCAL_NOON_SQL} AS time, tir_pct, below_pct, above_pct "
    "FROM metrics_daily WHERE insufficient_data = 0 ORDER BY date_local"
)

Q_INSUFFICIENT = (
    "SELECT date_local, n, n_excluded, coverage_pct, gap_count, insufficient_data "
    "FROM metrics_daily WHERE insufficient_data = 1 ORDER BY date_local"
)

Q_READINGS = (
    "SELECT date / 1000 AS time, sgv AS glucose_mgdl "
    "FROM v_live_entries WHERE type = 'sgv' AND sgv IS NOT NULL ORDER BY date"
)

Q_FLAG_COUNTS = (
    "SELECT flag, count(*) AS flags FROM quality_flags GROUP BY flag ORDER BY flag"
)

Q_FLAG_LIST = (
    "SELECT flag, detail, entry_id FROM quality_flags ORDER BY flag, detail, entry_id"
)

Q_GAPS = (
    "SELECT detail AS gap_window, entry_id FROM quality_flags WHERE flag = 'gap' "
    "ORDER BY detail, entry_id"
)


class Panel:
    """One panel: its contract (id, kind, SQL) and its fixed place on the grid."""

    __slots__ = ("panel_id", "title", "description", "kind", "sql", "grid", "unit")

    def __init__(
        self,
        panel_id: int,
        title: str,
        description: str,
        kind: str,
        sql: str,
        grid: tuple[int, int, int, int],
        unit: str | None = None,
    ) -> None:
        self.panel_id = panel_id
        self.title = title
        self.description = description
        self.kind = kind
        self.sql = sql
        self.grid = grid
        self.unit = unit


#: The panels, in render order. Titles and descriptions are descriptive only and scanned by
#: the wording guard in :func:`check_dashboard`.
PANELS: tuple[Panel, ...] = (
    Panel(
        1,
        "Daily coverage (%)",
        "Share of the 288 expected 5-minute readings present per local day "
        "(America/Chicago). A day the mirror has no row for is absent, never filled.",
        "timeseries",
        Q_COVERAGE,
        (0, 0, 12, 8),
        unit="percent",
    ),
    Panel(
        2,
        "Daily metrics",
        "Per local day: n, n_excluded, coverage_pct, gap_count, mean, tir_pct, below_pct, "
        "above_pct, cv_pct, gmi_pct and insufficient_data. A day with insufficient_data = 1 "
        "stores NULL metric columns, so its cells render blank.",
        "table",
        Q_DAILY,
        (12, 0, 12, 8),
    ),
    Panel(
        3,
        "Daily time in range, below and above (%)",
        "Percentages of the analysed readings per local day. Days under the data gate are "
        "omitted from this panel rather than filled.",
        "timeseries",
        Q_RANGE,
        (0, 8, 12, 8),
        unit="percent",
    ),
    Panel(
        4,
        "Days without sufficient data",
        "Local days the data gate refused: insufficient_data = 1, with coverage and counts "
        "only. No metric is emitted for these days.",
        "table",
        Q_INSUFFICIENT,
        (12, 8, 12, 8),
    ),
    Panel(
        5,
        "Live readings (mg/dL)",
        "Every live sgv reading as stored, in UTC seconds. Missing time is absent points: "
        "the line is not drawn across a hole.",
        "timeseries",
        Q_READINGS,
        (0, 16, 12, 8),
        unit="mg/dL",
    ),
    Panel(
        6,
        "Flag counts by type",
        "Count of quality_flags rows per flag. A flag annotates a reading; it never removes "
        "it.",
        "table",
        Q_FLAG_COUNTS,
        (12, 16, 12, 8),
    ),
    Panel(
        7,
        "Flag list",
        "Every quality flag with its detail window and entry_id, ordered by flag and detail.",
        "table",
        Q_FLAG_LIST,
        (0, 24, 24, 8),
    ),
    Panel(
        8,
        "Gap windows",
        "Each gap flag with the window it covers, from the quality_flags detail column.",
        "table",
        Q_GAPS,
        (0, 32, 24, 8),
    ),
)


# --- dashboard document -----------------------------------------------------------------


def _target(sql: str, query_type: str) -> dict[str, Any]:
    return {
        "datasource": dict(_DATASOURCE_REF),
        "queryType": query_type,
        "rawQueryText": sql,
        "refId": "A",
    }


def _panel_document(panel: Panel) -> dict[str, Any]:
    query_type = "timeSeries" if panel.kind == "timeseries" else "table"
    if panel.kind == "timeseries":
        defaults: dict[str, Any] = {
            "custom": {
                "drawStyle": "line",
                "lineInterpolation": "linear",
                "pointRadius": 1,
                # A gap is a gap: no line across missing samples, ever.
                "spanNulls": False,
            },
        }
        if panel.unit is not None:
            defaults["unit"] = panel.unit
        options: dict[str, Any] = {
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "multi", "sort": "none"},
        }
    else:
        defaults = {"custom": {"align": "auto", "filterable": False}}
        options = {"showHeader": True, "cellHeight": "sm"}
    x, y, w, h = panel.grid
    return {
        "datasource": dict(_DATASOURCE_REF),
        "description": panel.description,
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "id": panel.panel_id,
        "options": options,
        "targets": [_target(panel.sql, query_type)],
        "title": panel.title,
        "type": panel.kind,
    }


def build_dashboard() -> dict[str, Any]:
    """The dashboard document as a Python structure. Pure: no clock, no environment."""
    return {
        "annotations": {"list": []},
        "editable": False,
        "fiscalYearStartMonth": 0,
        "graphTooltip": 0,
        "id": None,
        "links": [],
        "panels": [_panel_document(panel) for panel in PANELS],
        # The mirror is a nightly batch; a dashboard polling it adds nothing.
        "refresh": "",
        "schemaVersion": 39,
        "tags": ["glucose-ledger", "read-only"],
        "templating": {"list": []},
        "time": {"from": "now-30d", "to": "now"},
        "timepicker": {},
        "timezone": "America/Chicago",
        "title": DASHBOARD_TITLE,
        "uid": DASHBOARD_UID,
        "version": 1,
        "weekStart": "",
    }


def render_dashboard_json() -> str:
    """The dashboard document as canonical JSON text (sorted keys, trailing newline)."""
    return json.dumps(build_dashboard(), indent=2, sort_keys=True) + "\n"


# --- provisioning files -------------------------------------------------------------------


def _yaml_scalar(value: str | Path) -> str:
    text = str(value)
    if "\n" in text or "\r" in text:
        raise DashboardError(f"a YAML scalar cannot carry a newline: {text!r}")
    return "'" + text.replace("'", "''") + "'"


def render_datasources_yaml(db_path: str | Path = store.DEFAULT_DB_PATH) -> str:
    """The datasource provider file: one SQLite datasource, ``queryMode: readonly``.

    Contains no credential: the datasource reads a local file and has no password. The
    Grafana admin password is set out-of-band by the operator (deploy/grafana.md).
    """
    path = _yaml_scalar(db_path)
    return (
        "# Generated by `make dashboard` from src/glucoseledger/dashboard.py — do not hand-edit.\n"
        "apiVersion: 1\n"
        "\n"
        "datasources:\n"
        f"  - name: {_yaml_scalar(DATASOURCE_NAME)}\n"
        f"    uid: {DATASOURCE_UID}\n"
        f"    type: {DATASOURCE_TYPE}\n"
        "    access: proxy\n"
        "    isDefault: true\n"
        "    editable: false\n"
        "    version: 1\n"
        "    jsonData:\n"
        f"      path: {path}\n"
        "      queryMode: readonly\n"
        "      attachmentsEnabled: false\n"
    )


def render_dashboards_yaml(
    path: str | Path = DASHBOARD_PROVISIONING_PATH,
) -> str:
    """The dashboard file provider: UI edits and deletion disabled, no secrets."""
    target = _yaml_scalar(path)
    return (
        "# Generated by `make dashboard` from src/glucoseledger/dashboard.py — do not hand-edit.\n"
        "apiVersion: 1\n"
        "\n"
        "providers:\n"
        "  - name: glucose-ledger\n"
        "    orgId: 1\n"
        "    folder: GlucoseLedger\n"
        "    type: file\n"
        "    disableDeletion: true\n"
        "    allowUiUpdates: false\n"
        "    updateIntervalSeconds: 300\n"
        "    options:\n"
        f"      path: {target}\n"
        "      foldersFromFilesStructure: false\n"
    )


def artifact_contents(
    db_path: str | Path = store.DEFAULT_DB_PATH,
    dashboard_path: str | Path = DASHBOARD_PROVISIONING_PATH,
) -> dict[str, str]:
    """The three generated files as text, keyed by file name, in :data:`FILES` order."""
    return {
        "dashboard.json": render_dashboard_json(),
        "datasources.yaml": render_datasources_yaml(db_path),
        "dashboards.yaml": render_dashboards_yaml(dashboard_path),
    }


def write_artifacts(
    out_dir: str | Path,
    db_path: str | Path = store.DEFAULT_DB_PATH,
    dashboard_path: str | Path = DASHBOARD_PROVISIONING_PATH,
) -> list[Path]:
    """Write the three artifacts into ``out_dir`` and return the paths written."""
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name, text in artifact_contents(db_path, dashboard_path).items():
        path = target / name
        path.write_text(text, encoding="utf-8")
        written.append(path)
    return written


# --- the self-check -------------------------------------------------------------------


def check_sql(sql: str) -> tuple[str, ...]:
    """Every way ``sql`` breaks the read-only contract, in a fixed order."""
    problems: list[str] = []
    if not isinstance(sql, str) or not sql.strip():
        return ("empty_query",)
    body = sql.strip()
    if not re.match(r"^select\b", body, re.IGNORECASE):
        problems.append("not_select_only")
    stripped = body[:-1].rstrip() if body.endswith(";") else body
    if ";" in stripped:
        problems.append("multiple_statements")
    forbidden = _FORBIDDEN_SQL.search(stripped)
    if forbidden:
        problems.append(f"forbidden_sql_keyword:{forbidden.group(0).lower()}")
    if _CLOCK_SQL.search(stripped):
        problems.append("reads_clock")
    if re.search(r"\bimports_raw\b", stripped, re.IGNORECASE):
        problems.append("reads_imports_raw")
    for match in _TABLE_REF.finditer(stripped):
        table = match.group(1).lower()
        if table not in ALLOWED_TABLES:
            problems.append(f"table_not_allowed:{table}")
    if not re.search(r"\border\s+by\b", stripped, re.IGNORECASE):
        problems.append("missing_order_by")
    return tuple(problems)


def panel_queries(dashboard: Any) -> tuple[tuple[int, str], ...]:
    """``(panel_id, sql)`` for every target, in panel order."""
    if not isinstance(dashboard, dict):
        return ()
    queries: list[tuple[int, str]] = []
    for panel in dashboard.get("panels") or ():
        if not isinstance(panel, dict):
            continue
        panel_id = panel.get("id")
        for target in panel.get("targets") or ():
            if isinstance(target, dict) and isinstance(target.get("rawQueryText"), str):
                queries.append((panel_id if isinstance(panel_id, int) else 0,
                                target["rawQueryText"]))
    return tuple(queries)


def _walk(node: Any, path: str = "") -> Iterator[tuple[str, Any, str]]:
    """Yield ``(key, value, path)`` for every dict entry, depth-first in document order."""
    if isinstance(node, dict):
        for key in node:
            value = node[key]
            child_path = f"{path}.{key}" if path else str(key)
            yield str(key), value, child_path
            yield from _walk(value, child_path)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            yield from _walk(item, f"{path}[{index}]")


def _visible_text(dashboard: dict[str, Any]) -> str:
    """The prose a human reads on the dashboard: title, tags, panel titles/descriptions."""
    parts: list[str] = []
    title = dashboard.get("title")
    if isinstance(title, str):
        parts.append(title)
    tags = dashboard.get("tags")
    if isinstance(tags, list):
        parts.extend(str(tag) for tag in tags)
    for panel in dashboard.get("panels") or ():
        if not isinstance(panel, dict):
            continue
        for key in ("title", "description"):
            value = panel.get(key)
            if isinstance(value, str):
                parts.append(value)
    return "\n".join(parts)


def check_dashboard(dashboard: Any) -> tuple[str, ...]:
    """Every way the dashboard document breaks the M7-T4 contract, in a fixed order."""
    problems: list[str] = []
    if not isinstance(dashboard, dict):
        return ("dashboard_not_object",)

    if dashboard.get("uid") != DASHBOARD_UID:
        problems.append("dashboard_uid_drifted")
    if dashboard.get("title") != DASHBOARD_TITLE:
        problems.append("dashboard_title_drifted")
    if dashboard.get("editable") is not False:
        problems.append("dashboard_editable")
    if dashboard.get("timezone") != "America/Chicago":
        problems.append("timezone_not_explicit")
    if dashboard.get("refresh") != "":
        problems.append("auto_refresh_set")
    if not isinstance(dashboard.get("schemaVersion"), int) or isinstance(
        dashboard.get("schemaVersion"), bool
    ):
        problems.append("schema_version_missing")

    panels = dashboard.get("panels")
    if not isinstance(panels, list) or not panels:
        problems.append("no_panels")
        panels = []

    seen_ids: set[int] = set()
    for panel in panels:
        if not isinstance(panel, dict):
            problems.append("panel_not_object")
            continue
        panel_id = panel.get("id")
        label = f"panel_{panel_id}" if isinstance(panel_id, int) else "panel_?"
        if not isinstance(panel_id, int) or isinstance(panel_id, bool) or panel_id <= 0:
            problems.append(f"{label}:invalid_id")
        elif panel_id in seen_ids:
            problems.append(f"{label}:duplicate_id")
        else:
            seen_ids.add(panel_id)

        kind = panel.get("type")
        if kind not in PANEL_TYPES:
            problems.append(f"{label}:panel_type_not_allowed:{kind}")
        for key in ("title", "description"):
            value = panel.get(key)
            if not isinstance(value, str) or not value.strip():
                problems.append(f"{label}:{key}_missing")
        if panel.get("datasource") != _DATASOURCE_REF:
            problems.append(f"{label}:datasource_mismatch")

        targets = panel.get("targets")
        if not isinstance(targets, list) or not targets:
            problems.append(f"{label}:no_targets")
            continue
        expected_query_type = "timeSeries" if kind == "timeseries" else "table"
        for index, target in enumerate(targets):
            if not isinstance(target, dict):
                problems.append(f"{label}:target_{index}_not_object")
                continue
            if target.get("datasource") != _DATASOURCE_REF:
                problems.append(f"{label}:target_{index}:datasource_mismatch")
            if target.get("queryType") != expected_query_type:
                problems.append(f"{label}:target_{index}:query_type_mismatch")
            sql = target.get("rawQueryText")
            for problem in check_sql(sql if isinstance(sql, str) else ""):
                problems.append(f"{label}:{problem}")
            if (
                kind == "timeseries"
                and isinstance(sql, str)
                and not re.search(r"\bas\s+time\b", sql, re.IGNORECASE)
            ):
                problems.append(f"{label}:timeseries_missing_time_column")

        if kind == "timeseries":
            defaults = (panel.get("fieldConfig") or {}).get("defaults") or {}
            custom = defaults.get("custom") if isinstance(defaults, dict) else None
            span_nulls = custom.get("spanNulls") if isinstance(custom, dict) else None
            if span_nulls is not False:
                problems.append(f"{label}:gaps_not_interpolated_missing")

    for key, value, path in _walk(dashboard):
        if key == "spanNulls" and value is not False:
            problems.append(f"interpolation_setting:{path}")
        if key == "connectNulls" and value:
            problems.append(f"interpolation_setting:{path}")
        if key == "alert":
            problems.append("alerting_present")

    for violation in wording.scan(_visible_text(dashboard)):
        problems.append(f"banned_phrase:{violation.category}:{violation.pattern}")
    return tuple(problems)


def check_workspace(artifact_dir: str | Path, contents: dict[str, str]) -> tuple[str, ...]:
    """Compare the committed artifacts with what the generator produces right now."""
    directory = Path(artifact_dir)
    problems: list[str] = []
    for name in FILES:
        path = directory / name
        if not path.exists():
            problems.append(f"artifact_missing:{name}")
            continue
        if path.read_text(encoding="utf-8") != contents[name]:
            problems.append(f"artifact_drift:{name}")
    return tuple(problems)


# --- read-only probe against a real mirror --------------------------------------------


def probe_queries(
    db_path: str | Path,
    dashboard: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Execute every panel query read-only against the mirror.

    Read-only twice: the connection is opened with ``mode=ro`` (SQLite refuses a write
    before this module's SQL contract is even consulted) and every query has already
    passed :func:`check_sql`. Exit code 0 all queries ran, 1 a query or the contract
    failed, 2 no usable mirror (missing file or unmigrated schema).
    """
    path = Path(db_path).expanduser()
    document = build_dashboard() if dashboard is None else dashboard
    payload: dict[str, Any] = {
        "action": "dashboard_queries",
        "database": str(path),
        "ok": False,
        "results": [],
        "problems": [],
        "code_version": store.CODE_VERSION,
    }
    if not path.exists():
        payload["problems"] = ["no_mirror"]
        return EXIT_NO_MIRROR, payload

    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        payload["problems"] = ["mirror_unreadable"]
        return EXIT_NO_MIRROR, payload
    conn.row_factory = sqlite3.Row
    try:
        try:
            store.require_schema(conn)
        except store.SchemaError:
            payload["problems"] = ["schema_not_current"]
            return EXIT_NO_MIRROR, payload

        problems: list[str] = []
        results: list[dict[str, Any]] = []
        for key, value, walk_path in _walk(document):
            if key == "spanNulls" and value is not False:
                problems.append(f"interpolation_setting:{walk_path}")
        for panel_id, sql in panel_queries(document):
            failures = check_sql(sql)
            if failures:
                problems.extend(f"panel_{panel_id}:{item}" for item in failures)
                continue
            try:
                cursor = conn.execute(sql)
                rows = cursor.fetchall()
            except sqlite3.Error as exc:
                problems.append(f"panel_{panel_id}:query_failed:{exc}")
                continue
            columns = [column[0] for column in cursor.description or ()]
            results.append(
                {
                    "panel_id": panel_id,
                    "columns": columns,
                    "rows": len(rows),
                }
            )
        payload["results"] = results
        payload["problems"] = problems
        payload["ok"] = not problems
        return (EXIT_OK if not problems else EXIT_FAIL), payload
    finally:
        conn.close()


# --- CLI ----------------------------------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m glucoseledger.dashboard",
        description="Read-only Grafana dashboard over the SQLite mirror: render the "
        "artifacts, check the contract, or run the panel SQL against a mirror.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    render = sub.add_parser("render", help="write the three artifacts (or print JSON)")
    render.add_argument("--db", default=str(store.DEFAULT_DB_PATH),
                        help="mirror path written into datasources.yaml")
    render.add_argument("--out", default=None,
                        help="directory to write the artifacts into (default: print JSON)")
    render.add_argument("--dashboard-path", default=DASHBOARD_PROVISIONING_PATH,
                        help="folder Grafana reads dashboard.json from")

    check = sub.add_parser("check", help="static contract check (+ artifact drift)")
    check.add_argument("--db", default=str(store.DEFAULT_DB_PATH),
                       help="mirror path the committed datasources.yaml should name")
    check.add_argument("--dir", default=None,
                       help="artifact directory to compare against the generator")
    check.add_argument("--dashboard-path", default=DASHBOARD_PROVISIONING_PATH,
                       help="folder Grafana reads dashboard.json from")

    queries = sub.add_parser("queries", help="run every panel query on the mirror (read-only)")
    queries.add_argument("--db", default=str(store.DEFAULT_DB_PATH))
    queries.add_argument("--format", choices=("json", "text"), default="json")
    return parser


def _render_queries_text(payload: dict[str, Any]) -> str:
    lines = [f"dashboard queries against {payload['database']} (read-only)"]
    for result in payload["results"]:
        lines.append(
            f"  panel {result['panel_id']}: {result['rows']} row(s), "
            f"columns: {', '.join(result['columns'])}"
        )
    lines.append("  result: PASS" if payload["ok"]
                 else "  result: FAIL — " + ", ".join(payload["problems"]))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    if args.command == "render":
        try:
            if args.out is None:
                sys.stdout.write(render_dashboard_json())
            else:
                written = write_artifacts(args.out, args.db, args.dashboard_path)
                _emit(
                    {
                        "action": "dashboard_render",
                        "written": [str(path) for path in written],
                        "code_version": store.CODE_VERSION,
                    }
                )
        except DashboardError as exc:
            sys.stderr.write(f"error: {exc}\n")
            return EXIT_FAIL
        return EXIT_OK

    if args.command == "check":
        problems = list(check_dashboard(build_dashboard()))
        artifacts: list[str] = []
        if args.dir is not None:
            try:
                contents = artifact_contents(args.db, args.dashboard_path)
            except DashboardError as exc:
                sys.stderr.write(f"error: {exc}\n")
                return EXIT_FAIL
            problems.extend(check_workspace(args.dir, contents))
            artifacts = [str(Path(args.dir) / name) for name in FILES]
        payload = {
            "action": "dashboard_check",
            "ok": not problems,
            "problems": problems,
            "artifacts": artifacts,
            "code_version": store.CODE_VERSION,
        }
        _emit(payload)
        return EXIT_OK if not problems else EXIT_FAIL

    code, payload = probe_queries(args.db)
    if args.format == "text":
        sys.stdout.write(_render_queries_text(payload) + "\n")
    else:
        _emit(payload)
    return code


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
