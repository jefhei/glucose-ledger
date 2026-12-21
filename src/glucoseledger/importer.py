"""M3-T5 — the offline CSV importer: a second series, in its own table, deliberately.

BUILD_PLAN M3-T5, PRD F9 and §Closed-World Invariants (``imports_raw`` is never joined into
a live metric). Lingo hands you one file a day, after the fact, from a different device. That
file is not a late copy of the live series: importing it into ``entries_raw`` — or unioning
the two anywhere downstream — would close holes the phone really had and inflate coverage,
which is the first number the report prints.

So this module writes ``imports_raw`` and only ``imports_raw``. The table has no foreign key
into ``entries_raw``, the schema defines no view that names it, and a test asserts this
module's source never so much as mentions a live table. The importer cannot leak into a live
metric because it has no live table to write to.

What it guarantees, and how:

* **Provenance is the dedupe key.** ``(source_file, row_no)`` is the primary key, so
  re-importing the same export — from any directory, on any host — is a no-op.
  ``source_file`` is the bare file name; a path is refused, because the same export imported
  from two directories must not become two series.
* **A changed file is refused, not merged and not absorbed.** If a name already imported
  arrives with different content for a row it already owns, the import raises
  :class:`ImportConflict` and writes nothing: the first copy of a row wins, exactly as the
  live layer behaves. A later, longer export appends only the rows it adds.
* **A blank cell stays blank.** The vendor occasionally records a sample it cannot value;
  that becomes ``NULL`` in ``glucose_mgdl``, never ``0``, and is counted in ``unvalued``
  rather than hidden. Nothing is interpolated, forward-filled or zero-filled.
* **The wall clock is labelled, and the label is ``America/Chicago``.** The export carries
  local time with no offset, so the importer attaches the zone explicitly — never the system
  default. An ambiguous instant (the repeated hour when DST ends) resolves with ``fold=0``,
  the first occurrence, which is deterministic and documented rather than accidental.
* **One instant per run, supplied by the caller.** ``ingested_at`` is an epoch-ms integer
  with no default; the module never reads a clock, so two runs over the same file with the
  same ``ingested_at`` serialise identically.
* **The whole file lands or none of it does.** Rows go in inside a single
  ``BEGIN IMMEDIATE``. A row the schema refuses raises instead of being skipped —
  ``INSERT OR IGNORE`` swallows a CHECK failure as readily as a duplicate — and the
  transaction rolls back, so a partially imported day cannot exist.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from glucoseledger import store

__all__ = [
    "LOCAL_TZ_NAME",
    "SUPPORTED_HEADERS",
    "TABLE",
    "CsvImportError",
    "ImportConflict",
    "ImportResult",
    "ImportRow",
    "ParsedFile",
    "import_file",
    "import_text",
    "main",
    "parse_csv",
    "read_csv",
    "write_parsed",
]

#: The zone attached to an offset-free wall clock. Explicit, never the system default: PRD
#: §Closed-World Invariants require local rendering in ``America/Chicago`` by name.
LOCAL_TZ_NAME = "America/Chicago"
LOCAL_TZ = ZoneInfo(LOCAL_TZ_NAME)

#: The vendor's own shape: local time with no offset, 5-minute cadence, mg/dL implied.
TS_FORMAT = "%Y-%m-%d %H:%M"

#: Header (lower-cased, stripped) → the ``source`` value it is allowed to claim. Only the Lingo
#: shape is verified against a fixture. Clarity's column set has not been checked against a
#: real export, so it is deliberately absent rather than guessed: the normaliser (M6-T1)
#: already projects stored ``source='clarity'`` rows, and a header goes in here once one exists.
SUPPORTED_HEADERS: dict[tuple[str, ...], str] = {
    ("timestamp", "glucose (mg/dl)"): "lingo",
}

#: The one table this module may write. Named once so a test can pin it.
TABLE = "imports_raw"

#: Field names of the export, in file order, for error messages that quote the file.
EXPECTED_HEADER = ("Timestamp", "Glucose (mg/dL)")

_WHOLE_NUMBER = re.compile(r"[0-9]+")

_INSERT_SQL = (
    f"INSERT OR IGNORE INTO {TABLE} "
    "(source_file, source, row_no, ts_local, tz, ts_utc_ms, glucose_mgdl, ingested_at) "
    "VALUES (:source_file, :source, :row_no, :ts_local, :tz, :ts_utc_ms, :glucose_mgdl, "
    ":ingested_at)"
)

_EXISTING_SQL = (
    "SELECT row_no, source, ts_local, tz, ts_utc_ms, glucose_mgdl "
    f"FROM {TABLE} WHERE source_file = ? ORDER BY row_no"
)


class CsvImportError(Exception):
    """A file that cannot be imported honestly. Nothing from that file is written."""


class ImportConflict(CsvImportError):
    """``source_file`` was already imported with different content. History is not rewritten."""


@dataclass(frozen=True)
class ImportRow:
    """One export sample, resolved to a UTC instant and a value that may be missing."""

    row_no: int
    ts_local: str
    ts_utc_ms: int
    glucose_mgdl: int | None

    @property
    def valued(self) -> bool:
        return self.glucose_mgdl is not None


@dataclass(frozen=True)
class ParsedFile:
    """An export that parsed cleanly, with the provenance it will be stored under."""

    source_file: str
    source: str
    rows: tuple[ImportRow, ...]

    @property
    def unvalued(self) -> int:
        """Samples the file recorded without a value. Counted, never filled in."""
        return sum(1 for row in self.rows if not row.valued)

    @property
    def first_ts_utc_ms(self) -> int | None:
        return min(row.ts_utc_ms for row in self.rows) if self.rows else None

    @property
    def last_ts_utc_ms(self) -> int | None:
        return max(row.ts_utc_ms for row in self.rows) if self.rows else None

    def as_json(self) -> dict[str, Any]:
        return {
            "source_file": self.source_file,
            "source": self.source,
            "rows_read": len(self.rows),
            "unvalued": self.unvalued,
            "first_ts_utc_ms": self.first_ts_utc_ms,
            "last_ts_utc_ms": self.last_ts_utc_ms,
        }


@dataclass(frozen=True)
class ImportResult:
    """What one import did. Counts are of *this* file, not of the table."""

    source_file: str
    source: str
    rows_read: int
    inserted: int
    already_present: int
    unvalued: int
    first_ts_utc_ms: int | None
    last_ts_utc_ms: int | None
    ingested_at: int

    def as_json(self) -> dict[str, Any]:
        return {
            "source_file": self.source_file,
            "source": self.source,
            "rows_read": self.rows_read,
            "inserted": self.inserted,
            "already_present": self.already_present,
            "unvalued": self.unvalued,
            "first_ts_utc_ms": self.first_ts_utc_ms,
            "last_ts_utc_ms": self.last_ts_utc_ms,
            "ingested_at": self.ingested_at,
        }

    def to_json(self) -> str:
        """Fixed keys, sorted — identical input gives identical bytes."""
        return json.dumps(self.as_json(), indent=2, sort_keys=True)


# --- reading ---------------------------------------------------------------------


def read_csv(path: str | Path) -> str:
    """Read an export as text. The encoding is decided, not guessed."""
    target = Path(path)
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise CsvImportError(f"cannot read {target}: {exc.strerror or exc}") from exc
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CsvImportError(
            f"{target.name} is not UTF-8 text ({exc.reason} at byte {exc.start}); "
            "refusing to guess an encoding"
        ) from exc


def _check_source_file(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CsvImportError("source_file must be a non-empty string")
    if value != value.strip():
        raise CsvImportError(f"source_file {value!r} has surrounding whitespace")
    if "/" in value or "\\" in value:
        raise CsvImportError(
            f"source_file {value!r} is a path, not a name; use the bare file name so the "
            "same export imported from two directories stays one series"
        )
    return value


def _check_ingested_at(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CsvImportError(
            "ingested_at must be an integer epoch-ms supplied by the caller, "
            f"got {type(value).__name__}"
        )
    if value <= 0:
        raise CsvImportError(f"ingested_at must be positive, got {value}")
    return value


def _detect_source(header: Sequence[str]) -> str:
    key = tuple(cell.strip().lower() for cell in header)
    source = SUPPORTED_HEADERS.get(key)
    if source is None:
        expected = ", ".join(repr(cell) for cell in EXPECTED_HEADER)
        found = ", ".join(repr(cell) for cell in header) or "(no header)"
        raise CsvImportError(
            f"unrecognised CSV header: {found}; expected {expected} in mg/dL. "
            "A mmol/L export must be converted deliberately, never inferred"
        )
    return source


def _parse_timestamp(cell: str, row_no: int) -> tuple[str, int]:
    text = cell.strip()
    try:
        local = datetime.strptime(text, TS_FORMAT)
    except ValueError:
        raise CsvImportError(
            f"row {row_no}: timestamp {cell!r} is not 'YYYY-MM-DD HH:MM' local wall clock; "
            "an offset-bearing timestamp would double-convert, so it is refused"
        ) from None
    # fold=0: for the hour that repeats when DST ends this is the first (daylight) pass,
    # and for a wall clock that never happened it resolves deterministically. Both are
    # documented behaviour rather than a silent dependence on the host's tzdata.
    stamp = local.replace(tzinfo=LOCAL_TZ, fold=0)
    return text, int(round(stamp.timestamp() * 1000))


def _parse_glucose(cell: str, row_no: int) -> int | None:
    text = cell.strip()
    if text == "":
        # The device recorded a sample it could not value. NULL is the honest answer;
        # a zero would be a fabricated reading and a forward-fill would be an invented one.
        return None
    if not _WHOLE_NUMBER.fullmatch(text):
        raise CsvImportError(
            f"row {row_no}: glucose {text!r} is not a whole number of mg/dL; rounding it "
            "would fabricate a reading"
        )
    value = int(text)
    if value <= 0:
        raise CsvImportError(
            f"row {row_no}: glucose {value} is not a reading; a blank cell is stored as "
            "NULL and never as zero"
        )
    return value


def parse_csv(text: str, *, source_file: str) -> ParsedFile:
    """Parse an export into rows. Pure: no clock, no database, no filesystem."""
    if not isinstance(text, str):
        raise CsvImportError(f"expected CSV text, got {type(text).__name__}")
    source_file = _check_source_file(source_file)
    if text.startswith("\ufeff"):
        text = text[1:]

    reader = csv.reader(io.StringIO(text, newline=""))

    header: list[str] | None = None
    source = ""
    rows: list[ImportRow] = []
    seen: dict[int, int] = {}

    for record in reader:
        cells = [cell.strip() for cell in record]
        if not any(cells):
            # A blank line carries nothing. It is skipped without consuming a row number,
            # so a trailing newline cannot shift the dedupe key.
            continue
        if header is None:
            header = cells
            source = _detect_source(header)
            continue
        row_no = len(rows) + 1
        if len(cells) != len(header):
            raise CsvImportError(
                f"row {row_no}: expected {len(header)} column(s) like the header, "
                f"found {len(cells)}"
            )
        ts_local, ts_utc_ms = _parse_timestamp(cells[0], row_no)
        if ts_utc_ms in seen:
            raise CsvImportError(
                f"rows {seen[ts_utc_ms]} and {row_no} both resolve to {ts_utc_ms} ms; "
                "the file lists the same instant twice, which would double-count the series"
            )
        seen[ts_utc_ms] = row_no
        rows.append(
            ImportRow(
                row_no=row_no,
                ts_local=ts_local,
                ts_utc_ms=ts_utc_ms,
                glucose_mgdl=_parse_glucose(cells[1], row_no),
            )
        )

    if header is None:
        raise CsvImportError(
            "no header row: an empty file cannot say which exporter it came from"
        )

    return ParsedFile(source_file=source_file, source=source, rows=tuple(rows))


# --- writing ---------------------------------------------------------------------


def _params_for(parsed: ParsedFile, ingested_at: int) -> list[dict[str, Any]]:
    return [
        {
            "source_file": parsed.source_file,
            "source": parsed.source,
            "row_no": row.row_no,
            "ts_local": row.ts_local,
            "tz": LOCAL_TZ_NAME,
            "ts_utc_ms": row.ts_utc_ms,
            "glucose_mgdl": row.glucose_mgdl,
            "ingested_at": ingested_at,
        }
        for row in parsed.rows
    ]


def _content(params: Mapping[str, Any]) -> tuple[Any, ...]:
    """Everything about a row except when it was ingested. That is what must not change."""
    return (
        params["source"],
        params["ts_local"],
        params["tz"],
        params["ts_utc_ms"],
        params["glucose_mgdl"],
    )


def _existing(conn: sqlite3.Connection, source_file: str) -> dict[int, tuple[Any, ...]]:
    found: dict[int, tuple[Any, ...]] = {}
    for row in conn.execute(_EXISTING_SQL, (source_file,)).fetchall():
        found[int(row["row_no"])] = (
            row["source"],
            row["ts_local"],
            row["tz"],
            row["ts_utc_ms"],
            row["glucose_mgdl"],
        )
    return found


def write_parsed(
    conn: sqlite3.Connection,
    parsed: ParsedFile,
    *,
    ingested_at: int,
) -> ImportResult:
    """Store one parsed file atomically, or store nothing at all.

    Re-importing is a no-op; re-importing a *different* file under a name already used
    raises :class:`ImportConflict` rather than overwriting the earlier copy.
    """
    ingested_at = _check_ingested_at(ingested_at)
    store.require_schema(conn)
    if conn.in_transaction:
        raise CsvImportError("a transaction is already open; the importer owns its boundary")

    params = _params_for(parsed, ingested_at)
    if not params:
        return ImportResult(
            source_file=parsed.source_file,
            source=parsed.source,
            rows_read=0,
            inserted=0,
            already_present=0,
            unvalued=0,
            first_ts_utc_ms=None,
            last_ts_utc_ms=None,
            ingested_at=ingested_at,
        )

    inserted = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = _existing(conn, parsed.source_file)
        conflicts = [
            row_no
            for row_no, stored in sorted(existing.items())
            if row_no <= len(params) and _content(params[row_no - 1]) != stored
        ]
        if conflicts:
            listed = ", ".join(str(row_no) for row_no in conflicts[:3])
            more = "" if len(conflicts) <= 3 else f" and {len(conflicts) - 3} more"
            raise ImportConflict(
                f"{parsed.source_file}: row(s) {listed}{more} were already imported with "
                "different content; a changed export is a new file — copy it under a "
                "different name rather than rewriting history"
            )

        new_params = [row for row in params if row["row_no"] not in existing]
        already_present = len(params) - len(new_params)
        if new_params:
            changes_before = conn.total_changes
            conn.executemany(_INSERT_SQL, new_params)
            inserted = conn.total_changes - changes_before
            if inserted != len(new_params):
                # OR IGNORE also swallows a CHECK/NOT NULL failure. Counting the rows that
                # actually landed is what turns that silent hole into a loud failure.
                raise CsvImportError(
                    f"{parsed.source_file}: {len(new_params) - inserted} of "
                    f"{len(new_params)} rows were rejected by the schema's constraints and "
                    "would have been dropped"
                )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    return ImportResult(
        source_file=parsed.source_file,
        source=parsed.source,
        rows_read=len(params),
        inserted=inserted,
        already_present=already_present,
        unvalued=parsed.unvalued,
        first_ts_utc_ms=parsed.first_ts_utc_ms,
        last_ts_utc_ms=parsed.last_ts_utc_ms,
        ingested_at=ingested_at,
    )


def import_text(
    conn: sqlite3.Connection,
    text: str,
    *,
    source_file: str,
    ingested_at: int,
) -> ImportResult:
    """Parse and store one export, named by the caller."""
    return write_parsed(conn, parse_csv(text, source_file=source_file), ingested_at=ingested_at)


def import_file(
    conn: sqlite3.Connection,
    path: str | Path,
    *,
    source_file: str | None = None,
    ingested_at: int,
) -> ImportResult:
    """Import a CSV from disk. Provenance defaults to the bare file name."""
    target = Path(path)
    name = source_file if source_file is not None else target.name
    return import_text(conn, read_csv(target), source_file=name, ingested_at=ingested_at)


# --- CLI -------------------------------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m glucoseledger.importer <file.csv> --ingested-at <epoch-ms>``."""
    parser = argparse.ArgumentParser(
        prog="python -m glucoseledger.importer",
        description="Import an offline CSV export into imports_raw. Never touches the live "
        "series, and never invents a value for a blank cell.",
    )
    parser.add_argument("csv", help="path to the export")
    parser.add_argument("--db", default=None, help=f"database path (default: ${store.ENV_OVERRIDE}"
                        " or ~/glucose/data/glucose.sqlite)")
    parser.add_argument("--source-file", default=None,
                        help="provenance name (default: the CSV's base name)")
    parser.add_argument("--ingested-at", type=int, default=None,
                        help="epoch-ms stamp supplied by the caller (required unless --dry-run)")
    parser.add_argument("--dry-run", action="store_true",
                        help="parse and report; write nothing, open no database")
    args = parser.parse_args(argv)

    try:
        target = Path(args.csv)
        source_file = args.source_file if args.source_file is not None else target.name
        parsed = parse_csv(read_csv(target), source_file=source_file)

        if args.dry_run:
            _emit({"action": "import", "dry_run": True, **parsed.as_json(),
                   "code_version": store.CODE_VERSION})
            return 0

        if args.ingested_at is None:
            raise CsvImportError(
                "--ingested-at is required: the importer reads no clock, the caller stamps "
                "the run (use --dry-run to parse without writing)"
            )

        conn = store.connect(args.db)
        try:
            result = write_parsed(conn, parsed, ingested_at=args.ingested_at)
        finally:
            conn.close()
    except (CsvImportError, store.SchemaError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    _emit({"action": "import", "dry_run": False, **result.as_json(),
           "code_version": store.CODE_VERSION})
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
