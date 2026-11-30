"""Nightly Mongo dump with a 14-directory rotation (BUILD_PLAN M2-T1, PRD F4).

What this exists to make true, in the PRD's words: *a backup artifact exists for
yesterday, is non-empty, and its entry count reconciles with the live collection.* An
unverified backup is a hope, so every run does three things and reports all three:

1. **dump** — ``mongodump --db nightscout --gzip --archive`` executed *inside* the mongo
   container. No published port, no client binary on the host, no extra credential: the
   dump never leaves the compose network as a stream.
2. **prove the artifact** — a zero-byte file, or one that is not gzip, is a failure and
   is never renamed into place. This is the case worth having: a ``mongodump`` that wrote
   ``command not found`` into the archive and still returned 0 in a wrapper produces a
   non-empty file that restores nothing.
3. **record what it holds** — ``manifest.json`` with the entry and treatment counts as
   they stood when the dump finished, plus the archive's size and SHA-256. M2-T2's restore
   drill reconciles those numbers; without them it has nothing to compare a restored
   count against.

Rotation is by **count, not by age**: the newest 14 dated directories are kept. A week of
missed runs must not delete the only good dump, which is exactly what an age-based prune
does once the runs stop arriving. Only entries named ``YYYY-MM-DD`` that are real
directories are ever considered; a hand-made ``manual-keep/`` or a symlink is left alone.

The archive is written ``0600`` and the root ``0700`` — this is a continuous health
signal, not a log file. The root is refused if it resolves inside the repository, because
the repo holds no data and ``git add -A`` should never be able to see this.

Exit codes match the rest of the tool: ``0`` pass, ``1`` the backup or its verification
failed, ``2`` no stack, no secrets file, or no usable backup root.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from glucoseledger.authprobe import EXIT_FAIL, EXIT_NO_STACK, EXIT_PASS
from glucoseledger.config import ConfigError, load_config
from glucoseledger.stackctl import (
    DEFAULT_PROJECT,
    Command,
    StackCheckError,
    StackContext,
    compose_argv,
    context_for,
    count_documents,
    run_command,
    service_states,
)

__all__ = [
    "ARCHIVE_NAME",
    "DEFAULT_BACKUP_ROOT",
    "DEFAULT_RETENTION",
    "LOCAL_TZ",
    "MANIFEST_NAME",
    "BackupError",
    "BackupResult",
    "BackupUnavailable",
    "backup_root_for",
    "inspect_archive",
    "main",
    "render_result",
    "rotate",
    "run_backup",
]

#: ``~/backups/glucose/<YYYY-MM-DD>/`` — outside the repo, next to the SQLite mirror.
DEFAULT_BACKUP_ROOT = Path.home() / "backups" / "glucose"

#: PRD F4: keep 14 days. Count-based, so a gap in the runs cannot age the good ones out.
DEFAULT_RETENTION = 14

ARCHIVE_NAME = "nightscout.archive.gz"
MANIFEST_NAME = "manifest.json"
PARTIAL_PREFIX = ".partial-"

#: The directory name is the whole rotation key, so it is matched strictly.
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: A gzip stream starts with these two bytes. Anything else in the "archive" is an error
#: message from a tool that did not dump anything.
GZIP_MAGIC = b"\x1f\x8b"

#: PRD Closed-World Invariants: local rendering names its zone, never the host default.
LOCAL_TZ = "America/Chicago"

#: A dump of a year of data is tens of MB; an hour is generous and still bounded.
DUMP_TIMEOUT = 3600.0
COUNT_TIMEOUT = 60.0

#: The two collections a restore drill reconciles. Fixed, never caller-supplied.
DUMPED_COLLECTIONS = ("entries", "treatments")

MONGO_IMAGE_SHELL = "mongodump --db {} --gzip --archive --quiet"

StreamRunner = Callable[[Sequence[str], float, Path], Command]


class BackupError(Exception):
    """The artifact exists but must not be trusted."""


class BackupUnavailable(Exception):
    """There is nothing to dump, or nowhere safe to put it (exit 2)."""


@dataclass(frozen=True)
class BackupResult:
    """One run, reduced to what the report needs. ``problems`` empty exactly when ``ok``."""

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


def backup_root_for(explicit: str | Path | None = None) -> Path:
    """``--backup-root``, then ``$GLUCOSE_BACKUP_ROOT``, then ``~/backups/glucose``."""
    if explicit is not None:
        return Path(explicit).expanduser()
    from_env = os.environ.get("GLUCOSE_BACKUP_ROOT")
    if from_env:
        return Path(from_env).expanduser()
    return DEFAULT_BACKUP_ROOT


def run_to_file(argv: Sequence[str], timeout: float, out_path: Path) -> Command:
    """Run ``argv`` with stdout redirected to ``out_path``; binary safe.

    ``run_command`` in :mod:`glucoseledger.stackctl` decodes text, which would corrupt a
    gzip stream. Everything else about the contract is identical: non-zero exits are
    returned rather than raised.
    """
    try:
        handle = os.fdopen(os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb")
    except OSError as exc:
        raise BackupUnavailable(f"cannot write {out_path}: {exc.strerror}") from None

    try:
        completed = subprocess.run(
            list(argv),
            stdout=handle,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise BackupUnavailable(f"cannot run {argv[0]}: {exc.strerror}") from None
    except subprocess.TimeoutExpired:
        return Command(tuple(argv), returncode=124, stderr=f"timed out after {timeout:.0f}s")
    finally:
        handle.close()
    stderr = completed.stderr.decode("utf-8", "replace")
    return Command(tuple(argv), completed.returncode, "", stderr)


def _last_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        if line.strip():
            return line.strip()
    return ""


def inspect_archive(path: Path) -> tuple[int, str]:
    """Size and SHA-256 of the artifact; raises :class:`BackupError` if it is not a gzip."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise BackupError(f"archive {path.name} is unreadable ({exc.strerror})") from None

    if size == 0:
        raise BackupError(
            "mongodump produced an empty archive (0 bytes); a zero-byte file restores nothing"
        )

    with path.open("rb") as handle:
        head = handle.read(2)
        if head != GZIP_MAGIC:
            raise BackupError(
                "the archive is not gzip (first bytes "
                f"{head.hex() or 'none'}); mongodump likely wrote an error message into "
                "the file — the artifact must not be trusted"
            )
        digest = hashlib.sha256()
        digest.update(head)
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return size, digest.hexdigest()


def rotate(root: Path, retention: int, *, keep: str) -> list[str]:
    """Delete all but the newest ``retention`` dated directories; return what went.

    ``keep`` is today's directory name and is never a candidate. Anything that is not a
    real directory named ``YYYY-MM-DD`` is ignored — never renamed, never removed.
    """
    if retention < 1:
        raise BackupUnavailable(f"retention must be at least 1 day, got {retention}")

    dated: list[str] = []
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        raise BackupUnavailable(f"cannot list {root}: {exc.strerror}") from None

    for entry in entries:
        if entry.name == keep or not DATE_RE.match(entry.name):
            continue
        if entry.is_symlink() or not entry.is_dir():
            continue
        dated.append(entry.name)

    # Keep the newest names (the name is the date) plus the one just written.
    keepers = set(dated[-(retention - 1) :]) if retention > 1 else set()
    keepers.add(keep)

    pruned: list[str] = []
    for name in dated:
        if name in keepers:
            continue
        try:
            shutil.rmtree(root / name)
        except OSError as exc:
            raise BackupError(f"could not prune {name}: {exc.strerror}") from None
        pruned.append(name)
    return pruned


def _require_usable_root(root: Path) -> Path:
    """Create the root ``0700`` and refuse one inside the repo or at ``$HOME``."""
    resolved = root.expanduser().resolve()
    repo_root = Path(__file__).resolve().parents[2]
    if resolved == repo_root or repo_root in resolved.parents:
        raise BackupUnavailable(
            f"backup root {resolved} is inside the repository; health data never lands "
            "in a git checkout"
        )
    if resolved in (Path("/"), Path.home().resolve(), Path.home()):
        raise BackupUnavailable(
            f"backup root {resolved} is too broad; the rotation would consider dated "
            "directories it does not own"
        )

    try:
        resolved.mkdir(parents=True, exist_ok=True, mode=0o700)
        resolved.chmod(0o700)
    except OSError as exc:
        raise BackupUnavailable(f"cannot create {resolved}: {exc.strerror}") from None
    if not resolved.is_dir():
        raise BackupUnavailable(f"{resolved} is not a directory")
    return resolved


def _mongo_running(context: StackContext, *, runner: Callable[..., Command]) -> None:
    """Fail as *no stack* (exit 2) rather than as a broken backup when nothing is running."""
    try:
        states = service_states(context, runner=runner, all_containers=True)
    except StackCheckError as exc:
        raise BackupUnavailable(str(exc)) from None

    for row in states:
        if row["service"] != context.mongo_service:
            continue
        state = (row["state"] or "").lower()
        if state.startswith("running"):
            return
        raise BackupUnavailable(
            f"the {context.mongo_service} container is {state or 'not running'}; bring the "
            "stack up with `make stack-up` before backing it up"
        )
    raise BackupUnavailable(
        f"no {context.mongo_service} container in project {context.project}; nothing to dump"
    )


def run_backup(
    context: StackContext,
    *,
    backup_root: str | Path | None = None,
    retention: int = DEFAULT_RETENTION,
    backup_date: str | None = None,
    created_utc: str | None = None,
    runner: Callable[[Sequence[str], float], Command] = run_command,
    stream: StreamRunner = run_to_file,
) -> BackupResult:
    """Dump the store, verify the artifact, write the manifest, rotate, report."""
    root = _require_usable_root(backup_root_for(backup_root))

    day = backup_date or datetime.now(ZoneInfo(LOCAL_TZ)).date().isoformat()
    try:
        date.fromisoformat(day)
    except ValueError:
        raise BackupUnavailable(f"--date must be YYYY-MM-DD, got {day!r}") from None

    stamp = created_utc or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    _mongo_running(context, runner=runner)

    target = root / day
    try:
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
        target.chmod(0o700)
    except OSError as exc:
        raise BackupUnavailable(f"cannot create {target}: {exc.strerror}") from None

    archive = target / ARCHIVE_NAME
    partial = target / f"{PARTIAL_PREFIX}{ARCHIVE_NAME}"

    dump_argv = compose_argv(
        context,
        "exec",
        "-T",
        context.mongo_service,
        "sh",
        "-c",
        MONGO_IMAGE_SHELL.format(context.database),
    )

    problems: list[str] = []
    size = 0
    sha256 = ""
    dumped = stream(dump_argv, DUMP_TIMEOUT, partial)
    if dumped.returncode != 0:
        detail = _last_line(dumped.stderr) or _last_line(dumped.stdout) or "no output"
        problems.append(f"mongodump failed (exit {dumped.returncode}): {detail}")
    else:
        try:
            size, sha256 = inspect_archive(partial)
        except BackupError as exc:
            problems.append(str(exc))

    if problems:
        # A half-written file must never sit where a restore drill would look for it.
        partial.unlink(missing_ok=True)
        return BackupResult(day, str(root), False, tuple(problems), {"kept": _kept_count(root)})

    counts: dict[str, int] = {}
    try:
        counts = {
            name: count_documents(context, name, runner=runner, timeout=COUNT_TIMEOUT)
            for name in DUMPED_COLLECTIONS
        }
    except (StackCheckError, ValueError) as exc:
        problems.append(
            f"the dump landed but its counts could not be read, so the artifact is "
            f"unverified: {exc}"
        )

    entries = counts.get("entries")
    treatments = counts.get("treatments")

    try:
        os.replace(partial, archive)
    except OSError as exc:
        partial.unlink(missing_ok=True)
        problems.append(f"cannot move the dump into place: {exc.strerror}")
        return BackupResult(day, str(root), False, tuple(problems), {"kept": _kept_count(root)})
    archive.chmod(0o600)

    manifest = {
        "archive": ARCHIVE_NAME,
        "backup_date": day,
        "bytes": size,
        "created_utc": stamp,
        "database": context.database,
        "entries": entries,
        "sha256": sha256,
        "treatments": treatments,
        "tool": "glucoseledger.backup",
    }
    manifest_text = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    try:
        _write_atomic(target / MANIFEST_NAME, manifest_text)
    except OSError as exc:
        problems.append(f"archive written but {MANIFEST_NAME} is not: {exc.strerror}")

    pruned: list[str] = []
    if problems:
        # Do not rotate on a run whose artifact could not be described; a failed night
        # must not also consume a good one.
        kept = _kept_count(root)
    else:
        try:
            pruned = rotate(root, retention, keep=day)
        except (BackupError, BackupUnavailable) as exc:
            problems.append(str(exc))
        kept = _kept_count(root)

    return BackupResult(
        day,
        str(root),
        not problems,
        tuple(problems),
        {
            "archive": str(archive),
            "bytes": size,
            "entries": entries,
            "kept": kept,
            "pruned": pruned,
            "retention": retention,
            "sha256": sha256,
            "treatments": treatments,
        },
    )


def _write_atomic(path: Path, text: str) -> None:
    temp = path.with_name(f"{PARTIAL_PREFIX}{path.name}")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(temp, path)


def _kept_count(root: Path) -> int:
    try:
        return sum(
            1
            for entry in root.iterdir()
            if DATE_RE.match(entry.name) and entry.is_dir() and not entry.is_symlink()
        )
    except OSError:
        return 0


def render_result(result: BackupResult) -> str:
    """Deterministic text: counts and names, never a credential, never a clock read."""
    detail = result.detail
    lines = [
        f"backup {result.backup_date} -> {result.backup_root} "
        f"(retention {detail.get('retention', DEFAULT_RETENTION)})"
    ]
    if "archive" in detail:
        lines.append(f"  archive: {ARCHIVE_NAME} — {detail['bytes']} bytes")
        lines.append(f"  entries: {_show(detail.get('entries'))}; "
                     f"treatments: {_show(detail.get('treatments'))}")
    if "kept" in detail:
        pruned_value = detail.get("pruned")
        pruned = [str(item) for item in pruned_value] if isinstance(pruned_value, list) else []
        suffix = f"; pruned {len(pruned)} ({', '.join(pruned)})" if pruned else ""
        lines.append(f"  kept: {detail['kept']} dated backups{suffix}")
    lines.append(f"  result: {'PASS' if result.ok else 'FAIL'}")
    lines.extend(f"  FAIL: {problem}" for problem in result.problems)
    return "\n".join(lines)


def _show(value: object) -> str:
    return "unknown" if value is None else str(value)


def main(argv: list[str] | None = None) -> int:
    """``python -m glucoseledger.backup``: 0 pass, 1 failed verification, 2 no stack."""
    parser = argparse.ArgumentParser(
        prog="glucoseledger.backup",
        description=(
            "Dump the Nightscout store into ~/backups/glucose/<YYYY-MM-DD>/, verify the "
            "artifact, record its counts, and keep the newest 14 days. "
            "Exit 0 pass, 1 failure, 2 no stack or no config."
        ),
    )
    parser.add_argument(
        "--backup-root",
        type=Path,
        default=None,
        help="where dated backup directories live (default: $GLUCOSE_BACKUP_ROOT, "
        "then ~/backups/glucose)",
    )
    parser.add_argument(
        "--retention",
        type=int,
        default=DEFAULT_RETENTION,
        help=f"dated directories to keep (default: {DEFAULT_RETENTION})",
    )
    parser.add_argument(
        "--date",
        default=None,
        help="directory name to write, YYYY-MM-DD (default: today in America/Chicago)",
    )
    parser.add_argument(
        "--created-utc",
        default=None,
        help="value for the manifest's created_utc field (default: now); for reproducibility",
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
    parser.add_argument("--json", action="store_true", help="print the JSON payload instead")
    args = parser.parse_args(argv)

    if shutil.which("docker") is None:
        print("backup: NO STACK — docker binary not found on this host", file=sys.stderr)
        return EXIT_NO_STACK

    try:
        config = load_config(args.secret_env)
    except ConfigError as exc:
        print(f"backup: NO STACK — {exc}", file=sys.stderr)
        return EXIT_NO_STACK

    context = context_for(config, compose_file=args.compose_file, project=args.project)
    try:
        result = run_backup(
            context,
            backup_root=args.backup_root,
            retention=args.retention,
            backup_date=args.date,
            created_utc=args.created_utc,
        )
    except BackupUnavailable as exc:
        print(f"backup: NO STACK — {exc}", file=sys.stderr)
        return EXIT_NO_STACK

    if args.json:
        print(json.dumps(result.as_json(), indent=2, sort_keys=True))
    else:
        print(render_result(result))
    return EXIT_PASS if result.ok else EXIT_FAIL


if __name__ == "__main__":  # pragma: no cover - exercised through main() in tests
    sys.exit(main())
