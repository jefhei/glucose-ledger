"""M3-T6 — the operator entry point: ``glucoseledger sync`` and ``glucoseledger status``.

BUILD_PLAN M3-T6. The ETL is deliberately split so that nothing below it owns time: the
client parses, the writer stamps ``fetched_at`` and inserts, and *this* module is the only
place a clock is read — exactly once, in :func:`_stamp`, to stamp one run. ``status`` reads
no clock at all: it describes what is already in the mirror, so two runs over an unchanged
database print byte-identical JSON. That is what makes a "did last night land?" question
answerable from a log line.

``sync``
    Load ``~/glucose/secret.env`` (or ``--secret-env``), open the mirror, resume both streams
    from ``max(_id)``, and print the run report as JSON. Exit 0 = the run completed (zero new
    rows is a normal answer); 1 = the store could not be read or a page did not parse, in
    which case nothing was written; 2 = configuration or schema problem, which is an operator
    error and never a retry target. The token never appears in an error or in the report.

``status``
    Counts, read span, the last watermark per stream, imported files and the gaps in the live
    series. Works offline — no secrets file, no network — so it can be pointed at a copy of
    the database. Every timestamp is printed twice: the raw UTC epoch-ms the mirror stores,
    and that instant rendered in ``America/Chicago`` *explicitly* (the offset is in the
    string), never the host's default zone.

Gaps are computed over the live ``sgv`` series only (``entries_raw``), because that is the
series the metrics are defined on; ``imports_raw`` is listed separately and never enters the
count. A gap is two consecutive readings more than :data:`GAP_THRESHOLD_MS` apart — the
threshold the M4 quality flags will use, stated here because ``status`` must not leave a
reader guessing what it counted. Nothing is filled, interpolated or zero-filled to close a
hole; the hole is the output.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from glucoseledger import ingest, store
from glucoseledger.config import ConfigError, SecretConfig, load_config
from glucoseledger.nightscout import NightscoutClient, NightscoutError

__all__ = [
    "EXPECTED_CADENCE_MINUTES",
    "GAPS_SHOWN",
    "GAP_THRESHOLD_MS",
    "LOCAL_TZ_NAME",
    "find_gaps",
    "main",
    "render_status_text",
    "status_report",
]

#: Local rendering is pinned here. PRD: never the system default zone.
LOCAL_TZ_NAME = "America/Chicago"
LOCAL_TZ = ZoneInfo(LOCAL_TZ_NAME)

#: The sensor's nominal cadence, printed with the gap rule so the numbers can be checked.
EXPECTED_CADENCE_MINUTES = 5

#: A pause longer than this is a gap, not a slow upload. Strictly greater than: a reading
#: exactly 30 minutes after the previous one is late, not missing.
GAP_THRESHOLD_MS = 30 * 60 * 1000

#: A year of data holds many gaps. The summary carries the count and the longest few; the
#: cap keeps ``status`` readable without hiding that there are more.
GAPS_SHOWN = 10

ClientFactory = Callable[[SecretConfig], NightscoutClient]


# --- time and formatting ---------------------------------------------------------


def _stamp(now_ms: int | None) -> int:
    """The single clock read in the pipeline. ``sync`` stamps one run with it.

    ``status`` never calls this. When ``now_ms`` is supplied it is used verbatim, so a test
    or a replay can pin the instant and get identical bytes.
    """
    if now_ms is not None:
        return int(now_ms)
    return int(time.time() * 1000)


def _local_iso(ms: int | None) -> str | None:
    """``YYYY-MM-DDTHH:MM-06:00`` for an epoch-ms instant, or ``None``.

    The offset is part of the string, so the DST-ambiguous hour stays unambiguous.
    """
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=LOCAL_TZ).isoformat(timespec="minutes")


def _local_text(ms: int | None) -> str:
    """``YYYY-MM-DD HH:MM`` for humans; em dash of no instant becomes ``(none)``."""
    if ms is None:
        return "(none)"
    return datetime.fromtimestamp(ms / 1000, tz=LOCAL_TZ).strftime("%Y-%m-%d %H:%M")


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    word = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {word}"


# --- gaps -------------------------------------------------------------------------


def find_gaps(
    conn: sqlite3.Connection, *, threshold_ms: int = GAP_THRESHOLD_MS
) -> list[dict[str, Any]]:
    """Every pause in the live ``sgv`` series longer than ``threshold_ms``.

    Ordered oldest first. Computed from stored timestamps only — no cadence is assumed, so a
    hole is measured between the two readings that bracket it rather than guessed at.
    """
    stamps = [
        int(row[0])
        for row in conn.execute(
            "SELECT date FROM entries_raw "
            "WHERE type = 'sgv' AND sgv IS NOT NULL ORDER BY date, _id"
        )
    ]
    gaps: list[dict[str, Any]] = []
    for earlier, later in zip(stamps, stamps[1:], strict=False):
        interval = later - earlier
        if interval <= threshold_ms:
            continue
        gaps.append(
            {
                "after_utc_ms": earlier,
                "after_local": _local_iso(earlier),
                "resume_utc_ms": later,
                "resume_local": _local_iso(later),
                "minutes": interval / 60_000.0,
            }
        )
    return gaps


def _gap_summary(gaps: Sequence[dict[str, Any]], *, threshold_ms: int) -> dict[str, Any]:
    ranked = sorted(gaps, key=lambda gap: (-gap["minutes"], gap["after_utc_ms"]))
    shown = ranked[:GAPS_SHOWN]
    return {
        "threshold_min": threshold_ms // 60_000,
        "expected_cadence_min": EXPECTED_CADENCE_MINUTES,
        "count": len(gaps),
        "total_minutes": float(round(sum(gap["minutes"] for gap in gaps), 1)),
        "longest_minutes": ranked[0]["minutes"] if ranked else 0.0,
        "shown": len(shown),
        "truncated": len(ranked) > len(shown),
        "items": list(shown),
    }


# --- status -----------------------------------------------------------------------


def _row(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row:
    return conn.execute(sql, params).fetchone()


def status_report(conn: sqlite3.Connection, *, database: str) -> dict[str, Any]:
    """A fixed-key, clock-free description of the mirror. Sorted on output."""
    store.require_schema(conn)

    entry_rows = _row(conn, "SELECT count(*) AS n FROM entries_raw")
    series = _row(
        conn,
        "SELECT count(*) AS n, min(date) AS first, max(date) AS last "
        "FROM entries_raw WHERE type = 'sgv' AND sgv IS NOT NULL",
    )
    entry_fetch = _row(conn, "SELECT max(fetched_at) AS n FROM entries_raw")

    treatment_rows = _row(conn, "SELECT count(*) AS n FROM treatments_raw")
    treatment_span = _row(
        conn, "SELECT min(date) AS first, max(date) AS last FROM treatments_raw"
    )
    treatment_fetch = _row(conn, "SELECT max(fetched_at) AS n FROM treatments_raw")

    import_rows = _row(conn, "SELECT count(*) AS n FROM imports_raw")
    files = [
        {
            "source_file": row["source_file"],
            "source": row["source"],
            "rows": int(row["n"]),
            "first_utc_ms": row["first"],
            "first_local": _local_iso(row["first"]),
            "last_utc_ms": row["last"],
            "last_local": _local_iso(row["last"]),
            "last_ingested_at": row["ingested"],
            "last_ingested_local": _local_iso(row["ingested"]),
        }
        for row in conn.execute(
            "SELECT source_file, source, count(*) AS n, min(ts_utc_ms) AS first, "
            "max(ts_utc_ms) AS last, max(ingested_at) AS ingested "
            "FROM imports_raw GROUP BY source_file, source ORDER BY source_file, source"
        )
    ]

    flag_rows = _row(conn, "SELECT count(*) AS n FROM quality_flags")
    by_flag = {
        row["flag"]: int(row["n"])
        for row in conn.execute(
            "SELECT flag, count(*) AS n FROM quality_flags GROUP BY flag ORDER BY flag"
        )
    }

    gaps = find_gaps(conn)

    return {
        "action": "status",
        "database": database,
        "code_version": store.CODE_VERSION,
        "schema_version": store.schema_version(conn),
        "local_timezone": LOCAL_TZ_NAME,
        "entries": {
            "rows": int(entry_rows["n"]),
            "readings": int(series["n"]),
            "first_reading_utc_ms": series["first"],
            "first_reading_local": _local_iso(series["first"]),
            "last_reading_utc_ms": series["last"],
            "last_reading_local": _local_iso(series["last"]),
            "last_watermark": ingest.watermark(conn, "entries"),
            "last_fetched_at": entry_fetch["n"],
            "last_fetched_local": _local_iso(entry_fetch["n"]),
        },
        "treatments": {
            "rows": int(treatment_rows["n"]),
            "first_event_utc_ms": treatment_span["first"],
            "first_event_local": _local_iso(treatment_span["first"]),
            "last_event_utc_ms": treatment_span["last"],
            "last_event_local": _local_iso(treatment_span["last"]),
            "last_watermark": ingest.watermark(conn, "treatments"),
            "last_fetched_at": treatment_fetch["n"],
            "last_fetched_local": _local_iso(treatment_fetch["n"]),
        },
        "imports": {"rows": int(import_rows["n"]), "files": files},
        "quality_flags": {"rows": int(flag_rows["n"]), "by_flag": by_flag},
        "gaps": _gap_summary(gaps, threshold_ms=GAP_THRESHOLD_MS),
    }


def render_status_text(payload: dict[str, Any]) -> str:
    """The same payload as short plain text, for a person reading a terminal.

    Descriptive only: counts, spans, watermarks and holes. Nothing here rates a reading.
    """
    entries = payload["entries"]
    treatments = payload["treatments"]
    imports = payload["imports"]
    gaps = payload["gaps"]

    lines = [
        f"GlucoseLedger status — {payload['database']}",
        f"schema {payload['schema_version']} · code {payload['code_version']} · "
        f"times {payload['local_timezone']}",
        "",
    ]
    entries_line = f"entries_raw: {_plural(entries['rows'], 'row')}"
    if entries["rows"]:
        entries_line += f" ({_plural(entries['readings'], 'reading')})"
    lines.append(entries_line)
    if entries["readings"]:
        lines.append(
            f"  {_local_text(entries['first_reading_utc_ms'])} -> "
            f"{_local_text(entries['last_reading_utc_ms'])}"
        )
        lines.append(
            f"  last watermark {entries['last_watermark']} · "
            f"last fetch {_local_text(entries['last_fetched_at'])}"
        )
    else:
        lines.append("  no readings yet")

    treatments_line = f"treatments_raw: {_plural(treatments['rows'], 'row')}"
    if treatments["rows"]:
        treatments_line += f" ({_plural(treatments['rows'], 'event')})"
    lines.append(treatments_line)
    if treatments["rows"]:
        lines.append(
            f"  {_local_text(treatments['first_event_utc_ms'])} -> "
            f"{_local_text(treatments['last_event_utc_ms'])} · "
            f"last watermark {treatments['last_watermark']}"
        )

    lines.append(
        f"imports_raw: {_plural(imports['rows'], 'row')} from "
        f"{_plural(len(imports['files']), 'file')}"
    )
    for file in imports["files"]:
        lines.append(
            f"  {file['source_file']} ({file['source']}): {file['rows']} rows, "
            f"{_local_text(file['first_utc_ms'])} -> {_local_text(file['last_utc_ms'])}"
        )

    lines.append(f"quality_flags: {_plural(payload['quality_flags']['rows'], 'row')}")

    headline = f"gaps over {gaps['threshold_min']} min: {gaps['count']}"
    if gaps["count"]:
        headline += (
            f" · {gaps['total_minutes']:g} min total · longest {gaps['longest_minutes']:g} min"
        )
    lines.append(headline)
    for gap in gaps["items"]:
        lines.append(
            f"  {_local_text(gap['after_utc_ms'])} -> {_local_text(gap['resume_utc_ms'])} "
            f"({gap['minutes']:g} min)"
        )
    if gaps["truncated"]:
        lines.append(f"  (showing the {gaps['shown']} longest of {gaps['count']})")

    return "\n".join(lines)


# --- commands ---------------------------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _resolve_existing(path: str | Path | None) -> Path:
    """The mirror's path, refused if nothing is there — status must not create a database."""
    target = store.resolve_path(path)
    if not target.exists():
        raise store.SchemaError(f"no database at {target}; run `make db-init`")
    return target


def _sync(args: argparse.Namespace, *, factory: ClientFactory | None) -> int:
    stamp = _stamp(args.now_ms)
    if stamp <= 0:
        sys.stderr.write(f"error: --now-ms must be a positive epoch-ms value, got {stamp}\n")
        return 2

    try:
        config = load_config(args.secret_env)
        target = _resolve_existing(args.db)
        conn = store.connect(target, create_parents=False)
        try:
            store.require_schema(conn)
            build = factory or NightscoutClient
            report = ingest.sync(conn, build(config), fetched_at=stamp)
        finally:
            conn.close()
    except (ConfigError, store.SchemaError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2
    except ingest.WriteError as exc:
        sys.stderr.write(f"sync failed: the mirror refused a row: {exc}\n")
        return 1
    except NightscoutError as exc:
        sys.stderr.write(f"sync failed: {exc}\n")
        return 1

    _emit(
        {
            "action": "sync",
            "database": str(target),
            "code_version": store.CODE_VERSION,
            **report.as_json(),
        }
    )
    return 0


def _status(args: argparse.Namespace) -> int:
    try:
        target = _resolve_existing(args.db)
        conn = store.connect(target, create_parents=False)
        try:
            payload = status_report(conn, database=str(target))
        finally:
            conn.close()
    except store.SchemaError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    if args.format == "text":
        sys.stdout.write(render_status_text(payload) + "\n")
    else:
        _emit(payload)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="glucoseledger",
        description="Nightscout mirror: pull the live series, and report what is in it.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sync_parser = sub.add_parser(
        "sync", help="pull new entries and treatments since the mirror's watermark"
    )
    sync_parser.add_argument(
        "--db", default=None,
        help=f"database path (default: ${store.ENV_OVERRIDE} or ~/glucose/data/glucose.sqlite)",
    )
    sync_parser.add_argument(
        "--secret-env", default=None,
        help="secrets file (default: $GLUCOSE_SECRET_ENV or ~/glucose/secret.env)",
    )
    sync_parser.add_argument(
        "--now-ms", type=int, default=None,
        help="epoch-ms to stamp the run with (default: the clock at start; tests pin it)",
    )

    status_parser = sub.add_parser(
        "status", help="counts, last watermark, imported files and gaps — reads no network"
    )
    status_parser.add_argument("--db", default=None, help="database path (see `sync --help`)")
    status_parser.add_argument(
        "--format", choices=("json", "text"), default="json",
        help="json for a machine (default), text for a terminal",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    client_factory: ClientFactory | None = None,
) -> int:
    """Dispatch one subcommand. Returns the process exit code; never raises on operator error.

    ``--now-ms`` (not a keyword) is the only way to pin the run's stamp, so a cron line, a
    replay and a test all go through the same argument the operator sees.
    """
    args = _parser().parse_args(argv)
    if args.command == "sync":
        return _sync(args, factory=client_factory)
    return _status(args)


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
