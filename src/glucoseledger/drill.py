"""Restore the newest dump into a scratch container and reconcile its counts (M2-T2, PRD F4).

PRD F4: *"Restore is executed once into a scratch container and the entry count reconciled
— an unverified backup is a hope."* This module is that execution, scripted so it can be
repeated, and its verdict is a comparison of three numbers rather than a printout a human
has to believe:

* **manifest** — what the night's dump recorded after it finished (M2-T1);
* **restored** — what ``mongorestore`` actually put into the scratch container;
* **live** — what the production collection holds at drill time.

The three legitimate relationships, each of which is asserted:

1. ``restored > 0``. A restore of nothing proves nothing, however green it looks.
2. ``restored <= manifest``. The manifest is written *after* the dump, so it is an upper
   bound; an archive holding more than that is foreign (a different store, or a file
   swapped in). A shortfall is allowed only inside
   :data:`MANIFEST_TOLERANCE_FRACTION` — the rows a store at one reading per five minutes
   can legitimately have accepted while the dump was streaming — and the exact shortfall is
   printed either way.
3. ``restored <= manifest <= live``. Live is append-only; a live count below the dump is
   data loss, and it is named rather than averaged over.

Isolation is structural, not conventional. The scratch container is started with
``--network none`` (no route to the LAN, so nothing can talk to it and it can talk to
nothing, including the production Mongo) and ``--tmpfs /data/db`` (the restored copy lives
in RAM and dies with the container, so the health data is never written to a second place
on this host). The archive is streamed in over ``docker exec -i`` from the host — no bind
mount, no published port, no credential on a command line. No ``compose`` command is
issued against the production project except the two read-only ones the backup job already
uses (``ps`` and an in-container ``countDocuments``).

Cleanup runs in a ``finally`` and a container that survives it is reported as a failure:
a drill that leaks a running database is not a pass.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from glucoseledger.authprobe import EXIT_FAIL, EXIT_NO_STACK, EXIT_PASS
from glucoseledger.backup import (
    ARCHIVE_NAME,
    DATE_RE,
    MANIFEST_NAME,
    BackupError,
    BackupUnavailable,
    backup_root_for,
    inspect_archive,
)
from glucoseledger.config import ConfigError, load_config
from glucoseledger.stackctl import (
    COUNT_EVAL,
    COUNTABLE_COLLECTIONS,
    DEFAULT_PROJECT,
    Command,
    StackCheckError,
    StackContext,
    context_for,
    count_documents,
    run_command,
    service_states,
)

__all__ = [
    "CONTAINER_PREFIX",
    "DEFAULT_READY_TIMEOUT",
    "MANIFEST_TOLERANCE_FRACTION",
    "RESTORED_DATABASE",
    "DrillError",
    "DrillResult",
    "DrillUnavailable",
    "container_name",
    "count_argv",
    "find_newest_backup",
    "image_argv",
    "main",
    "ping_argv",
    "read_manifest",
    "reconcile",
    "render_result",
    "restore_argv",
    "rm_argv",
    "run_drill",
    "scratch_run_argv",
]

#: Docker object names created by a drill all start here, so `docker ps` tells a human
#: (and a cleanup script) exactly what belongs to this tool and nothing else does.
CONTAINER_PREFIX = "glucose-ledger-drill"

#: ``mongodump --db nightscout`` writes namespaces under this database name; the restore
#: is counted there, inside the scratch container only.
RESTORED_DATABASE = "nightscout"

#: A manifest written after the dump is an upper bound on what the dump holds. Rows a
#: store accepts while the dump streams are legitimately absent from it, so a shortfall of
#: up to 1% (never less than one row) is reported as a delta rather than as corruption.
MANIFEST_TOLERANCE_FRACTION = 0.01

DEFAULT_READY_TIMEOUT = 120.0
READY_POLL_INTERVAL = 1.0

START_TIMEOUT = 180.0
RESTORE_TIMEOUT = 900.0
COUNT_TIMEOUT = 120.0
CLEANUP_TIMEOUT = 60.0

SCRATCH_DATA_DIR = "/data/db"

#: Set when the scratch volume is healthy, so a stray mongo cannot fill the host's RAM
#: with a restored copy of a year of readings.
SCRATCH_TMPFS_OPTS = "rw,size=512m,mode=1777"

PING_EVAL = 'print(db.runCommand({ping: 1}).ok)'

#: ``-d --rm``: detached, and self-removing on exit — a crash cannot leave a database
#: behind that only a manual ``docker rm`` could clear.
SCRATCH_MONGOD = ("mongod", "--bind_ip", "127.0.0.1", "--port", "27017", "--quiet")

StreamIn = Callable[[Sequence[str], float, Path], Command]


class DrillError(Exception):
    """The artifact or the restore exists but must not be trusted."""


class DrillUnavailable(Exception):
    """There is nothing to drill (exit 2): no stack, no dump, no docker."""


@dataclass(frozen=True)
class DrillResult:
    """One drill, reduced to what the report needs. ``problems`` empty exactly when ``ok``."""

    backup_date: str
    backup_root: str
    ok: bool
    problems: tuple[str, ...] = field(default=())
    detail: dict[str, object] = field(default_factory=dict)

    def as_json(self) -> dict[str, object]:
        """Fixed keys, sorted, credential-free, and identical for identical inputs."""
        return {
            "backup_date": self.backup_date,
            "backup_root": self.backup_root,
            "detail": dict(self.detail),
            "ok": self.ok,
            "problems": list(self.problems),
        }


# --- argv builders -----------------------------------------------------------
#
# Every docker invocation this module makes is built here and nowhere else, so a test can
# assert the isolation properties (no port, no mount, no production project) on the argv
# rather than on prose.


def container_name(backup_day: str) -> str:
    """Deterministic, namespaced name: ``glucose-ledger-drill-20261130``."""
    return f"{CONTAINER_PREFIX}-{backup_day.replace('-', '')}"


def scratch_run_argv(name: str, image: str) -> list[str]:
    """Start a scratch ``mongod`` with no network and an in-RAM data directory."""
    return [
        "docker",
        "run",
        "-d",
        "--rm",
        "--name",
        name,
        "--network",
        "none",
        "--tmpfs",
        f"{SCRATCH_DATA_DIR}:{SCRATCH_TMPFS_OPTS}",
        image,
        *SCRATCH_MONGOD,
    ]


def ping_argv(name: str) -> list[str]:
    """Ask the scratch ``mongod`` whether it is accepting commands yet."""
    return ["docker", "exec", name, "mongo", "--quiet", "--eval", PING_EVAL]


def restore_argv(name: str) -> list[str]:
    """``mongorestore`` inside the scratch container, reading the gzip archive from stdin."""
    return [
        "docker",
        "exec",
        "-i",
        name,
        "mongorestore",
        "--gzip",
        "--archive",
        "--drop",
        "--quiet",
    ]


def count_argv(name: str, collection: str) -> list[str]:
    """Count one restored collection; the collection set is closed on purpose."""
    _require_countable(collection)
    return [
        "docker",
        "exec",
        name,
        "mongo",
        "--quiet",
        "--eval",
        COUNT_EVAL.format(database=RESTORED_DATABASE, collection=collection),
    ]


def rm_argv(name: str) -> list[str]:
    """Remove the scratch container; ``-f`` so a hung ``mongod`` cannot block cleanup."""
    return ["docker", "rm", "-f", name]


def image_argv(container: str) -> list[str]:
    """The image the live mongo runs — the drill restores with that same major."""
    return ["docker", "inspect", "--format", "{{.Config.Image}}", container]


def _require_countable(collection: str) -> None:
    if collection not in COUNTABLE_COLLECTIONS:
        raise ValueError(
            f"cannot count {collection!r}; allowed: {', '.join(COUNTABLE_COLLECTIONS)}"
        )


# --- locating and proving the artifact --------------------------------------


def _last_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        if line.strip():
            return line.strip()
    return ""


def _readable_root(root: Path) -> Path:
    """Resolve the backup root; refuse one inside the repo, and refuse to create it."""
    resolved = root.expanduser().resolve()
    repo_root = Path(__file__).resolve().parents[2]
    if resolved == repo_root or repo_root in resolved.parents:
        raise DrillUnavailable(
            f"backup root {resolved} is inside the repository; the checkout holds no health "
            "data and no dump to drill"
        )
    if not resolved.is_dir():
        raise DrillUnavailable(
            f"no backup root at {resolved}; run `make backup` before drilling a restore"
        )
    return resolved


def _dated_dirs(root: Path) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        raise DrillUnavailable(f"cannot list {root}: {exc.strerror}") from None
    for entry in entries:
        if not DATE_RE.match(entry.name):
            continue
        if entry.is_symlink() or not entry.is_dir():
            continue
        found.append((entry.name, entry))
    return found


def find_newest_backup(root: Path) -> tuple[str, Path]:
    """The newest dated directory, which must hold an archive: the newest night is the one
    the PRD's ``[auto]`` invariant is about, so a directory without an archive is a
    failure to name rather than a reason to quietly drill an older dump."""
    dated = _dated_dirs(root)
    if not dated:
        raise DrillUnavailable(
            f"no dated backup directory under {root}; there is nothing to restore"
        )
    day, path = dated[-1]
    archive = path / ARCHIVE_NAME
    if not archive.is_file():
        older = [name for name, _ in dated[:-1] if (root / name / ARCHIVE_NAME).is_file()]
        hint = (
            f" ({len(older)} older dump(s) exist, e.g. {older[-1]})" if older else ""
        )
        raise DrillError(
            f"the newest backup {day} holds no {ARCHIVE_NAME}{hint}; the newest night is "
            "not restorable"
        )
    return day, path


def read_manifest(target: Path) -> dict[str, object]:
    """Parse ``manifest.json``; a missing or malformed manifest is not a drillable dump."""
    path = target / MANIFEST_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DrillError(
            f"{target.name} has no readable {MANIFEST_NAME} ({exc.strerror}); the dump was "
            "never verified"
        ) from None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DrillError(f"{target.name}/{MANIFEST_NAME} is not valid JSON: {exc}") from None
    if not isinstance(parsed, dict):
        raise DrillError(f"{target.name}/{MANIFEST_NAME} is not a JSON object")
    return parsed


def verify_artifact(day: str, target: Path) -> tuple[int, str, dict[str, object]]:
    """Prove the archive is the one the manifest describes; return size, sha and manifest.

    The SHA check is what makes a *restore* a proof of *this* dump: a truncated file, a file
    replaced by an older night's, or bit rot all fail here, before any container starts.
    """
    archive = target / ARCHIVE_NAME
    try:
        size, sha256 = inspect_archive(archive)
    except BackupError as exc:
        raise DrillError(f"{day}: {exc}") from None

    manifest = read_manifest(target)
    recorded = manifest.get("sha256")
    if not isinstance(recorded, str) or recorded.strip().lower() != sha256:
        raise DrillError(
            f"{day}: the archive's sha256 does not match the manifest's — the file on disk "
            "is not the dump that was verified that night"
        )
    recorded_bytes = manifest.get("bytes")
    if not isinstance(recorded_bytes, int) or recorded_bytes != size:
        raise DrillError(
            f"{day}: the archive is {size} bytes but the manifest recorded "
            f"{recorded_bytes!r}; the artifact changed after it was verified"
        )
    recorded_day = manifest.get("backup_date")
    if isinstance(recorded_day, str) and recorded_day != day:
        raise DrillError(
            f"{target.name} holds a manifest for {recorded_day}, not {day}; the directory "
            "and its contents disagree"
        )
    return size, sha256, manifest


# --- reconciliation ----------------------------------------------------------


def reconcile(
    manifest: dict[str, object],
    restored: dict[str, int],
    live: dict[str, int],
) -> tuple[list[str], dict[str, dict[str, int | str]]]:
    """Compare the three counts per collection; return problems and a reportable table.

    Every rule here is an assertion about a number, and every failure names both numbers, so
    a reader can tell "the archive is short" from "the live store lost rows".
    """
    problems: list[str] = []
    table: dict[str, dict[str, int | str]] = {}

    for collection in COUNTABLE_COLLECTIONS:
        restored_n = restored.get(collection)
        live_n = live.get(collection)
        expected = manifest.get(collection)

        if not isinstance(expected, int):
            problems.append(
                f"{collection}: the manifest records no count ({expected!r}); the dump was "
                "never verified, so a restore cannot be reconciled against it"
            )
            continue
        if restored_n is None or live_n is None:
            problems.append(
                f"{collection}: the restore did not produce a readable count "
                f"(restored {restored_n!r}, live {live_n!r})"
            )
            continue

        allowed_shortfall = max(1, math.ceil(expected * MANIFEST_TOLERANCE_FRACTION))
        shortfall = expected - restored_n
        table[collection] = {
            "manifest": expected,
            "restored": restored_n,
            "live": live_n,
            "since_dump": live_n - restored_n,
        }

        if restored_n <= 0:
            problems.append(
                f"{collection}: the restore holds {restored_n} rows; a restore of nothing "
                "proves nothing"
            )
            continue
        if restored_n > expected:
            problems.append(
                f"{collection}: restored {restored_n} rows but the manifest recorded "
                f"{expected} — the archive holds rows this dump did not take"
            )
            continue
        if shortfall > allowed_shortfall:
            problems.append(
                f"{collection}: restored {restored_n} of the {expected} rows the manifest "
                f"recorded (short by {shortfall}, tolerance {allowed_shortfall}) — the "
                "archive does not hold what the dump recorded"
            )
        if live_n < restored_n:
            problems.append(
                f"{collection}: live holds {live_n} rows and the dump holds {restored_n} — "
                "the store has lost rows since the dump"
            )
        elif live_n < expected:
            problems.append(
                f"{collection}: live holds {live_n} rows but the dump recorded {expected} — "
                "rows counted at dump time are gone now"
            )

    return problems, table


# --- the drill ---------------------------------------------------------------


def _mongo_container(context: StackContext, *, runner: Callable[..., Command]) -> dict[str, str]:
    """The running production mongo container, or *no stack* (exit 2)."""
    try:
        states = service_states(context, runner=runner, all_containers=True)
    except StackCheckError as exc:
        raise DrillUnavailable(str(exc)) from None

    for row in states:
        if row["service"] != context.mongo_service:
            continue
        state = (row["state"] or "").lower()
        if state.startswith("running"):
            return row
        raise DrillUnavailable(
            f"the {context.mongo_service} container is {state or 'not running'}; bring the "
            "stack up with `make stack-up` before drilling a restore"
        )
    raise DrillUnavailable(
        f"no {context.mongo_service} container in project {context.project}; there is no "
        "live store to reconcile against"
    )


def _live_image(container: str, *, runner: Callable[..., Command]) -> str:
    result = runner(image_argv(container), 30.0)
    image = _last_line(result.stdout)
    if result.returncode != 0 or not image:
        detail = _last_line(result.stderr) or "no output"
        raise DrillError(
            f"cannot read the image of {container} ({detail}); the drill refuses to guess "
            "which Mongo major to restore with"
        )
    return image


def _wait_for_scratch(
    name: str,
    *,
    runner: Callable[..., Command],
    ready_timeout: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> bool:
    """Poll ``ping`` until the scratch ``mongod`` answers 1 or the deadline passes."""
    deadline = clock() + ready_timeout
    while True:
        result = runner(ping_argv(name), 15.0)
        if result.returncode == 0 and _last_line(result.stdout) == "1":
            return True
        if clock() >= deadline:
            return False
        sleep(READY_POLL_INTERVAL)


def run_with_file_input(
    argv: Sequence[str], timeout: float, in_path: Path
) -> Command:  # pragma: no cover - exercised live
    """Run ``argv`` with ``in_path`` on stdin; binary-safe, so a gzip stream survives.

    The archive is a stream, not a mount: nothing is bound into the container and no copy
    of the health data is written next to the container's own filesystem.
    """
    try:
        handle = in_path.open("rb")
    except OSError as exc:
        raise DrillError(f"cannot read {in_path.name}: {exc.strerror}") from None
    try:
        completed = subprocess.run(
            list(argv),
            stdin=handle,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise DrillUnavailable(f"cannot run {argv[0]}: {exc.strerror}") from None
    except subprocess.TimeoutExpired:
        return Command(tuple(argv), returncode=124, stderr=f"timed out after {timeout:.0f}s")
    finally:
        handle.close()
    return Command(
        tuple(argv),
        completed.returncode,
        completed.stdout.decode("utf-8", "replace"),
        completed.stderr.decode("utf-8", "replace"),
    )


def run_drill(
    context: StackContext,
    *,
    backup_root: str | Path | None = None,
    backup_date: str | None = None,
    runner: Callable[[Sequence[str], float], Command] = run_command,
    stream_in: StreamIn = run_with_file_input,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    ready_timeout: float = DEFAULT_READY_TIMEOUT,
) -> DrillResult:
    """Restore the newest dump into a scratch container, reconcile, clean up, report."""
    start = clock()
    root = _readable_root(backup_root_for(backup_root))
    day = backup_date or "unknown"
    try:
        if backup_date is not None:
            target = root / backup_date
            if not target.is_dir():
                raise DrillUnavailable(f"no backup directory for {backup_date} under {root}")
            if not (target / ARCHIVE_NAME).is_file():
                raise DrillError(f"the backup {backup_date} holds no {ARCHIVE_NAME}")
        else:
            day, target = find_newest_backup(root)
        size, sha256, manifest = verify_artifact(day, target)
        container = _mongo_container(context, runner=runner)
    except DrillUnavailable:
        raise
    except DrillError as exc:
        return DrillResult(day, str(root), False, (str(exc),), {})

    live: dict[str, int] = {}
    problems: list[str] = []
    for collection in COUNTABLE_COLLECTIONS:
        try:
            live[collection] = count_documents(context, collection, runner=runner, timeout=60.0)
        except StackCheckError as exc:
            problems.append(f"live {collection} count unreadable: {exc}")
    if problems:
        return DrillResult(day, str(root), False, tuple(problems), {"bytes": size})

    try:
        image = _live_image(container["name"], runner=runner)
    except DrillError as exc:
        return DrillResult(day, str(root), False, (str(exc),), {})

    name = container_name(day)
    detail: dict[str, object] = {
        "archive": str(target / ARCHIVE_NAME),
        "bytes": size,
        "container": name,
        "image": image,
        "sha256": sha256,
    }

    # A container left by an interrupted earlier drill would make `docker run` fail on the
    # name; removing it is safe precisely because of the fixed prefix.
    runner(rm_argv(name), CLEANUP_TIMEOUT)

    started = runner(scratch_run_argv(name, image), START_TIMEOUT)
    if started.returncode != 0:
        detail["elapsed_s"] = round(clock() - start, 1)
        problems.append(
            "could not start the scratch container: "
            + (_last_line(started.stderr) or _last_line(started.stdout) or "no output")
        )
        return DrillResult(day, str(root), False, tuple(problems), detail)

    restored: dict[str, int] = {}
    cleaned = False
    try:
        if not _wait_for_scratch(
            name,
            runner=runner,
            ready_timeout=ready_timeout,
            clock=clock,
            sleep=sleep,
        ):
            problems.append(
                f"the scratch mongod did not answer ping within {ready_timeout:.0f}s"
            )
        else:
            loaded = stream_in(restore_argv(name), RESTORE_TIMEOUT, target / ARCHIVE_NAME)
            if loaded.returncode != 0:
                problems.append(
                    f"mongorestore failed (exit {loaded.returncode}): "
                    + (_last_line(loaded.stderr) or _last_line(loaded.stdout) or "no output")
                )
            else:
                for collection in COUNTABLE_COLLECTIONS:
                    result = runner(count_argv(name, collection), COUNT_TIMEOUT)
                    text = _last_line(result.stdout)
                    if result.returncode != 0 or not text.isdigit():
                        problems.append(
                            f"restored {collection} count unreadable "
                            f"(exit {result.returncode}, output {text!r})"
                        )
                        continue
                    restored[collection] = int(text)
    finally:
        cleanup = runner(rm_argv(name), CLEANUP_TIMEOUT)
        cleaned = cleanup.returncode == 0

    if not cleaned:
        problems.append(
            f"the scratch container {name} could not be removed; it is still on this host "
            f"and must be cleared with `docker rm -f {name}`"
        )

    if not problems:
        reconcile_problems, table = reconcile(manifest, restored, live)
        problems.extend(reconcile_problems)
    else:
        table = {
            collection: {
                "manifest": manifest.get(collection),
                "restored": restored.get(collection),
                "live": live.get(collection),
            }
            for collection in COUNTABLE_COLLECTIONS
            if isinstance(manifest.get(collection), int)
        }

    detail.update(
        {
            "cleaned_up": cleaned,
            "counts": table,
            "elapsed_s": round(clock() - start, 1),
        }
    )
    return DrillResult(day, str(root), not problems, tuple(problems), detail)


# --- rendering ---------------------------------------------------------------


def _show(value: object) -> str:
    return "unknown" if value is None else str(value)


def render_result(result: DrillResult) -> str:
    """Deterministic text: counts, names and a duration, never a credential."""
    lines = [f"restore drill {result.backup_date} <- {result.backup_root}"]
    detail = result.detail
    if "bytes" in detail:
        lines.append(f"  archive: {ARCHIVE_NAME} — {detail['bytes']} bytes")
    counts = detail.get("counts")
    if isinstance(counts, dict):
        for collection in COUNTABLE_COLLECTIONS:
            row = counts.get(collection)
            if not isinstance(row, dict):
                continue
            since = row.get("since_dump")
            delta = f" ({_show(since)} new since the dump)" if isinstance(since, int) else ""
            lines.append(
                f"  {collection}: manifest {_show(row.get('manifest'))}, "
                f"restored {_show(row.get('restored'))}, live {_show(row.get('live'))}{delta}"
            )
    if "container" in detail:
        state = "removed" if detail.get("cleaned_up") else "STILL PRESENT — cleanup failed"
        lines.append(f"  scratch container: {detail['container']} ({detail.get('image')}), {state}")
    if "elapsed_s" in detail:
        lines.append(f"  elapsed: {detail['elapsed_s']} s")
    lines.append(f"  result: {'PASS' if result.ok else 'FAIL'}")
    lines.extend(f"  FAIL: {problem}" for problem in result.problems)
    return "\n".join(lines)


# --- CLI ---------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """``python -m glucoseledger.drill``: 0 pass, 1 failed, 2 no stack / nothing to drill."""
    parser = argparse.ArgumentParser(
        prog="glucoseledger.drill",
        description=(
            "Restore the newest dump into a scratch container, reconcile its entry and "
            "treatment counts against the live store, and remove the scratch container. "
            "Exit 0 pass, 1 failure, 2 no stack or no dump to restore."
        ),
    )
    parser.add_argument(
        "--backup-root",
        type=Path,
        default=None,
        help="where dated backup directories live (default: $GLUCOSE_BACKUP_ROOT, then "
        "~/backups/glucose)",
    )
    parser.add_argument(
        "--date",
        default=None,
        help="drill a named backup directory, YYYY-MM-DD (default: the newest one)",
    )
    parser.add_argument(
        "--secret-env",
        type=Path,
        default=None,
        help="secrets file to load (default: $GLUCOSE_SECRET_ENV, then ~/glucose/secret.env)",
    )
    parser.add_argument(
        "--compose-file",
        type=Path,
        default=None,
        help="compose file to drive (default: $GLUCOSE_COMPOSE_FILE, then deploy/)",
    )
    parser.add_argument("--project", default=DEFAULT_PROJECT, help="compose project name")
    parser.add_argument(
        "--ready-timeout",
        type=float,
        default=DEFAULT_READY_TIMEOUT,
        help="seconds to wait for the scratch mongod to answer ping",
    )
    parser.add_argument("--json", action="store_true", help="print the JSON payload instead")
    args = parser.parse_args(argv)

    if shutil.which("docker") is None:
        print("drill: NO STACK — docker binary not found on this host", file=sys.stderr)
        return EXIT_NO_STACK

    try:
        config = load_config(args.secret_env)
    except ConfigError as exc:
        print(f"drill: NO STACK — {exc}", file=sys.stderr)
        return EXIT_NO_STACK

    context = context_for(config, compose_file=args.compose_file, project=args.project)
    try:
        result = run_drill(
            context,
            backup_root=args.backup_root,
            backup_date=args.date,
            ready_timeout=args.ready_timeout,
        )
    except (DrillUnavailable, BackupUnavailable) as exc:
        print(f"drill: NO STACK — {exc}", file=sys.stderr)
        return EXIT_NO_STACK

    if args.json:
        print(json.dumps(result.as_json(), indent=2, sort_keys=True))
    else:
        print(render_result(result))
    return EXIT_PASS if result.ok else EXIT_FAIL


if __name__ == "__main__":  # pragma: no cover - exercised through main() in tests
    sys.exit(main())
