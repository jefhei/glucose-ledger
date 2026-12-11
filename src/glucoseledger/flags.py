"""M4-T2 — ``quality_flags``: the readings a day's numbers must not be computed over.

BUILD_PLAN M4-T2, PRD F8 and §Data Contracts. The mirror's derived layer has two halves and
they answer different questions: ``metrics_daily`` says what the series *was*, and this module
says which parts of it must not be read as a measurement. Every rule below is a property of
the stored timestamps and values only — nothing is inferred from the clock, a vendor app or a
human's memory — so two runs over the same mirror flag exactly the same readings.

The four flag rules, each fixed here so a later report cannot quietly redefine one:

``gap``
    Two consecutive live readings more than :data:`metrics.GAP_THRESHOLD_MS` apart. The flag
    attaches to the reading *before* the hole and carries the window in ``detail``
    (``2026-11-11T01:55/08:00``). Nothing is excluded by it: the missing readings do not
    exist, so they are already absent from every denominator. A gap is the measurement.

``warmup``
    The window declared by a ``Sensor Start`` / ``Sensor Change`` treatment, 2 h long
    (:data:`WARMUP_WINDOW_MS` — a fixture parameter, not a vendor constant). Readings inside
    that window carry a biased value and are **excluded** from the statistics. The flag itself
    attaches to the first reading at or after the start, because Stelo reports nothing during
    warmup and a flag needs a row to attach to; its ``detail`` names the declared window. That
    reading must arrive within :data:`WARMUP_GRACE_MS` of the window, otherwise the session did
    not warm up — it went dark — and the day's coverage says so without help. Nothing here
    guesses a longer window from the shape of the curve: the artefact visible after warmup in
    the fixture is not invented into an exclusion.

``compression_suspect``
    A night-time dip that does not look like physiology: a sharp fall, one nadir, and a fast
    return to the level it fell from, with a stable stretch before it. The episode — the
    pre-dip reading through the reading that recovers — is flagged and **excluded**. The
    readings are never deleted: PRD F8 is explicit that a flag annotates.

``sensor_change``
    The seam between two sensor sessions: a start event with readings on both sides. The flag
    attaches to the last reading of the previous session and carries the change instant. It
    excludes nothing — a seam is a discontinuity, not a biased value. The readings either side
    are honest measurements of two different sensors; what is meaningless is a *delta* across
    the seam, and no delta is computed across it here (the fixtures carry none).

What exclusion means, precisely: ``metrics_daily.n`` counts the readings whose values enter the
statistics, ``n_excluded`` counts the ones left out, and ``coverage_pct`` stays a *presence*
measure — a reading that exists is coverage whatever its value. That separation is the whole
point: warmup and compression are value problems, a gap is a presence problem, and conflating
them would let an artefact lower the coverage number or a hole raise it.

Imports are not in this module's world at all: it reads ``v_live_entries``, so a CSV in
``imports_raw`` can neither raise a flag nor suppress one.

Nothing here reads a clock, a random source or the environment. The output is sorted by
(reading time, flag name, entry id), so rebuilding twice produces the same rows and the same
JSON bytes.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from glucoseledger import metrics, store

__all__ = [
    "COMPRESSION_FALL_MGDL",
    "COMPRESSION_FALL_WINDOW_MS",
    "COMPRESSION_RECOVERY_MGDL",
    "COMPRESSION_RECOVERY_WINDOW_MS",
    "COMPRESSION_STABLE_MGDL",
    "COMPRESSION_STABLE_WINDOW_MS",
    "GAP_THRESHOLD_MS",
    "NIGHT_END_HOUR",
    "NIGHT_START_HOUR",
    "SENSOR_EVENT_TYPES",
    "WARMUP_WINDOW_MS",
    "Flag",
    "FlagSet",
    "Point",
    "compute",
    "main",
    "rebuild",
    "render_text",
    "write",
]

#: One definition, shared with ``status`` and ``metrics`` — three readers, one rule.
LOCAL_TZ = metrics.LOCAL_TZ
GAP_THRESHOLD_MS = metrics.GAP_THRESHOLD_MS

#: A sensor's declared warmup window, dated by its own start treatment. The fixture's 2 h is a
#: parameter of the spec, not a claim about Stelo's firmware.
WARMUP_WINDOW_MS = 2 * 60 * 60 * 1000

#: How late the session's first reading may arrive and still be called the warmup boundary. One
#: more window: beyond that the session did not warm up, it went dark, and the day's coverage —
#: not a warmup flag on a reading two days later — is the honest description.
WARMUP_GRACE_MS = WARMUP_WINDOW_MS

#: Treatment types that begin a sensor session. Matched case-insensitively, because Nightscout
#: itself is not consistent about capitalisation.
SENSOR_EVENT_TYPES = ("sensor start", "sensor change")

#: Night is a local-clock property, not a UTC one: 22:00–06:00 America/Chicago.
NIGHT_START_HOUR = 22
NIGHT_END_HOUR = 6

#: A compression dip is a fall of at least 30 mg/dL inside 20 minutes...
COMPRESSION_FALL_WINDOW_MS = 20 * 60 * 1000
COMPRESSION_FALL_MGDL = 30

#: ...a single nadir, and a return to within 10 mg/dL of the pre-dip level inside 30 minutes.
COMPRESSION_RECOVERY_WINDOW_MS = 30 * 60 * 1000
COMPRESSION_RECOVERY_MGDL = 10

#: ...with a stable stretch before it: the reading ~30 minutes earlier is within 15 mg/dL of
#: the pre-dip level. Without a preceding reading that close, the dip is not called isolated —
#: a flag changes a statistic, so it needs evidence rather than a default.
COMPRESSION_STABLE_WINDOW_MS = 30 * 60 * 1000
COMPRESSION_STABLE_MGDL = 15

#: The whole vocabulary lives in the schema (:data:`store.FLAGS`); this module writes a subset.
FLAGS = store.FLAGS


@dataclass(frozen=True)
class Point:
    """One live sensor reading as the flag rules see it: identity, instant, value."""

    entry_id: str
    date: int
    sgv: int


@dataclass(frozen=True)
class Flag:
    """One annotation on one reading. ``detail`` is human text, never a verdict."""

    entry_id: str
    flag: str
    detail: str


@dataclass(frozen=True)
class FlagSet:
    """The flags, and the readings they keep out of the statistics.

    ``excluded`` is not simply "every flagged reading": a warmup flag marks the boundary of a
    window, and the reading it attaches to can sit outside that window. The two sets are
    computed together, from the same rules, so a caller cannot reconstruct one from the other
    and get a different answer.
    """

    flags: tuple[Flag, ...]
    excluded: frozenset[str]

    @property
    def counts(self) -> dict[str, int]:
        """Flags per name, in the schema's vocabulary order (zero included)."""
        return {name: sum(1 for flag in self.flags if flag.flag == name) for name in FLAGS}

    def as_json(self) -> list[dict[str, str]]:
        return [
            {"entry_id": flag.entry_id, "flag": flag.flag, "detail": flag.detail}
            for flag in self.flags
        ]


# --- reading the mirror -------------------------------------------------------------


def _points(conn: sqlite3.Connection) -> list[Point]:
    """The live series, oldest first, ties broken by ``_id`` so the order is not row order."""
    rows = conn.execute(
        "SELECT _id, date, sgv FROM v_live_entries "
        "WHERE type = 'sgv' AND sgv IS NOT NULL ORDER BY date, _id"
    )
    return [Point(str(row[0]), int(row[1]), int(row[2])) for row in rows]


def _sensor_starts(conn: sqlite3.Connection) -> list[int]:
    """Every sensor-session boundary instant, oldest first, de-duplicated.

    A Nightscout client can post ``Sensor Start`` and ``Sensor Change`` for the same event; one
    boundary must not become two warmup windows.
    """
    placeholders = ", ".join("?" for _ in SENSOR_EVENT_TYPES)
    rows = conn.execute(
        f"SELECT DISTINCT date FROM treatments_raw "
        f"WHERE lower(trim(eventType)) IN ({placeholders}) ORDER BY date",
        SENSOR_EVENT_TYPES,
    )
    return [int(row[0]) for row in rows]


# --- formatting ---------------------------------------------------------------------


def _stamp(ms: int) -> str:
    """``2026-11-13T02:45`` in ``America/Chicago``, explicitly — never the host zone."""
    return datetime.fromtimestamp(ms / 1000, tz=LOCAL_TZ).strftime("%Y-%m-%dT%H:%M")


def _window(start_ms: int, end_ms: int) -> str:
    """``2026-11-11T01:55/08:00``: the date once when both ends fall on the same local day."""
    start, end = _stamp(start_ms), _stamp(end_ms)
    if start[:10] == end[:10]:
        return f"{start}/{end[11:]}"
    return f"{start}/{end}"


def _is_night(ms: int) -> bool:
    hour = datetime.fromtimestamp(ms / 1000, tz=LOCAL_TZ).hour
    return hour >= NIGHT_START_HOUR or hour < NIGHT_END_HOUR


# --- the compression rule -----------------------------------------------------------


def _pre_dip_index(points: Sequence[Point], nadir_index: int) -> int | None:
    """The last reading before the nadir that is at least the fall threshold above it.

    Scanned backwards inside the fall window, so the episode starts where the descent starts
    rather than at some arbitrary point earlier in the night.
    """
    nadir = points[nadir_index]
    for index in range(nadir_index - 1, -1, -1):
        if nadir.date - points[index].date > COMPRESSION_FALL_WINDOW_MS:
            break
        if points[index].sgv >= nadir.sgv + COMPRESSION_FALL_MGDL:
            return index
    return None


def _recovery_index(points: Sequence[Point], nadir_index: int, *, target: int) -> int | None:
    """The first reading back at ``target`` inside the recovery window, if the nadir is the bottom.

    The nadir must be the lowest reading in the whole window: a series that keeps falling after
    this reading is a trend, not an artefact, and a trend does not recover to where it started.
    """
    nadir = points[nadir_index]
    end = nadir.date + COMPRESSION_RECOVERY_WINDOW_MS
    window = []
    for index in range(nadir_index + 1, len(points)):
        if points[index].date > end:
            break
        window.append(points[index])
    if not window:
        return None
    if min(point.sgv for point in window) < nadir.sgv:
        return None
    for offset, point in enumerate(window, start=nadir_index + 1):
        if point.sgv >= target:
            return offset
    return None


def _is_isolated(points: Sequence[Point], pre_index: int) -> bool:
    """Is the series flat in the half hour before the fall?

    Compared against the oldest reading inside that window — the ~30-minute-ago value — so a
    slow climb or descent into the dip is visible. No reading that close means no evidence, and
    no evidence means no flag.
    """
    pre = points[pre_index]
    earlier: Point | None = None
    for index in range(pre_index - 1, -1, -1):
        if pre.date - points[index].date > COMPRESSION_STABLE_WINDOW_MS:
            break
        earlier = points[index]
    if earlier is None:
        return False
    return abs(earlier.sgv - pre.sgv) <= COMPRESSION_STABLE_MGDL


def _compression_episodes(points: Sequence[Point]) -> list[tuple[int, int]]:
    """Non-overlapping ``(pre_dip, recovery)`` index pairs, oldest first.

    Episodes are merged rather than allowed to overlap: two dips close together are one
    artefact as far as the statistics are concerned, and a reading cannot carry the same flag
    twice in ``quality_flags`` (the primary key is ``(entry_id, flag)``).
    """
    episodes: list[tuple[int, int]] = []
    last_end = -1
    index = 0
    while index < len(points):
        nadir = points[index]
        if not _is_night(nadir.date):
            index += 1
            continue
        pre = _pre_dip_index(points, index)
        if pre is None:
            index += 1
            continue
        recovery = _recovery_index(
            points, index, target=points[pre].sgv - COMPRESSION_RECOVERY_MGDL
        )
        if recovery is None or not _is_isolated(points, pre):
            index += 1
            continue
        if recovery > last_end:
            episodes.append((max(pre, last_end + 1), recovery))
            last_end = recovery
        index = recovery + 1
    return episodes


# --- computing ----------------------------------------------------------------------


def compute(conn: sqlite3.Connection) -> FlagSet:
    """Every flag the mirror supports, and the readings it keeps out of the statistics.

    Reads; writes nothing. An empty mirror has no flags — there is nothing to annotate.
    """
    store.require_schema(conn)
    points = _points(conn)
    if not points:
        return FlagSet(flags=(), excluded=frozenset())

    dates = [point.date for point in points]
    order = {point.entry_id: point.date for point in points}
    found: list[Flag] = []
    excluded: set[str] = set()

    for earlier, later in zip(points, points[1:], strict=False):
        if later.date - earlier.date > GAP_THRESHOLD_MS:
            found.append(Flag(earlier.entry_id, "gap", _window(earlier.date, later.date)))

    for start in _sensor_starts(conn):
        for point in points:
            if start <= point.date < start + WARMUP_WINDOW_MS:
                excluded.add(point.entry_id)
        after = bisect_left(dates, start)
        before = after - 1
        latest = start + WARMUP_WINDOW_MS + WARMUP_GRACE_MS
        if after < len(points) and points[after].date <= latest:
            found.append(
                Flag(
                    points[after].entry_id,
                    "warmup",
                    _window(start, start + WARMUP_WINDOW_MS),
                )
            )
        if before >= 0 and after < len(points):
            found.append(Flag(points[before].entry_id, "sensor_change", _stamp(start)))

    for pre, recovery in _compression_episodes(points):
        label = _window(points[pre].date, points[recovery].date)
        for point in points[pre : recovery + 1]:
            found.append(Flag(point.entry_id, "compression_suspect", label))
            excluded.add(point.entry_id)

    found.sort(key=lambda flag: (order[flag.entry_id], flag.flag, flag.entry_id))
    # A reading can legitimately be reached by two rules writing the *same* flag (two
    # ``Sensor Start`` events a minute apart, say) but ``quality_flags`` is keyed on
    # ``(entry_id, flag)``. Keep the first in the sorted order, so the choice is deterministic.
    unique: dict[tuple[str, str], Flag] = {}
    for flag in found:
        unique.setdefault((flag.entry_id, flag.flag), flag)
    return FlagSet(flags=tuple(unique.values()), excluded=frozenset(excluded))


def write(conn: sqlite3.Connection, flags: Sequence[Flag]) -> int:
    """Replace ``quality_flags`` with ``flags`` in one transaction; return the row count.

    The table is derived, so this is a DELETE and an INSERT inside one ``BEGIN IMMEDIATE``: a
    crash cannot leave half a rule applied. The raw tables are untouched — that is what makes
    "flags annotate, never delete" true at the storage layer as well as the code.
    """
    store.require_schema(conn)
    if conn.in_transaction:
        raise RuntimeError("a transaction is already open; the writer owns its own boundary")

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM quality_flags")
        conn.executemany(
            "INSERT INTO quality_flags (entry_id, flag, detail) VALUES (?, ?, ?)",
            [(flag.entry_id, flag.flag, flag.detail) for flag in flags],
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return len(flags)


def rebuild(conn: sqlite3.Connection) -> FlagSet:
    """Compute every flag and store it: the derived table, rebuilt from the raw layer."""
    flag_set = compute(conn)
    write(conn, flag_set.flags)
    return flag_set


# --- rendering ----------------------------------------------------------------------


def render_text(flag_set: FlagSet) -> str:
    """The flags as plain text, one line each. Descriptive: what was seen and where."""
    if not flag_set.flags:
        return "quality_flags: nothing flagged in the live series"

    lines = [
        f"quality_flags — {len(flag_set.flags)} flag(s) over {len(flag_set.excluded)} "
        "excluded reading(s)",
    ]
    for flag in flag_set.flags:
        lines.append(f"{flag.flag:<19} {flag.entry_id}  {flag.detail}")
    return "\n".join(lines)


# --- CLI ----------------------------------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m glucoseledger.flags",
        description="Rebuild quality_flags from the mirror's live series and treatments.",
    )
    parser.add_argument(
        "--db", default=None,
        help=f"database path (default: ${store.ENV_OVERRIDE} or ~/glucose/data/glucose.sqlite)",
    )
    parser.add_argument(
        "--write", action="store_true",
        help="store the flags in quality_flags (default: compute and print only)",
    )
    parser.add_argument(
        "--format", choices=("json", "text"), default="json",
        help="json for a machine (default), text for a terminal",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Compute (and optionally store) the quality flags. Exit 0 ok, 2 no usable mirror."""
    args = _parser().parse_args(argv)

    try:
        target = store.resolve_path(args.db)
        if not target.exists():
            raise store.SchemaError(f"no database at {target}; run `make db-init`")
        conn = store.connect(target, create_parents=False)
        try:
            flag_set = rebuild(conn) if args.write else compute(conn)
        finally:
            conn.close()
    except store.SchemaError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    if args.format == "text":
        sys.stdout.write(render_text(flag_set) + "\n")
        return 0

    _emit(
        {
            "action": "flags",
            "database": str(target),
            "code_version": store.CODE_VERSION,
            "written": len(flag_set.flags) if args.write else 0,
            "excluded": len(flag_set.excluded),
            "by_flag": flag_set.counts,
            "flags": flag_set.as_json(),
        }
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
