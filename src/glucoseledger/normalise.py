"""M6-T1 — the offline-import normaliser: ``imports_raw`` into the ``entries_raw`` shape.

BUILD_PLAN M6-T1. Lingo/Clarity CSV rows land in ``imports_raw`` (M3-T5) with vendor-local
wall clocks and their own column names. Everything downstream — an import-scoped metrics
view (M6-T2), the daily-cadence report (M6-T3) — speaks the mirror's entry vocabulary. This
module is the one translation between the two, and it is deliberately a *projection*, not a
writer:

* **Nothing is stored.** The normaliser reads ``imports_raw`` and returns rows; it executes
  no SQL that writes, and the module's code cannot name a live table (a test parses its
  string literals, the way the M3-T5 importer test does). The import-only path therefore
  cannot reach ``entries_raw`` or a live metric — not because a caller remembers to keep
  them apart, but because this module has no write path at all.
* **The shape is ``entries_raw``'s own.** Every entry carries the eight columns the mirror
  defines for a Nightscout row — ``_id``, ``sgv``, ``date``, ``dateString``, ``type``,
  ``direction``, ``device``, ``delta`` — with the same meaning and units, plus the tag
  ``source = "import"`` and its provenance (``source_file``, ``row_no``). ``sgv`` is mg/dL as
  exported, never converted; ``date`` is the epoch-ms instant UTC, so it sorts and joins the
  way the live series does.
* **The tag is ``import``, never ``lingo`` or ``clarity``.** Which exporter a file came from
  stays in ``source_file``/``device`` (``import:lingo``, ``import:clarity``); what every row
  *is* is an import. A metric computed over these rows can therefore say what its source is
  without inspecting a column the exporter controls.
* **The ``_id`` is synthetic, deterministic and cannot collide with a Mongo ObjectId.**
  ``import:<source_file>:<row_no>`` (row number zero-padded to six digits). It encodes the
  dedupe key ``imports_raw`` already uses — ``(source_file, row_no)`` — so normalising twice
  gives the same ids, and the colon-prefixed form cannot match a live 24-hex ``_id``.
* **Nothing the export did not say is invented.** The CSV has a timestamp and a value:
  ``direction`` is ``"NOT COMPUTED"`` and ``delta`` is ``NULL`` on every row — a trend across
  a hole would be a fabricated slope. A row whose glucose cell is blank is *not* an entry at
  all: it stays in ``imports_raw`` as NULL, is counted in ``unvalued``, and is neither filled
  nor dropped from the raw table. Gaps stay gaps; no row is written for a missing instant.
* **A wall clock is rendered in ``America/Chicago`` explicitly.** ``dateString`` is built
  from the stored epoch-ms with the zone named (``2026-11-11T00:00:00.000-06:00``), never the
  host default, so an offset is always in the string and a DST change is visible in it.
* **Deterministic.** No clock, no random source, no environment; entries are sorted by
  ``(date, _id)``, output keys are fixed and sorted on serialise, so two runs over the same
  mirror return identical bytes. ``code_version`` is stamped in the CLI payload.

On Clarity: the normaliser already handles ``source = 'clarity'`` rows — the projection is
source-agnostic, and a test feeds it a clarity row. What is *not* here is a Clarity CSV
header: ``importer.SUPPORTED_HEADERS`` still recognises only the verified Lingo shape and
refuses any other header rather than guessing at a file nobody has seen (see
``fixtures/README.md``). Once one real Clarity export exists, its header goes in that table
and these rows arrive without touching this module.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from glucoseledger import store

__all__ = [
    "ENTRY_FIELDS",
    "IMPORT_SOURCE",
    "LOCAL_TZ",
    "LOCAL_TZ_NAME",
    "NormaliseError",
    "NormalisedEntry",
    "NormalisedSeries",
    "entry_id",
    "local_iso",
    "main",
    "normalise",
    "normalise_all",
    "normalise_file",
    "render_text",
]

#: Local rendering, named explicitly (PRD §Closed-World Invariants), never the host default.
LOCAL_TZ_NAME = "America/Chicago"
LOCAL_TZ = ZoneInfo(LOCAL_TZ_NAME)

#: The tag every normalised row carries. The exporter name stays in ``device``/``source_file``.
IMPORT_SOURCE = "import"

#: The columns of a Nightscout ``entries_raw`` row, in the mirror's own order. The normalised
#: entry reproduces all eight with the mirror's meaning; a test pins the tuple against a
#: freshly-migrated database so the two cannot drift apart.
ENTRY_FIELDS = ("_id", "sgv", "date", "dateString", "type", "direction", "device", "delta")

#: What the CSV does not say. ``NOT COMPUTED`` is Nightscout's own word for "no trend arrow",
#: and it matches the fixture's convention for a row with no adjacent sample to compare with.
SGV_TYPE = "sgv"
DIRECTION_NOT_COMPUTED = "NOT COMPUTED"

#: A live ``_id`` is a 24-char lowercase Mongo ObjectId. A normalised id must never look like
#: one; the prefix and colons make a collision impossible and the test states it.
_OBJECT_ID_SHAPE = re.compile(r"[0-9a-f]{24}")

_ROW_SQL = (
    "SELECT source_file, source, row_no, ts_local, tz, ts_utc_ms, glucose_mgdl "
    "FROM imports_raw "
)


class NormaliseError(Exception):
    """Input the normaliser will not translate into the entry shape."""


def entry_id(source_file: str, row_no: int) -> str:
    """The deterministic synthetic ``_id`` of one imported reading.

    Encodes the ``imports_raw`` dedupe key and cannot collide with a live ObjectId.
    """
    return f"{IMPORT_SOURCE}:{source_file}:{row_no:06d}"


def local_iso(ms: int) -> str:
    """Epoch ms → ``America/Chicago`` ISO 8601 with milliseconds and an explicit offset."""
    return datetime.fromtimestamp(ms / 1000, tz=LOCAL_TZ).isoformat(timespec="milliseconds")


def local_text(ms: int) -> str:
    """``YYYY-MM-DD HH:MM`` in ``America/Chicago`` for the terminal view."""
    return datetime.fromtimestamp(ms / 1000, tz=LOCAL_TZ).strftime("%Y-%m-%d %H:%M")


@dataclass(frozen=True)
class NormalisedEntry:
    """One imported reading in the ``entries_raw`` shape, tagged ``source=import``."""

    _id: str
    sgv: int
    date: int
    dateString: str
    type: str
    direction: str
    device: str
    delta: float | None
    source_file: str
    row_no: int

    def as_json(self) -> dict[str, Any]:
        return {
            "_id": self._id,
            "sgv": self.sgv,
            "date": self.date,
            "dateString": self.dateString,
            "type": self.type,
            "direction": self.direction,
            "device": self.device,
            "delta": self.delta,
            "source": IMPORT_SOURCE,
            "source_file": self.source_file,
            "row_no": self.row_no,
        }


@dataclass(frozen=True)
class NormalisedSeries:
    """One imported file projected into entries: valued readings only, blanks counted."""

    source_file: str
    source: str
    rows_read: int
    unvalued: int
    entries: tuple[NormalisedEntry, ...]

    @property
    def readings(self) -> int:
        return len(self.entries)

    @property
    def first_ts_utc_ms(self) -> int | None:
        return self.entries[0].date if self.entries else None

    @property
    def last_ts_utc_ms(self) -> int | None:
        return self.entries[-1].date if self.entries else None

    def as_json(self) -> dict[str, Any]:
        return {
            "source_file": self.source_file,
            "source": self.source,
            "rows_read": self.rows_read,
            "readings": self.readings,
            "unvalued": self.unvalued,
            "first_ts_utc_ms": self.first_ts_utc_ms,
            "last_ts_utc_ms": self.last_ts_utc_ms,
            "entries": [entry.as_json() for entry in self.entries],
        }

    def to_json(self) -> str:
        """Fixed keys, sorted — identical input gives identical bytes."""
        return json.dumps(self.as_json(), indent=2, sort_keys=True)


# --- validation -------------------------------------------------------------------


def _require_text(value: Any, field: str, row_no: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise NormaliseError(f"row {row_no}: {field} must be a non-empty string")
    return value


def _require_positive_int(value: Any, field: str, row_no: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise NormaliseError(
            f"row {row_no}: {field} must be an integer, got {type(value).__name__}"
        )
    if value <= 0:
        raise NormaliseError(f"row {row_no}: {field} must be positive, got {value}")
    return value


def _optional_glucose(value: Any, row_no: int) -> int | None:
    if value is None:
        # A blank cell is a sample the device could not value. It stays NULL in imports_raw
        # and produces no entry: a zero would be a fabricated reading, a fill an invented one.
        return None
    return _require_positive_int(value, "glucose_mgdl", row_no)


# --- normalising ------------------------------------------------------------------


def normalise(rows: Sequence[Mapping[str, Any]]) -> NormalisedSeries:
    """Project ``imports_raw`` rows of one file into the ``entries_raw`` shape.

    Pure: no clock, no database, no filesystem. Rows whose glucose cell is blank are counted
    in ``unvalued`` and produce no entry — neither filled nor zeroed. Every valued row becomes
    one entry with ``source = "import"``, a synthetic ``_id``, ``dateString`` in
    ``America/Chicago``, ``direction = "NOT COMPUTED"`` and ``delta = NULL``.
    """
    if not rows:
        raise NormaliseError("no rows to normalise: an import series needs at least one row")

    source_file = ""
    source = ""
    seen_row_no: set[int] = set()
    entries: list[NormalisedEntry] = []
    unvalued = 0

    for index, raw in enumerate(rows):
        row_no = _require_positive_int(raw["row_no"], "row_no", index + 1)
        row_source_file = _require_text(raw["source_file"], "source_file", row_no)
        row_source = _require_text(raw["source"], "source", row_no)
        if not source_file:
            source_file = row_source_file
        elif row_source_file != source_file:
            raise NormaliseError(
                f"rows name two source files ({source_file!r} and {row_source_file!r}); "
                "one normalised series is one exported file"
            )
        if not source:
            source = row_source
        elif row_source != source:
            raise NormaliseError(
                f"row {row_no}: file {source_file!r} disagrees about its exporter "
                f"({source!r} and {row_source!r})"
            )
        if row_no in seen_row_no:
            raise NormaliseError(f"row number {row_no} appears twice in {source_file!r}")
        seen_row_no.add(row_no)

        ts_utc_ms = _require_positive_int(raw["ts_utc_ms"], "ts_utc_ms", row_no)
        glucose = _optional_glucose(raw["glucose_mgdl"], row_no)
        if glucose is None:
            unvalued += 1
            continue

        entries.append(
            NormalisedEntry(
                _id=entry_id(source_file, row_no),
                sgv=glucose,
                date=ts_utc_ms,
                dateString=local_iso(ts_utc_ms),
                type=SGV_TYPE,
                direction=DIRECTION_NOT_COMPUTED,
                device=f"{IMPORT_SOURCE}:{source}",
                delta=None,
                source_file=source_file,
                row_no=row_no,
            )
        )

    # Chronological, ties broken by _id so the order cannot depend on the file's row order.
    entries.sort(key=lambda entry: (entry.date, entry._id))

    return NormalisedSeries(
        source_file=source_file,
        source=source,
        rows_read=len(rows),
        unvalued=unvalued,
        entries=tuple(entries),
    )


# --- reading the mirror -----------------------------------------------------------


def _rows_for(conn: sqlite3.Connection, source_file: str | None) -> list[sqlite3.Row]:
    if source_file is None:
        return conn.execute(f"{_ROW_SQL}ORDER BY source_file, row_no").fetchall()
    return conn.execute(
        f"{_ROW_SQL}WHERE source_file = ? ORDER BY row_no", (source_file,)
    ).fetchall()


def normalise_file(conn: sqlite3.Connection, source_file: str) -> NormalisedSeries:
    """Normalise one already-imported file. Raises if the mirror has never seen it."""
    store.require_schema(conn)
    if not isinstance(source_file, str) or not source_file.strip():
        raise NormaliseError("source_file must be a non-empty string")
    rows = _rows_for(conn, source_file)
    if not rows:
        raise NormaliseError(
            f"no rows in imports_raw for {source_file!r}; import the CSV first (make import-csv)"
        )
    return normalise(rows)


def normalise_all(conn: sqlite3.Connection) -> tuple[NormalisedSeries, ...]:
    """Every imported file, one series each, ordered by ``source_file``."""
    store.require_schema(conn)
    files = [
        row[0]
        for row in conn.execute("SELECT DISTINCT source_file FROM imports_raw ORDER BY source_file")
    ]
    return tuple(normalise_file(conn, source_file) for source_file in files)


# --- rendering --------------------------------------------------------------------


def render_text(payload: Mapping[str, Any]) -> str:
    """The normalised series for a terminal: counts and spans, no judgement."""
    series = payload["series"]
    lines = [
        f"normalised imports — source={IMPORT_SOURCE} (the mirror's entry shape)",
    ]
    if not series:
        lines.append("no imported files in imports_raw")
        return "\n".join(lines)
    for item in series:
        span = (
            f"{local_text(item['first_ts_utc_ms'])} -> {local_text(item['last_ts_utc_ms'])}"
            if item["first_ts_utc_ms"] is not None
            else "(no valued readings)"
        )
        lines.append(
            f"{item['source_file']} ({item['source']}): {item['readings']} of "
            f"{item['rows_read']} rows as entries, {item['unvalued']} unvalued, {span}"
        )
    return "\n".join(lines)


# --- CLI --------------------------------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m glucoseledger.normalise",
        description="Project imports_raw into the mirror's entry shape, tagged "
        "source=import. Reads only: nothing is written and no live table is touched.",
    )
    parser.add_argument("--db", default=None,
                        help=f"database path (default: ${store.ENV_OVERRIDE} "
                        "or ~/glucose/data/glucose.sqlite)")
    parser.add_argument("--source-file", default=None,
                        help="normalise one imported file (default: every file in imports_raw)")
    parser.add_argument("--format", choices=("json", "text"), default="json",
                        help="json for a machine (default), text for a terminal")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m glucoseledger.normalise --db <mirror> [--source-file NAME]``."""
    args = _parser().parse_args(argv)
    try:
        target = store.resolve_path(args.db)
        if not target.exists():
            raise NormaliseError(f"no database at {target}; run `make db-init`")
        conn = store.connect(target, create_parents=False)
        try:
            if args.source_file is not None:
                series = (normalise_file(conn, args.source_file),)
            else:
                series = normalise_all(conn)
            payload = {
                "action": "normalise",
                "database": str(target),
                "schema_version": store.schema_version(conn),
                "code_version": store.CODE_VERSION,
                "source": IMPORT_SOURCE,
                "series": [item.as_json() for item in series],
            }
        finally:
            conn.close()
    except (NormaliseError, store.SchemaError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    if args.format == "text":
        sys.stdout.write(render_text(payload) + "\n")
    else:
        _emit(payload)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
