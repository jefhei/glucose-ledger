"""Write fetched Nightscout rows into the mirror exactly once, and never overwrite one.

BUILD_PLAN M3-T4, PRD §Closed-World Invariants. The client (M3-T3) reads and validates; this
module is the only code that writes the raw layer, and its whole job is the invariant
"raw tables are append-only: a re-run cannot duplicate a row and cannot delete one".

How that is kept, rather than hoped for:

* **The dedupe key is ``_id``, and a replayed row is a no-op.** Rows go in with
  ``INSERT OR IGNORE``; an ``_id`` already in the table is counted as ``already_present`` and
  its stored content is untouched. The first copy of a reading wins — a later pull that
  carries a changed ``sgv`` for the same Mongo document cannot rewrite history, because the
  UPDATE is refused by the schema's trigger as well as by this code.
* **``INSERT OR IGNORE`` is not allowed to swallow a bad row.** SQLite's ``OR IGNORE``
  skips a row for *any* constraint failure, not just the primary key, which would turn a
  schema violation into an invisible hole. So before inserting, the writer reads the ids
  that already exist inside the same ``BEGIN IMMEDIATE`` transaction; after inserting it
  asserts that every genuinely new id landed. A row rejected by a CHECK raises
  :class:`WriteError` and the transaction rolls back — no partial night, no silent drop.
* **One instant per run.** ``fetched_at`` is supplied by the caller (the CLI supplies the
  clock, M3-T6) and stamped on every row of the batch. Nothing here reads a clock, so the
  same rows and the same ``fetched_at`` serialise identically.
* **Both pulls succeed before either is written.** :func:`sync` fetches entries *and*
  treatments first; a parse failure in either leaves the mirror untouched rather than
  half-advanced. Each table then commits atomically on its own.
* **Watermarks come from the mirror, not from a file.** The resume cursor is ``max(_id)``
  in the table being written, so the ETL has no second source of truth to fall out of sync
  with the database it is filling.

Zero rows is a normal answer: an empty page still returns a report with the watermark
unchanged, and writes nothing.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from glucoseledger import store
from glucoseledger.nightscout import NightscoutClient

__all__ = [
    "ID_QUERY_CHUNK",
    "SyncReport",
    "WriteError",
    "WriteResult",
    "sync",
    "watermark",
    "write_entries",
    "write_treatments",
]

#: SQLite's bound-variable ceiling is 32766 on modern builds; 500 keeps the query small.
ID_QUERY_CHUNK = 500

ENTRY_COLUMNS = ("_id", "sgv", "date", "dateString", "type", "direction", "device", "delta")
TREATMENT_COLUMNS = ("_id", "eventType", "created_at", "date", "carbs", "notes", "enteredBy")


class WriteError(Exception):
    """A row could not be stored as given. The transaction is rolled back, nothing lands."""


@dataclass(frozen=True)
class _Target:
    kind: str
    table: str
    columns: tuple[str, ...]

    @property
    def insert_sql(self) -> str:
        names = ", ".join(self.columns)
        placeholders = ", ".join(f":{name}" for name in self.columns)
        return (
            f"INSERT OR IGNORE INTO {self.table} ({names}, fetched_at) "
            f"VALUES ({placeholders}, :fetched_at)"
        )


_TARGETS: dict[str, _Target] = {
    "entries": _Target("entries", "entries_raw", ENTRY_COLUMNS),
    "treatments": _Target("treatments", "treatments_raw", TREATMENT_COLUMNS),
}


@dataclass(frozen=True)
class WriteResult:
    """What one table's write did. Counts are of *this* run, not of the table."""

    kind: str
    fetched: int
    inserted: int
    already_present: int
    watermark_before: str | None
    watermark_after: str | None

    def as_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "fetched": self.fetched,
            "inserted": self.inserted,
            "already_present": self.already_present,
            "watermark_before": self.watermark_before,
            "watermark_after": self.watermark_after,
        }


@dataclass(frozen=True)
class SyncReport:
    """One ETL run: both pulls, both writes, and the instant they were stamped with."""

    fetched_at: int
    entries: WriteResult
    treatments: WriteResult

    @property
    def inserted(self) -> int:
        return self.entries.inserted + self.treatments.inserted

    def as_json(self) -> dict[str, Any]:
        return {
            "fetched_at": self.fetched_at,
            "entries": self.entries.as_json(),
            "treatments": self.treatments.as_json(),
        }

    def to_json(self) -> str:
        """Fixed keys, sorted, no clock — identical input gives identical bytes."""
        return json.dumps(self.as_json(), indent=2, sort_keys=True)


# --- helpers ---------------------------------------------------------------------


def _check_fetched_at(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise WriteError(
            f"fetched_at must be an integer epoch-ms supplied by the caller, "
            f"got {type(value).__name__}"
        )
    if value <= 0:
        raise WriteError(f"fetched_at must be positive, got {value}")
    return value


def _chunks(items: Sequence[str], size: int) -> Iterator[Sequence[str]]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _ids_for(target: _Target, rows: Sequence[Mapping[str, Any]]) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for index, row in enumerate(rows):
        entry_id = row.get("_id")
        if not isinstance(entry_id, str) or not entry_id:
            raise WriteError(f"{target.kind}: row {index} has no usable _id")
        if entry_id in seen:
            # The client already refuses a repeated _id inside a page; reaching here means
            # a caller built the batch by hand, and dropping one copy silently would hide it.
            raise WriteError(f"{target.kind}: _id {entry_id} appears twice in one batch")
        seen.add(entry_id)
        ids.append(entry_id)
    return ids


def _params_for(
    target: _Target, rows: Sequence[Mapping[str, Any]], fetched_at: int
) -> list[dict[str, Any]]:
    params: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        missing = [column for column in target.columns if column not in row]
        if missing:
            raise WriteError(
                f"{target.kind}: row {index} is missing column(s) {', '.join(missing)}"
            )
        params.append(
            {column: row[column] for column in target.columns} | {"fetched_at": fetched_at}
        )
    return params


def _existing_ids(conn: sqlite3.Connection, target: _Target, ids: Sequence[str]) -> set[str]:
    found: set[str] = set()
    for chunk in _chunks(ids, ID_QUERY_CHUNK):
        placeholders = ", ".join("?" for _ in chunk)
        cursor = conn.execute(
            f"SELECT _id FROM {target.table} WHERE _id IN ({placeholders})", tuple(chunk)
        )
        found.update(row[0] for row in cursor.fetchall())
    return found


def watermark(conn: sqlite3.Connection, kind: str = "entries") -> str | None:
    """The highest ``_id`` already mirrored for ``kind``; ``None`` for an empty table.

    Mongo ObjectIds sort monotonically as lower-case hex, which is how they are stored, so
    ``max(_id)`` is the resume cursor the client asks ``find[_id][$gt]`` for.
    """
    target = _TARGETS.get(kind)
    if target is None:
        raise WriteError(f"unknown kind {kind!r}; expected one of {sorted(_TARGETS)}")
    store.require_schema(conn)
    row = conn.execute(f"SELECT max(_id) FROM {target.table}").fetchone()
    return row[0]


def _write(
    conn: sqlite3.Connection,
    target: _Target,
    rows: Sequence[Mapping[str, Any]],
    *,
    fetched_at: int,
) -> WriteResult:
    fetched_at = _check_fetched_at(fetched_at)
    store.require_schema(conn)
    if conn.in_transaction:
        raise WriteError(
            f"{target.kind}: a transaction is already open; the writer owns its own boundary"
        )

    ids = _ids_for(target, rows)
    params = _params_for(target, rows, fetched_at)
    before = watermark(conn, target.kind)

    inserted = 0
    already_present = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = _existing_ids(conn, target, ids)
        already_present = len(existing)
        new_ids = [entry_id for entry_id in ids if entry_id not in existing]
        if new_ids:
            changes_before = conn.total_changes
            conn.executemany(target.insert_sql, params)
            inserted = conn.total_changes - changes_before
            if inserted != len(new_ids):
                # OR IGNORE also swallows a CHECK/NOT NULL failure. An id that was absent
                # before the insert and absent after it is a row the schema refused, and
                # storing the rest would leave exactly the invisible hole this guards.
                raise WriteError(
                    f"{target.kind}: {len(new_ids) - inserted} of {len(new_ids)} new rows "
                    "were rejected by the schema's constraints and would have been dropped"
                )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    return WriteResult(
        kind=target.kind,
        fetched=len(rows),
        inserted=inserted,
        already_present=already_present,
        watermark_before=before,
        watermark_after=watermark(conn, target.kind),
    )


# --- public writes ---------------------------------------------------------------


def write_entries(
    conn: sqlite3.Connection,
    rows: Sequence[Mapping[str, Any]],
    *,
    fetched_at: int,
) -> WriteResult:
    """Mirror validated entry rows. Existing ``_id``s are counted, never rewritten."""
    return _write(conn, _TARGETS["entries"], rows, fetched_at=fetched_at)


def write_treatments(
    conn: sqlite3.Connection,
    rows: Sequence[Mapping[str, Any]],
    *,
    fetched_at: int,
) -> WriteResult:
    """Mirror validated treatment rows, with the same ``_id`` rule."""
    return _write(conn, _TARGETS["treatments"], rows, fetched_at=fetched_at)


def sync(
    conn: sqlite3.Connection,
    client: NightscoutClient,
    *,
    fetched_at: int,
) -> SyncReport:
    """One ETL run: resume both streams from the mirror's watermark, fetch, then write.

    Both fetches complete before either write starts, so a parse failure — or a refused
    token, or a transport that gave up — leaves the mirror exactly as it was. That is the
    "never writes on parse failure" rule held across the pair, not just within a page.
    """
    fetched_at = _check_fetched_at(fetched_at)
    store.require_schema(conn)

    entries = client.fetch_entries(watermark=watermark(conn, "entries"))
    treatments = client.fetch_treatments(watermark=watermark(conn, "treatments"))

    entry_result = write_entries(conn, entries.rows, fetched_at=fetched_at)
    treatment_result = write_treatments(conn, treatments.rows, fetched_at=fetched_at)

    return SyncReport(
        fetched_at=fetched_at,
        entries=entry_result,
        treatments=treatment_result,
    )
