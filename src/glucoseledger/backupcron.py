"""Cron entry point for the nightly backup, with a failure alert (BUILD_PLAN M2-T3, PRD F4).

``make backup`` already fails loudly, but nothing reads a terminal at 22:00. This module is
the small amount of code between a cron tick and a person:

1. **run the backup** through ``scripts/backup.sh`` — the same entry point a human runs, so
   the behaviour under cron is the behaviour under ``make verify``, not a second copy of it;
2. **stay silent when it passes** — no nightly "all good" message, because a channel that
   always beeps is a channel nobody reads. Every run is still appended to a ``0600`` log;
3. **speak when it does not** — build a plain-text message that names the exit code, the
   last good backup date and the tail of the backup's own output, then hand it to the
   existing Hermes gateway (``hermes send``). No bot token is read or stored here.

The exit-code contract from M2-T1/M2-T2 is preserved and used: ``0`` pass, ``1`` the
backup or its verification failed, ``2`` no stack / no config. The wrapper adds ``3`` for
"the backup failed *and* the alert could not be delivered" — a state that must not look
like a normal failure, because it means nobody will hear about the next one either.

Failure modes this is written around:

* **two ticks overlapping.** A dump on a slow disk must not race the next one, so a
  ``flock`` on the lock file makes the second run a no-op that exits ``0`` and says so in
  the log. A skipped run is not a failed backup.
* **an alert that leaks.** The gateway message is assembled from the backup's own output
  and a date; it never reads ``secret.env``. Anything credential-shaped in that output is
  still redacted before it can be forwarded off the host.
* **silence on the pass path, noise on the failure path.** A ``dry-run`` prints the exact
  message and sends nothing — that is how the notification path is exercised without
  pinging a phone.

Time is injected (``today``, ``now_utc``) wherever it reaches the message or the log, so
identical inputs give identical bytes. The one real clock read is the default value, and
it is a date, not a metric.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from glucoseledger.authprobe import EXIT_NO_STACK, EXIT_PASS
from glucoseledger.backup import ARCHIVE_NAME, LOCAL_TZ, backup_root_for
from glucoseledger.stackctl import Command

__all__ = [
    "DEFAULT_LOG_PATH",
    "DEFAULT_TARGET",
    "EXIT_NO_NOTIFIER",
    "MAX_MESSAGE_CHARS",
    "Alert",
    "CronResult",
    "backup_root_from_args",
    "build_alert",
    "last_good",
    "main",
    "redact",
    "run_cron",
    "send_via_hermes",
]

#: ``3`` — the backup failed *and* the alert did not go out.
EXIT_NO_NOTIFIER = 3

#: The gateway's home channel for Telegram; ``--to`` or ``$GLUCOSE_ALERT_TARGET`` override.
DEFAULT_TARGET = "telegram"

#: Log and lock live under the deployment root, beside the stack and the data.
DEFAULT_LOG_PATH = Path.home() / "glucose" / "logs" / "backup.log"

#: Telegram caps a message at 4096 characters. Leave room for the truncation marker.
MAX_MESSAGE_CHARS = 3500

#: How much of the backup's own output the message carries. The rest is in the log.
TAIL_LINES = 8

#: One output line longer than this is clipped; the last lines matter more than the widest.
LINE_CLIP = 400

#: A dump of a year of data takes minutes; the wrapper's ceiling is the backup's own
#: timeout plus slack, so a hung child is killed rather than holding the lock forever.
CRON_TIMEOUT = 3900.0

#: ``hermes send`` boots a CLI; a few seconds, not a hang.
SEND_TIMEOUT = 120.0

SUBJECT_FAILED = "GlucoseLedger backup FAILED"
SUBJECT_NO_STACK = "GlucoseLedger backup NOT RUN"

#: Credential shapes that must never leave the host inside an alert. Deliberately narrow:
#: the backup's output is short, and a false positive costs one redacted word.
REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(token|api[-_]?secret|password|passwd)=([^\s&,;]+)"), r"\1=<redacted>"),
    (re.compile(r"(?i)\b(mongodb(?:\+srv)?://)[^\s@/]+@"), r"\1<redacted>@"),
)

Runner = Callable[[Sequence[str], float], Command]
Sender = Callable[[str, str], Command]


@dataclass(frozen=True)
class Alert:
    """One message, already redacted and truncated. ``body`` is the whole payload."""

    subject: str
    body: str

    @property
    def text(self) -> str:
        return f"{self.subject}\n{self.body}"

    def as_json(self) -> dict[str, str]:
        return {"subject": self.subject, "body": self.body}


@dataclass(frozen=True)
class CronResult:
    """One cron run. ``status`` is ``pass``, ``failed``, ``no_stack`` or ``skipped``."""

    status: str
    exit_code: int
    alerted: bool = False
    delivered: bool = False
    detail: dict[str, object] = field(default_factory=dict)

    def as_json(self) -> dict[str, object]:
        """Fixed keys, sorted, no clock, no credential — identical for identical inputs."""
        return {
            "alerted": self.alerted,
            "delivered": self.delivered,
            "detail": dict(self.detail),
            "exit_code": self.exit_code,
            "status": self.status,
        }


def redact(text: str) -> str:
    """Strip credential-shaped substrings so a forwarded log line cannot leak a key."""
    for pattern, replacement in REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def last_good(root: Path) -> str | None:
    """Newest ``YYYY-MM-DD`` directory that actually holds an archive, or ``None``.

    Read-only and clock-free: the directory name is the date. A directory without the
    archive (a failed night, a hand-made folder) is not "good" and is skipped.
    """
    try:
        names = sorted(entry.name for entry in root.iterdir() if not entry.is_symlink())
    except OSError:
        return None
    for name in reversed(names):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", name):
            continue
        if (root / name / ARCHIVE_NAME).is_file():
            return name
    return None


def _tail(text: str, lines: int = TAIL_LINES) -> tuple[list[str], int]:
    """Last ``lines`` non-empty lines, plus how many were dropped."""
    kept = [line.rstrip() for line in text.splitlines() if line.strip()]
    if len(kept) <= lines:
        return kept, 0
    return kept[-lines:], len(kept) - lines


def _clip(line: str, width: int = LINE_CLIP) -> str:
    """Bound one output line so a single monster line cannot crowd out the others."""
    if len(line) <= width:
        return line
    return f"{line[: width - 15]}... [clipped]"


def build_alert(
    *,
    returncode: int,
    output: str,
    backup_root: Path,
    today: str,
    log_path: Path | None = None,
) -> Alert:
    """Assemble the failure message. Pure: same arguments, same bytes, no clock read.

    The message is trimmed **from the oldest output line forward**, never from the newest:
    the last lines are what failed. Every line is also clipped, so eight wrapped stack
    traces cannot push the diagnosis out of the 4096-character window.
    """
    healthy = last_good(backup_root)
    if returncode == EXIT_NO_STACK:
        subject = f"{SUBJECT_NO_STACK} (exit {returncode}) — {today}"
        reason = (
            "the store was not backed up: no stack, no secrets file, or no usable "
            "backup root. Last night's dump is the newest one on disk."
        )
        hint = "next: make stack-status on debian2; see deploy/README.md § Back up the store"
    else:
        subject = f"{SUBJECT_FAILED} (exit {returncode}) — {today}"
        reason = "the dump ran but the artifact must not be trusted (see the output below)."
        hint = "next: make backup on debian2; see deploy/README.md § Back up the store"

    tail, dropped = _tail(redact(output))
    tail = [_clip(line) for line in tail]
    header = [
        reason,
        f"backup root: {backup_root}",
        f"last good backup: {healthy or 'none on record'}",
    ]
    footer = ([f"log: {log_path}"] if log_path is not None else []) + [hint]

    def render(lines: list[str], omitted: int) -> str:
        if not lines:
            return "\n".join([*header, "output: (none captured)", *footer])
        suffix = f", {omitted} earlier line(s) omitted" if omitted else ""
        block = [f"output (last {len(lines)} lines{suffix}):"]
        block.extend(f"  {line}" for line in lines)
        return "\n".join([*header, *block, *footer])

    omitted = dropped
    while tail and len(render(tail, omitted)) > MAX_MESSAGE_CHARS:
        tail.pop(0)
        omitted += 1
    body = render(tail, omitted)
    if len(body) > MAX_MESSAGE_CHARS:  # a pathological root/log path; still bounded
        body = body[: MAX_MESSAGE_CHARS - 40].rstrip() + "\n[message truncated]"
    return Alert(subject, body)


def run_backup(argv: Sequence[str], timeout: float) -> Command:
    """Run ``scripts/backup.sh`` and capture both streams; never raises on a non-zero exit."""
    try:
        completed = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        return Command(tuple(argv), 127, "", f"cannot run {argv[0]}: {exc.strerror}")
    except subprocess.TimeoutExpired:
        return Command(tuple(argv), 124, "", f"timed out after {timeout:.0f}s")
    return Command(
        tuple(argv),
        completed.returncode,
        completed.stdout or "",
        completed.stderr or "",
    )


def send_via_hermes(target: str, text: str) -> Command:
    """Deliver through the configured gateway. The message goes in on stdin, not argv.

    ``--quiet`` keeps the gateway's own chatter off cron's stdout. A missing binary is
    returned as exit ``127`` rather than raised, so the caller's exit-code contract has
    one shape.
    """
    argv = ["hermes", "send", "--to", target, "--quiet"]
    try:
        completed = subprocess.run(
            argv,
            input=text,
            capture_output=True,
            text=True,
            timeout=SEND_TIMEOUT,
            check=False,
        )
    except FileNotFoundError as exc:
        return Command(tuple(argv), 127, "", f"cannot run hermes: {exc.strerror}")
    except subprocess.TimeoutExpired:
        return Command(tuple(argv), 124, "", f"hermes send timed out after {SEND_TIMEOUT:.0f}s")
    return Command(
        tuple(argv),
        completed.returncode,
        completed.stdout or "",
        completed.stderr or "",
    )


@contextmanager
def _exclusive(path: Path) -> Iterator[bool]:
    """Non-blocking exclusive lock. ``False`` means another run holds it."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _append_log(path: Path, line: str) -> None:
    """Append one line, ``0600``, created with the mode already in place."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(line.rstrip("\n") + "\n")


def backup_root_from_args(backup_root: str | Path | None) -> Path:
    """Resolve the root the same way ``glucoseledger.backup`` does (flag, env, default)."""
    return backup_root_for(backup_root)


def run_cron(
    *,
    backup_args: Sequence[str] = (),
    backup_root: str | Path | None = None,
    log_path: str | Path | None = None,
    lock_path: str | Path | None = None,
    target: str = DEFAULT_TARGET,
    dry_run: bool = False,
    today: str | None = None,
    now_utc: str | None = None,
    runner: Runner | None = None,
    sender: Sender | None = None,
) -> tuple[CronResult, Alert | None]:
    """Run the backup once; alert on failure; stay silent on success.

    Returns the result and the alert that was built (``None`` on a pass or a skipped run)
    so ``--dry-run`` and the tests can render the message without sending it.
    """
    runner = runner or run_backup
    sender = sender or send_via_hermes
    root = backup_root_from_args(backup_root)
    log = Path(log_path).expanduser() if log_path is not None else DEFAULT_LOG_PATH
    lock = Path(lock_path).expanduser() if lock_path is not None else log.with_suffix(".lock")
    day = today or datetime.now(ZoneInfo(LOCAL_TZ)).date().isoformat()
    stamp = now_utc or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    repo_root = Path(__file__).resolve().parents[2]
    argv: list[str] = ["bash", str(repo_root / "scripts" / "backup.sh")]
    if backup_root is not None:
        argv.extend(["--backup-root", str(root)])
    argv.extend(backup_args)

    with _exclusive(lock) as held:
        if not held:
            _append_log(log, f"{stamp} status=skipped exit=0 reason=locked")
            return CronResult("skipped", EXIT_PASS, detail={"log": str(log)}), None

        completed = runner(argv, CRON_TIMEOUT)
        returncode = completed.returncode
        output = "\n".join(part for part in (completed.stdout, completed.stderr) if part)

        if returncode == EXIT_PASS:
            _append_log(log, f"{stamp} status=pass exit=0")
            return CronResult("pass", EXIT_PASS, detail={"log": str(log)}), None

        status = "no_stack" if returncode == EXIT_NO_STACK else "failed"
        alert = build_alert(
            returncode=returncode,
            output=output,
            backup_root=root,
            today=day,
            log_path=log,
        )

        if dry_run:
            _append_log(log, f"{stamp} status={status} exit={returncode} alert=dry-run")
            return (
                CronResult(
                    status, returncode, alerted=False, detail={"log": str(log), "dry_run": True}
                ),
                alert,
            )

        sent = sender(target, alert.text)
        delivered = sent.returncode == 0
        if delivered:
            _append_log(log, f"{stamp} status={status} exit={returncode} alert=sent")
            return (
                CronResult(status, returncode, alerted=True, delivered=True,
                           detail={"log": str(log), "target": target}),
                alert,
            )

        # The backup failed and nobody was told. Say so on stderr and exit 3 so a cron
        # monitor sees a state distinct from "backup failed, message delivered".
        reason = (sent.stderr or sent.stdout or "no output").strip().splitlines()
        detail = reason[-1] if reason else "no output"
        _append_log(
            log,
            f"{stamp} status={status} exit={returncode} alert=undelivered "
            f"notifier_exit={sent.returncode}",
        )
        print(
            f"backupcron: the alert was not delivered (hermes exit {sent.returncode}): {detail}",
            file=sys.stderr,
        )
        return (
            CronResult(status, EXIT_NO_NOTIFIER, alerted=True, delivered=False,
                       detail={"log": str(log), "target": target,
                               "notifier_exit": sent.returncode}),
            alert,
        )


def render_alert(alert: Alert) -> str:
    """The exact text the phone would receive — used by ``--dry-run`` and the log."""
    return alert.text


def main(argv: list[str] | None = None) -> int:
    """``python -m glucoseledger.backupcron``: 0 pass/skip, 1 failed, 2 no stack, 3 no alert."""
    parser = argparse.ArgumentParser(
        prog="glucoseledger.backupcron",
        description=(
            "Run the nightly backup; on failure post to the Hermes gateway. Silent on "
            "success. Exit 0 pass or skipped, 1 backup failed, 2 no stack, 3 alert not "
            "delivered."
        ),
    )
    parser.add_argument("--backup-root", type=Path, default=None,
                        help="backup root (default: $GLUCOSE_BACKUP_ROOT, then ~/backups/glucose)")
    parser.add_argument("--log", type=Path, default=None,
                        help=f"append-only run log (default: {DEFAULT_LOG_PATH})")
    parser.add_argument("--lock", type=Path, default=None,
                        help="flock file (default: the log path with a .lock suffix)")
    parser.add_argument("--to", default=os.environ.get("GLUCOSE_ALERT_TARGET", DEFAULT_TARGET),
                        help=f"gateway target for the alert (default: {DEFAULT_TARGET})")
    parser.add_argument("--today", default=None,
                        help="date named in the alert, YYYY-MM-DD (default: today, local zone)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the alert to stdout and send nothing")
    parser.add_argument("--json", action="store_true", help="print the JSON result instead")
    parser.add_argument("backup_args", nargs=argparse.REMAINDER,
                        help="extra arguments passed through to scripts/backup.sh")
    args = parser.parse_args(argv)

    passthrough = [item for item in args.backup_args if item != "--"]
    result, alert = run_cron(
        backup_args=passthrough,
        backup_root=args.backup_root,
        log_path=args.log,
        lock_path=args.lock,
        target=args.to,
        dry_run=args.dry_run,
        today=args.today,
    )

    if args.json:
        payload: dict[str, object] = result.as_json()
        if alert is not None:
            payload["alert"] = alert.as_json()
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif alert is not None and (args.dry_run or not result.delivered):
        # Two cases print the message: the harness, and the fallback where the gateway
        # refused it. A delivered alert prints nothing — when the runner is itself a Hermes
        # cron job, its stdout is republished to the same chat, and nobody wants two.
        print(render_alert(alert))
    elif result.exit_code != 0:
        print(
            f"backupcron: {result.status} (exit {result.exit_code}); alert delivered "
            f"via {args.to}",
            file=sys.stderr,
        )
    # pass and skipped are silent: the log has the record, and a quiet channel is a read one.

    return result.exit_code


if __name__ == "__main__":  # pragma: no cover - exercised through main() in tests
    sys.exit(main())
