"""M3-T2 — the SQLite mirror: schema, migrations, and the invariants expressed in DDL.

BUILD_PLAN M3-T2, PRD §Data Contracts. Nightscout is the source of truth; this database is
a projection of it, so every rule below is about *what the mirror is allowed to contain*.
The schema is not a suggestion enforced by the Python that writes to it — each prohibition
from PRD §Closed-World Invariants that can be expressed in SQLite is a CHECK constraint or a
trigger here, so a bug in the ETL, the metrics code or a hand-run `sqlite3` session hits a
wall instead of quietly producing a number nobody can recompute.

What the DDL enforces:

* **Raw is append-only.** ``entries_raw``, ``treatments_raw`` and ``imports_raw`` carry
  ``BEFORE UPDATE`` and ``BEFORE DELETE`` triggers that ``RAISE(ABORT)``. ``INSERT OR
  IGNORE`` still works (that is the ETL's dedupe path); ``INSERT OR REPLACE`` does not,
  because the connection turns on ``recursive_triggers`` so REPLACE's implicit delete fires
  the same guard. A re-run cannot duplicate a row and cannot overwrite or drop one.
* **A gap is a gap.** Nothing in this layer creates rows; the tables accept only what the
  API returned. There is no interpolation column, no placeholder row and no write path that
  fills one. The ``delta`` column is copied, never computed across a hole.
* **No fabricated values.** ``sgv`` must be a positive integer or NULL — a zero-filled or
  forward-filled reading fails the CHECK, so the "never zero-fill" invariant has a
  database-level proof rather than a code review.
* **Imports cannot become live data.** ``imports_raw`` is a separate table with no foreign
  key into ``entries_raw`` and no view that unions the two; ``v_live_entries`` is the only
  read path for the live series and selects from ``entries_raw`` alone. ``source`` must say
  which exporter the rows came from, so a CSV row can never be tagged as live.
* **No metric below the data threshold.** ``metrics_daily`` and ``metrics_windows`` refuse a
  row with ``insufficient_data = 0`` unless ``coverage_pct >= 70``, ``n >= 12`` and every
  metric column is non-NULL; they refuse a row with ``insufficient_data = 1`` that carries
  a number. Both halves of the gate are DDL since migration v3 (M4-T3): before it the schema
  enforced the coverage half and the "no number when flagged" half only, and ``min_n`` was a
  module constant a hand-written ``sqlite3`` row could ignore. Breaking a derived table's
  definition means rebuilding it, so v3 copies every row it can still represent and rewrites
  a row that claimed a number it could not support into the refusal row the gate writes.
  ``metrics_daily.n_excluded`` (migration v2, M4-T2) records how many *present* readings the
  flag rules kept out of ``n``, so ``coverage_pct`` (a presence measure) and ``n`` (an
  analysed count) can be reconciled by a reader instead of being taken on trust.
* **UTC, epoch milliseconds, no local-time sort key.** Raw timestamps are integer ms UTC;
  the Nightscout ``dateString`` is kept verbatim as display text and is never a sort key.
  Derived tables key on an explicit ``America/Chicago`` local date (``YYYY-MM-DD``), which
  is the only place a local date exists.

What it deliberately does not enforce: the referential
integrity of ``quality_flags.entry_id`` (a ``gap`` flag attaches to the last reading before
the hole, and a rebuild must be able to insert flags without the raw row changing), and any
arithmetic relationship between TIR/TBR/TAR (the exclusions in M4-T2 decide the denominator;
a CHECK would make a later definition change a schema migration).

Migrations are an ordered list applied inside a transaction and recorded in
``PRAGMA user_version`` plus ``schema_migrations``. Applying twice is a no-op; a database
newer than the code is refused rather than silently downgraded. Nothing in this module reads
the clock, the environment or the network, so two runs over the same input produce the same
bytes.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "CODE_VERSION",
    "DEFAULT_DB_PATH",
    "ENV_OVERRIDE",
    "FLAGS",
    "MIN_COVERAGE_PCT",
    "MIN_N",
    "MIGRATION_SQL_V1",
    "MIGRATION_SQL_V3",
    "MIGRATIONS",
    "RAW_TABLES",
    "TABLES",
    "Migration",
    "SchemaError",
    "apply_migrations",
    "connect",
    "main",
    "require_schema",
    "resolve_path",
    "schema_version",
    "verify_schema",
]

from glucoseledger import __version__

#: Stamped into every derived row, so a metric can be traced to the code that produced it.
#: PRD §Closed-World Invariants: "same raw tables in → byte-identical JSON out, with the
#: code version stamped in the output".
CODE_VERSION = __version__

#: Where the deployment keeps the mirror. Outside the repo, like the secrets.
DEFAULT_DB_PATH = Path.home() / "glucose" / "data" / "glucose.sqlite"

#: Environment variable that points the CLI at a different database (tests, a second host).
ENV_OVERRIDE = "GLUCOSE_DB"

#: PRD F6/F7 min-data gate: below this coverage no metric is emitted.
MIN_COVERAGE_PCT = 70.0

#: The other half of the same gate (M4-T3): fewer readings than this in the analysed set and
#: no metric is emitted, whatever the coverage. Kept here because the DDL formats it into the
#: CHECK; :mod:`glucoseledger.gate` imports it as its floor and refuses to be called lower.
MIN_N = 12

#: The flag vocabulary of PRD F8, in the order the report prints them.
FLAGS = ("warmup", "gap", "compression_suspect", "sensor_change")

#: Append-only tables: mirrored from the API or written once by an importer.
RAW_TABLES = ("entries_raw", "treatments_raw", "imports_raw")

#: Rebuildable tables: derived from the raw layer and replaceable at any time.
DERIVED_TABLES = ("quality_flags", "metrics_daily", "metrics_windows")

#: Every table the mirror owns. ``schema_migrations`` is the audit trail of ``user_version``.
TABLES = RAW_TABLES + DERIVED_TABLES


class SchemaError(Exception):
    """The database is missing, unreadable, older than the code, or newer than it."""


@dataclass(frozen=True)
class Migration:
    """One ordered schema step. ``statements`` run in a single transaction."""

    version: int
    name: str
    statements: tuple[str, ...]


# The v1 statements are frozen: they are what a database created today contains, forever.
# A change to the model is a new Migration appended to MIGRATIONS, never an edit here.
MIGRATION_SQL_V1: tuple[str, ...] = (
    # --- audit trail of what has been applied ---------------------------------------
    """
    CREATE TABLE schema_migrations (
        version INTEGER NOT NULL PRIMARY KEY,
        name    TEXT    NOT NULL,
        CHECK (version >= 1),
        CHECK (name <> '')
    )
    """,
    # --- the live series: verbatim Nightscout /api/v1/entries rows -------------------
    #
    # Field names are the API's own (``dateString`` included) so the mirror is literally
    # the payload; ``fetched_at`` is the only added column and is supplied by the caller.
    # ``sgv`` is mg/dL as delivered and is never converted in place.
    """
    CREATE TABLE entries_raw (
        _id         TEXT    NOT NULL PRIMARY KEY,
        sgv         INTEGER,
        date        INTEGER NOT NULL,
        dateString  TEXT,
        type        TEXT    NOT NULL DEFAULT 'sgv',
        direction   TEXT,
        device      TEXT,
        delta       REAL,
        fetched_at  INTEGER NOT NULL,
        CHECK (_id <> ''),
        CHECK (sgv IS NULL OR (typeof(sgv) = 'integer' AND sgv > 0)),
        CHECK (type IN ('sgv', 'mbg', 'cal')),
        CHECK (date > 0),
        CHECK (fetched_at > 0)
    )
    """,
    "CREATE INDEX idx_entries_raw_date ON entries_raw (date)",
    "CREATE INDEX idx_entries_raw_fetched_at ON entries_raw (fetched_at)",
    # --- treatments: meals, notes, sensor start/stop --------------------------------
    #
    # ``date`` is the epoch-ms event time and is required: the warmup window (M4-T2) is
    # dated by the ``Sensor Start`` event, and a treatment without a time cannot date it.
    """
    CREATE TABLE treatments_raw (
        _id        TEXT    NOT NULL PRIMARY KEY,
        eventType  TEXT,
        created_at TEXT,
        date       INTEGER NOT NULL,
        carbs      REAL,
        notes      TEXT,
        enteredBy  TEXT,
        fetched_at INTEGER NOT NULL,
        CHECK (_id <> ''),
        CHECK (date > 0),
        CHECK (fetched_at > 0),
        CHECK (carbs IS NULL OR carbs >= 0)
    )
    """,
    "CREATE INDEX idx_treatments_raw_date ON treatments_raw (date)",
    # --- offline CSV exports: a different series, kept apart ---------------------------------
    #
    # (source_file, row_no) is the dedupe key, so re-importing the same file is a no-op
    # without a content hash. ``ts_local`` is the wall clock exactly as exported (no
    # offset — the Lingo shape); ``ts_utc_ms`` is that instant resolved with ``tz`` named
    # explicitly, which is the only form any downstream code may sort on.
    """
    CREATE TABLE imports_raw (
        source_file  TEXT    NOT NULL,
        source       TEXT    NOT NULL,
        row_no       INTEGER NOT NULL,
        ts_local     TEXT    NOT NULL,
        tz           TEXT    NOT NULL,
        ts_utc_ms    INTEGER NOT NULL,
        glucose_mgdl INTEGER,
        ingested_at  INTEGER NOT NULL,
        PRIMARY KEY (source_file, row_no),
        CHECK (source_file <> ''),
        CHECK (source IN ('lingo', 'clarity')),
        CHECK (row_no >= 1),
        CHECK (ts_local <> ''),
        CHECK (tz <> ''),
        CHECK (ts_utc_ms > 0),
        CHECK (ingested_at > 0),
        CHECK (glucose_mgdl IS NULL OR glucose_mgdl > 0)
    )
    """,
    "CREATE INDEX idx_imports_raw_ts ON imports_raw (ts_utc_ms)",
    "CREATE INDEX idx_imports_raw_file ON imports_raw (source_file, source)",
    # --- derived: quality flags ------------------------------------------------------
    #
    # Flags annotate; they never remove a row. ``gap`` attaches to the last reading before
    # the hole and carries the window in ``detail`` (e.g. "2026-11-11T01:55/08:00").
    # Rebuildable, so DELETE is allowed here — only the raw tables are append-only.
    f"""
    CREATE TABLE quality_flags (
        entry_id TEXT NOT NULL,
        flag     TEXT NOT NULL,
        detail   TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (entry_id, flag),
        CHECK (entry_id <> ''),
        CHECK (flag IN ({", ".join(repr(flag) for flag in FLAGS)}))
    )
    """,
    "CREATE INDEX idx_quality_flags_flag ON quality_flags (flag)",
    # --- derived: per-day metrics ----------------------------------------------------
    #
    # The coverage gate is a CHECK, not a convention: a row cannot claim a number while
    # coverage is under 70 % or ``insufficient_data`` is set, and cannot claim
    # insufficient_data while carrying one. ``tir/below/above`` are percentages of the
    # accepted denominator (PRD F6).
    """
    CREATE TABLE metrics_daily (
        date_local        TEXT    NOT NULL PRIMARY KEY,
        n                 INTEGER NOT NULL,
        coverage_pct      REAL    NOT NULL,
        gap_count         INTEGER NOT NULL DEFAULT 0,
        mean              REAL,
        tir_pct           REAL,
        below_pct         REAL,
        above_pct         REAL,
        cv_pct            REAL,
        gmi_pct           REAL,
        insufficient_data INTEGER NOT NULL,
        code_version      TEXT    NOT NULL,
        CHECK (date_local GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
        CHECK (n >= 0),
        CHECK (coverage_pct BETWEEN 0 AND 100),
        CHECK (gap_count >= 0),
        CHECK (insufficient_data IN (0, 1)),
        CHECK (code_version <> ''),
        CHECK (mean IS NULL OR mean > 0),
        CHECK (tir_pct   IS NULL OR tir_pct   BETWEEN 0 AND 100),
        CHECK (below_pct IS NULL OR below_pct BETWEEN 0 AND 100),
        CHECK (above_pct IS NULL OR above_pct BETWEEN 0 AND 100),
        CHECK (cv_pct    IS NULL OR cv_pct >= 0),
        CHECK (gmi_pct   IS NULL OR gmi_pct BETWEEN 0 AND 100),
        CHECK (
            (insufficient_data = 1
                AND mean IS NULL AND tir_pct IS NULL AND below_pct IS NULL
                AND above_pct IS NULL AND cv_pct IS NULL AND gmi_pct IS NULL)
            OR
            (insufficient_data = 0
                AND coverage_pct >= 70.0 AND n >= 1
                AND mean IS NOT NULL AND tir_pct IS NOT NULL AND below_pct IS NOT NULL
                AND above_pct IS NOT NULL AND cv_pct IS NOT NULL AND gmi_pct IS NOT NULL)
        )
    )
    """,
    # --- derived: multi-day windows --------------------------------------------------
    #
    # Same gate as the daily table. ``window_start`` is the local date of the first day.
    """
    CREATE TABLE metrics_windows (
        window_start      TEXT    NOT NULL,
        window_days       INTEGER NOT NULL,
        n                 INTEGER NOT NULL,
        coverage_pct      REAL    NOT NULL,
        gap_count         INTEGER NOT NULL DEFAULT 0,
        mean              REAL,
        tir_pct           REAL,
        below_pct         REAL,
        above_pct         REAL,
        cv_pct            REAL,
        gmi_pct           REAL,
        insufficient_data INTEGER NOT NULL,
        code_version      TEXT    NOT NULL,
        PRIMARY KEY (window_start, window_days),
        CHECK (window_start GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
        CHECK (window_days >= 1),
        CHECK (n >= 0),
        CHECK (coverage_pct BETWEEN 0 AND 100),
        CHECK (gap_count >= 0),
        CHECK (insufficient_data IN (0, 1)),
        CHECK (code_version <> ''),
        CHECK (mean IS NULL OR mean > 0),
        CHECK (tir_pct   IS NULL OR tir_pct   BETWEEN 0 AND 100),
        CHECK (below_pct IS NULL OR below_pct BETWEEN 0 AND 100),
        CHECK (above_pct IS NULL OR above_pct BETWEEN 0 AND 100),
        CHECK (cv_pct    IS NULL OR cv_pct >= 0),
        CHECK (gmi_pct   IS NULL OR gmi_pct BETWEEN 0 AND 100),
        CHECK (
            (insufficient_data = 1
                AND mean IS NULL AND tir_pct IS NULL AND below_pct IS NULL
                AND above_pct IS NULL AND cv_pct IS NULL AND gmi_pct IS NULL)
            OR
            (insufficient_data = 0
                AND coverage_pct >= 70.0 AND n >= 1
                AND mean IS NOT NULL AND tir_pct IS NOT NULL AND below_pct IS NOT NULL
                AND above_pct IS NOT NULL AND cv_pct IS NOT NULL AND gmi_pct IS NOT NULL)
        )
    )
    """,
    # --- the only read path for the live series --------------------------------------
    #
    # Deliberately narrow and deliberately free of imports_raw: the metrics layer reads
    # this view, and a test asserts no view in the schema mentions imports_raw at all.
    """
    CREATE VIEW v_live_entries AS
    SELECT _id, sgv, date, dateString, type, direction, device, delta
    FROM entries_raw
    """,
    # --- append-only triggers --------------------------------------------------------
    *tuple(
        f"""
        CREATE TRIGGER {table}_no_update BEFORE UPDATE ON {table}
        BEGIN
            SELECT RAISE(ABORT, '{table} is append-only: UPDATE is refused');
        END
        """
        for table in RAW_TABLES
    ),
    *tuple(
        f"""
        CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table}
        BEGIN
            SELECT RAISE(ABORT, '{table} is append-only: DELETE is refused');
        END
        """
        for table in RAW_TABLES
    ),
)

# --- v3 (M4-T3): the ``min_n`` half of the data gate becomes DDL ----------------------
#
# A CHECK constraint cannot be altered in place, so both metric tables are rebuilt: create the
# tightened shape, copy every row, drop the old table, rename. Both are derived and
# rebuildable, and the raw layer is never touched — the append-only tables, their triggers
# and the live view are all outside this migration.
#
# One row shape the v1 CHECK permitted is no longer representable: ``insufficient_data = 0``
# with a number while ``n`` is under ``MIN_N`` (the v1 check only bounded ``n >= 1``). Such a
# row is rewritten into exactly the row the gate writes for that day — same local date, same
# ``n``, same ``coverage_pct``, the metric columns NULL, ``insufficient_data = 1`` — so the
# migration cannot fail on legacy data and cannot preserve a claim the gate forbids.
_GATE_CHECK_V3 = f"""
        CHECK (
            (insufficient_data = 1
                AND mean IS NULL AND tir_pct IS NULL AND below_pct IS NULL
                AND above_pct IS NULL AND cv_pct IS NULL AND gmi_pct IS NULL)
            OR
            (insufficient_data = 0
                AND coverage_pct >= {MIN_COVERAGE_PCT} AND n >= {MIN_N}
                AND mean IS NOT NULL AND tir_pct IS NOT NULL AND below_pct IS NOT NULL
                AND above_pct IS NOT NULL AND cv_pct IS NOT NULL AND gmi_pct IS NOT NULL)
        )
"""

#: ``TRUE`` for a stored row the tightened gate cannot carry as a number.
_V3_UNSUPPORTED = (
    f"insufficient_data = 0 AND (coverage_pct < {MIN_COVERAGE_PCT} OR n < {MIN_N})"
)

MIGRATION_SQL_V3: tuple[str, ...] = (
    f"""
    CREATE TABLE metrics_daily_v3 (
        date_local        TEXT    NOT NULL PRIMARY KEY,
        n                 INTEGER NOT NULL,
        n_excluded        INTEGER NOT NULL DEFAULT 0,
        coverage_pct      REAL    NOT NULL,
        gap_count         INTEGER NOT NULL DEFAULT 0,
        mean              REAL,
        tir_pct           REAL,
        below_pct         REAL,
        above_pct         REAL,
        cv_pct            REAL,
        gmi_pct           REAL,
        insufficient_data INTEGER NOT NULL,
        code_version      TEXT    NOT NULL,
        CHECK (date_local GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
        CHECK (n >= 0),
        CHECK (n_excluded >= 0),
        CHECK (coverage_pct BETWEEN 0 AND 100),
        CHECK (gap_count >= 0),
        CHECK (insufficient_data IN (0, 1)),
        CHECK (code_version <> ''),
        CHECK (mean IS NULL OR mean > 0),
        CHECK (tir_pct   IS NULL OR tir_pct   BETWEEN 0 AND 100),
        CHECK (below_pct IS NULL OR below_pct BETWEEN 0 AND 100),
        CHECK (above_pct IS NULL OR above_pct BETWEEN 0 AND 100),
        CHECK (cv_pct    IS NULL OR cv_pct >= 0),
        CHECK (gmi_pct   IS NULL OR gmi_pct BETWEEN 0 AND 100),
    {_GATE_CHECK_V3}
    )
    """,
    f"""
    INSERT INTO metrics_daily_v3 (
        date_local, n, n_excluded, coverage_pct, gap_count, mean, tir_pct, below_pct,
        above_pct, cv_pct, gmi_pct, insufficient_data, code_version
    )
    SELECT
        date_local, n, n_excluded, coverage_pct, gap_count,
        CASE WHEN {_V3_UNSUPPORTED} THEN NULL ELSE mean END,
        CASE WHEN {_V3_UNSUPPORTED} THEN NULL ELSE tir_pct END,
        CASE WHEN {_V3_UNSUPPORTED} THEN NULL ELSE below_pct END,
        CASE WHEN {_V3_UNSUPPORTED} THEN NULL ELSE above_pct END,
        CASE WHEN {_V3_UNSUPPORTED} THEN NULL ELSE cv_pct END,
        CASE WHEN {_V3_UNSUPPORTED} THEN NULL ELSE gmi_pct END,
        CASE WHEN {_V3_UNSUPPORTED} THEN 1 ELSE insufficient_data END,
        code_version
    FROM metrics_daily
    """,
    "DROP TABLE metrics_daily",
    "ALTER TABLE metrics_daily_v3 RENAME TO metrics_daily",
    f"""
    CREATE TABLE metrics_windows_v3 (
        window_start      TEXT    NOT NULL,
        window_days       INTEGER NOT NULL,
        n                 INTEGER NOT NULL,
        coverage_pct      REAL    NOT NULL,
        gap_count         INTEGER NOT NULL DEFAULT 0,
        mean              REAL,
        tir_pct           REAL,
        below_pct         REAL,
        above_pct         REAL,
        cv_pct            REAL,
        gmi_pct           REAL,
        insufficient_data INTEGER NOT NULL,
        code_version      TEXT    NOT NULL,
        PRIMARY KEY (window_start, window_days),
        CHECK (window_start GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
        CHECK (window_days >= 1),
        CHECK (n >= 0),
        CHECK (coverage_pct BETWEEN 0 AND 100),
        CHECK (gap_count >= 0),
        CHECK (insufficient_data IN (0, 1)),
        CHECK (code_version <> ''),
        CHECK (mean IS NULL OR mean > 0),
        CHECK (tir_pct   IS NULL OR tir_pct   BETWEEN 0 AND 100),
        CHECK (below_pct IS NULL OR below_pct BETWEEN 0 AND 100),
        CHECK (above_pct IS NULL OR above_pct BETWEEN 0 AND 100),
        CHECK (cv_pct    IS NULL OR cv_pct >= 0),
        CHECK (gmi_pct   IS NULL OR gmi_pct BETWEEN 0 AND 100),
    {_GATE_CHECK_V3}
    )
    """,
    f"""
    INSERT INTO metrics_windows_v3 (
        window_start, window_days, n, coverage_pct, gap_count, mean, tir_pct, below_pct,
        above_pct, cv_pct, gmi_pct, insufficient_data, code_version
    )
    SELECT
        window_start, window_days, n, coverage_pct, gap_count,
        CASE WHEN {_V3_UNSUPPORTED} THEN NULL ELSE mean END,
        CASE WHEN {_V3_UNSUPPORTED} THEN NULL ELSE tir_pct END,
        CASE WHEN {_V3_UNSUPPORTED} THEN NULL ELSE below_pct END,
        CASE WHEN {_V3_UNSUPPORTED} THEN NULL ELSE above_pct END,
        CASE WHEN {_V3_UNSUPPORTED} THEN NULL ELSE cv_pct END,
        CASE WHEN {_V3_UNSUPPORTED} THEN NULL ELSE gmi_pct END,
        CASE WHEN {_V3_UNSUPPORTED} THEN 1 ELSE insufficient_data END,
        code_version
    FROM metrics_windows
    """,
    "DROP TABLE metrics_windows",
    "ALTER TABLE metrics_windows_v3 RENAME TO metrics_windows",
)

MIGRATIONS: tuple[Migration, ...] = (
    Migration(version=1, name="initial mirror schema", statements=MIGRATION_SQL_V1),
    # v2 (M4-T2): the exclusion set became real. ``n`` counts the readings whose values enter
    # the statistics and ``n_excluded`` the ones a warmup window or a compression episode kept
    # out, so a reader can reconcile ``n`` against ``coverage_pct`` (which stays a presence
    # measure). ALTER ... ADD COLUMN cannot carry a NOT NULL without a default; the default 0
    # is the honest value for every row written before the flag rules existed.
    Migration(
        version=2,
        name="metrics_daily: record excluded readings",
        statements=(
            "ALTER TABLE metrics_daily ADD COLUMN n_excluded INTEGER NOT NULL DEFAULT 0 "
            "CHECK (n_excluded >= 0)",
        ),
    ),
    # v3 (M4-T3): both halves of the data gate are DDL. The tables are rebuilt because a
    # CHECK cannot be altered in place; see the block above for the row rewrite and why it
    # cannot fail on legacy data.
    Migration(
        version=3,
        name="metrics: the min_n half of the data gate",
        statements=MIGRATION_SQL_V3,
    ),
)

LATEST_VERSION = MIGRATIONS[-1].version


# --- connection ------------------------------------------------------------------


def _resolve_path(path: str | Path | None) -> str | Path:
    if path is not None:
        return path
    from_env = os.environ.get(ENV_OVERRIDE)
    if from_env:
        return from_env
    return DEFAULT_DB_PATH


def resolve_path(path: str | Path | None = None) -> Path:
    """The mirror's location as a ``Path``: ``path`` wins, else ``$GLUCOSE_DB``, else default.

    The CLI checks this path before it opens it, so a typo in ``--db`` cannot silently create
    a new, empty database and then report a clean sync of nothing.
    """
    resolved = _resolve_path(path)
    return resolved if isinstance(resolved, Path) else Path(resolved)


def connect(path: str | Path | None = None, *, create_parents: bool = True) -> sqlite3.Connection:
    """Open the mirror with the pragmas the invariants depend on.

    ``recursive_triggers`` is the load-bearing one: without it ``INSERT OR REPLACE`` would
    delete the conflicting row *silently* and the append-only triggers would never fire.
    Autocommit is on (``isolation_level=None``) so a migration can control its own
    transaction boundary and a partially applied migration cannot be committed.
    """
    target = _resolve_path(path)
    if isinstance(target, Path):
        if create_parents:
            target.parent.mkdir(parents=True, exist_ok=True)
        target = str(target)
    elif target != ":memory:" and create_parents:
        Path(target).expanduser().parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(target, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA recursive_triggers = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    # A mirror that loses last night's rows is a mirror you cannot recompute from.
    conn.execute("PRAGMA synchronous = FULL")
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    """The applied schema version (``PRAGMA user_version``); 0 for an empty database."""
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _object_names(conn: sqlite3.Connection, kind: str) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = ? ORDER BY name", (kind,)
    ).fetchall()
    return [row[0] for row in rows]


def apply_migrations(conn: sqlite3.Connection) -> tuple[int, ...]:
    """Apply every migration the database has not seen, in order, atomically each one.

    Returns the versions applied by *this* call, so a second call over the same database
    returns ``()`` — the idempotency the nightly ETL relies on.
    """
    current = schema_version(conn)
    if current > LATEST_VERSION:
        raise SchemaError(
            f"database schema version {current} is newer than this code ({LATEST_VERSION}); "
            "upgrade glucoseledger rather than downgrading the database"
        )

    applied: list[int] = []
    for migration in MIGRATIONS:
        if migration.version <= current:
            continue
        if migration.version != current + 1:
            raise SchemaError(
                f"migration chain is broken: at version {current}, next is "
                f"{migration.version} ({migration.name})"
            )
        conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in migration.statements:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version, name) VALUES (?, ?)",
                (migration.version, migration.name),
            )
            conn.execute(f"PRAGMA user_version = {migration.version:d}")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        current = migration.version
        applied.append(migration.version)
    return tuple(applied)


def verify_schema(conn: sqlite3.Connection) -> dict[str, Any]:
    """An inspectable, sorted description of what the database actually contains."""
    tables = _object_names(conn, "table")
    # An empty database has no schema_migrations table, and inspection must describe that
    # rather than raise — require_schema is what turns it into a loud failure.
    migrations: list[dict[str, Any]] = []
    if "schema_migrations" in tables:
        migrations = [
            {"version": row[0], "name": row[1]}
            for row in conn.execute(
                "SELECT version, name FROM schema_migrations ORDER BY version"
            ).fetchall()
        ]
    missing = [name for name in TABLES if name not in tables]
    unknown_migrations = []
    if migrations:
        unknown_migrations = [
            row[0]
            for row in conn.execute(
                "SELECT version FROM schema_migrations WHERE version > ? ORDER BY version",
                (LATEST_VERSION,),
            ).fetchall()
        ]
    return {
        "schema_version": schema_version(conn),
        "latest_version": LATEST_VERSION,
        "tables": tables,
        "views": _object_names(conn, "view"),
        "triggers": _object_names(conn, "trigger"),
        "missing_tables": missing,
        "migrations": migrations,
        "unknown_versions": unknown_migrations,
        "ok": schema_version(conn) == LATEST_VERSION and not missing,
    }


def require_schema(conn: sqlite3.Connection) -> None:
    """Fail loudly unless the database is exactly at the version this code expects."""
    info = verify_schema(conn)
    if info["missing_tables"]:
        missing = ", ".join(str(name) for name in info["missing_tables"])
        raise SchemaError(
            f"database is missing table(s): {missing}; run `make db-init`"
        )
    if not info["ok"]:
        raise SchemaError(
            f"database schema version {info['schema_version']} != {LATEST_VERSION}; "
            "run `make db-init` (or upgrade/downgrade the code to match)"
        )


# --- CLI -------------------------------------------------------------------------


def _counts(conn: sqlite3.Connection) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in TABLES:
        try:
            counts[table] = int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
        except sqlite3.OperationalError:
            counts[table] = -1
    return {name: counts[name] for name in sorted(counts)}


def _emit(payload: dict[str, object]) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def main(argv: Sequence[str] | None = None) -> int:
    """``init`` creates or migrates the mirror; ``info`` prints what is there."""
    parser = argparse.ArgumentParser(
        prog="python -m glucoseledger.store",
        description="Create, migrate and inspect the SQLite mirror.",
    )
    parser.add_argument("command", choices=("init", "info"))
    parser.add_argument("--db", default=None, help=f"database path (default: ${ENV_OVERRIDE} "
                        "or ~/glucose/data/glucose.sqlite)")
    args = parser.parse_args(argv)

    try:
        if args.command == "info":
            path = Path(_resolve_path(args.db))
            if not path.exists():
                raise SchemaError(f"no database at {path}; run `make db-init`")

        conn = connect(args.db)
        try:
            if args.command == "init":
                applied = apply_migrations(conn)
                require_schema(conn)
            else:
                applied = ()
                require_schema(conn)
            payload = {
                "action": args.command,
                "database": str(_resolve_path(args.db)),
                "applied_versions": list(applied),
                "schema": verify_schema(conn),
                "row_counts": _counts(conn),
                "code_version": CODE_VERSION,
            }
        finally:
            conn.close()
    except SchemaError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    if args.command == "info":
        payload.pop("applied_versions")
    _emit(payload)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
