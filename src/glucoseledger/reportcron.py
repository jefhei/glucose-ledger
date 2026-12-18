"""M5-T3 — the Hermes cron entry point: nightly ``sync`` and the weekly report.

BUILD_PLAN M5-T3, PRD F7 and PRD task T24 (``analyse -> render markdown -> Telegram + vault
note``). Two scheduled jobs share one wrapper, because they share one failure path:

``sync`` (nightly)
    Runs ``python -m glucoseledger sync`` — the same entry point a human runs, in its own
    process, so the cron path cannot drift from ``make sync``. A completed run is **silent**:
    exit ``0``, nothing on stdout, one line in the log (inserted entry/treatment counts when
    the CLI's JSON report can be read). A failure posts a redacted alert through the existing
    gateway (``hermes send``); exit ``1`` or ``2`` is the CLI's own code when the alert went
    out, ``3`` means the run failed **and** nobody was told.

``report`` (weekly)
    Computes the M5-T1 report contract from the mirror, renders the markdown (M5-T1) and
    the caveat block (M5-T2) with it, then delivers **both** destinations:

    1. a vault note at ``<vault>/GlucoseLedger/<window_end>-weekly.md`` (mode ``0600`` in a
       ``0700`` folder), byte-identical to the rendered markdown, overwritten in place by an
       atomic rename so re-running the same week never creates a second note;
    2. the same markdown to Telegram through ``hermes send --to telegram``, on stdin, so no
       bot token is read or stored here.

    The two destinations are ordered so that a half-delivery is never silent: the vault note
    is written first, and if it cannot be written the run sends an explicit failure alert to
    Telegram and exits ``3``. If the vault note landed but the Telegram push fails, the report
    markdown is printed to stdout (the runner's own output carries it) and the run exits ``3``.
    The vault directory comes from ``--vault-dir``, else ``$GLUCOSE_VAULT_DIR``, else the
    path printed by ``rpi4-vault`` (the gvfs SFTP mount of the rpi4 vault on debian2).

* **Under the gate.** ``insufficient_data`` is a rendered report too: the markdown says so,
  the refusal ships as text to both destinations, and the exit code is ``0`` — a refused
  window is a delivered answer, not a failure (M5-T5's property, held here through delivery).
* **The Telegram cap.** Telegram caps a message at 4096 characters. When the full markdown
  does not fit, the flags list is shortened from the end with a line saying how many were
  left in the vault note; the caveat block is never cut, because the `[review]` invariant
  asks for it verbatim. The vault note always carries the full markdown.
* **Determinism.** Every message, alert and note is a pure function of the contract and the
  injected ``today`` / ``now_utc``; nothing here reads the clock inside a renderer, nothing
  iterates an unordered mapping for output, and two runs over the same mirror produce the
  same bytes.
* **Bounded and redacted.** Alerts reuse the M2-T3 scrubber (:func:`backupcron.redact`), the
  same ``flock`` no-overlap guard and the same ``hermes send`` delivery, so a token in a
  misbehaving client's output cannot ride out inside an alert, and two ticks cannot race.

Exit codes (both jobs): ``0`` pass, skipped (another tick holds the lock) or a dry run;
``1`` the report could not be computed / the sync failed and the alert went out (sync also
returns the CLI's ``2`` for a config/schema problem); ``3`` the run's message was not
delivered — the loud state. A delivered alert is **not** printed again: when the runner is
itself a Hermes cron job its stdout is republished to the same chat.

**Installing the schedule is an operator hand-off, not part of this build** (same rule as
M2-T3): no unattended run creates a scheduled job. ``deploy/README.md`` records the two
``hermes cron`` commands to run once.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from glucoseledger import metrics, report, store
from glucoseledger.authprobe import EXIT_PASS
from glucoseledger.backupcron import (
    Alert,
    _append_log,
    _exclusive,
    redact,
    send_via_hermes,
)
from glucoseledger.stackctl import Command

__all__ = [
    "DEFAULT_LOG_PATH",
    "DEFAULT_TARGET",
    "EXIT_FAILED",
    "EXIT_UNDELIVERED",
    "MAX_MESSAGE_CHARS",
    "VAULT_ENV",
    "VAULT_POINTER",
    "VAULT_SUBDIR",
    "DeliveryResult",
    "VaultError",
    "build_report_alert",
    "build_sync_alert",
    "build_vault_alert",
    "main",
    "render_telegram",
    "resolve_vault_dir",
    "run_report_cron",
    "run_sync_cron",
    "run_sync_process",
    "vault_note_path",
    "write_vault_note",
]

#: ``1`` — the sync or the report failed and the alert went out.
EXIT_FAILED = 1

#: ``3`` — not delivered: the message could not be pushed, or the vault note was not written.
EXIT_UNDELIVERED = 3

#: The gateway's home channel for Telegram; ``--to`` or ``$GLUCOSE_ALERT_TARGET`` override.
DEFAULT_TARGET = "telegram"

#: Log and lock live under the deployment root, beside the stack and the data.
DEFAULT_LOG_PATH = Path.home() / "glucose" / "logs" / "report.log"

#: Telegram caps a message at 4096 characters; leave headroom for the truncation marker.
MAX_MESSAGE_CHARS = 3500

#: How much of a failed sync's own output an alert carries. The rest is in the log.
TAIL_LINES = 8

#: One output line longer than this is clipped; the newest lines matter more than the widest.
LINE_CLIP = 400

#: One sync is < 30 s over a year of history; the ceiling kills a hung child, not a slow one.
SYNC_TIMEOUT = 600.0

#: ``rpi4-vault`` may have to make the gvfs mount; it waits up to ~10 s itself.
VAULT_TIMEOUT = 30.0

#: The note lives in its own folder in the vault; one file per window end, overwritten in
#: place, so a re-delivered week cannot leave two notes behind.
VAULT_SUBDIR = "GlucoseLedger"
VAULT_ENV = "GLUCOSE_VAULT_DIR"
VAULT_POINTER = "rpi4-vault"

SYNC_SUBJECT_FAILED = "GlucoseLedger sync FAILED"
REPORT_SUBJECT_FAILED = "GlucoseLedger weekly report FAILED"
REPORT_SUBJECT_NOT_DELIVERED = "GlucoseLedger weekly report NOT DELIVERED"

LOCAL_TZ = metrics.LOCAL_TZ

Runner = Callable[[Sequence[str], float], Command]
Sender = Callable[[str, str], Command]


class VaultError(RuntimeError):
    """No vault directory could be resolved, or it is not a readable directory."""


@dataclass(frozen=True)
class DeliveryResult:
    """One cron run. ``delivered`` is ``None`` when no message had to be sent."""

    job: str
    status: str
    exit_code: int
    delivered: bool | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def as_json(self) -> dict[str, Any]:
        """Fixed keys, sorted, no clock, no credential — identical for identical inputs."""
        return {
            "delivered": self.delivered,
            "detail": dict(self.detail),
            "exit_code": self.exit_code,
            "job": self.job,
            "status": self.status,
        }


# --- small text helpers -------------------------------------------------------------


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


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _bounded(subject: str, lines: Sequence[str]) -> Alert:
    """One alert body, cut only from the end if a pathological path still overruns."""
    body = "\n".join(lines)
    if len(body) > MAX_MESSAGE_CHARS:
        body = body[: MAX_MESSAGE_CHARS - 40].rstrip() + "\n[message truncated]"
    return Alert(subject, body)


def _sync_counts(stdout: str) -> tuple[int, int] | None:
    """``(inserted_entries, inserted_treatments)`` from the CLI's JSON report, or ``None``."""
    try:
        payload = json.loads(stdout)
        entries = int(payload["entries"]["inserted"])
        treatments = int(payload["treatments"]["inserted"])
    except (ValueError, TypeError, KeyError):
        return None
    return entries, treatments


# --- alerts -------------------------------------------------------------------------


def build_sync_alert(
    *,
    returncode: int,
    output: str,
    database: str,
    today: str,
    log_path: Path | None = None,
) -> Alert:
    """The sync failure message. Pure: same arguments, same bytes, no clock read."""
    if returncode == 2:
        reason = (
            "the sync did not start: a config, secrets-file or mirror-schema problem "
            "(fix the setup; a retry will not change the answer)."
        )
    else:
        reason = (
            "the sync stopped on an unreadable page or a refused row; nothing from the "
            "failing page was written (see the output below)."
        )
    subject = f"{SYNC_SUBJECT_FAILED} (exit {returncode}) — {today}"
    header = [reason, f"mirror: {database}"]
    footer = ([f"log: {log_path}"] if log_path is not None else []) + [
        "next: make sync on debian2; see deploy/README.md § Cron the sync and weekly report"
    ]

    tail, dropped = _tail(redact(output))
    tail = [_clip(line) for line in tail]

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
    if len(body) > MAX_MESSAGE_CHARS:
        body = body[: MAX_MESSAGE_CHARS - 40].rstrip() + "\n[message truncated]"
    return Alert(subject, body)


def build_report_alert(
    *,
    reason: str,
    database: str,
    today: str,
    log_path: Path | None = None,
) -> Alert:
    """The weekly report could not be computed (missing mirror, schema, bad window)."""
    lines = [
        reason,
        f"mirror: {database}",
        *([f"log: {log_path}"] if log_path is not None else []),
        "next: make report on debian2; see deploy/README.md § Cron the sync and weekly report",
    ]
    return _bounded(f"{REPORT_SUBJECT_FAILED} (exit {EXIT_FAILED}) — {today}", lines)


def build_vault_alert(
    *,
    reason: str,
    contract: report.ReportContract,
    today: str,
    log_path: Path | None = None,
) -> Alert:
    """The report was not delivered because the vault note could not be written."""
    window = (
        f"{contract.window_start} to {contract.window_end}"
        if contract.window_start is not None
        else "no readings in the mirror"
    )
    lines = [
        "the weekly report was not delivered: the vault note could not be written first.",
        reason,
        f"window: {window}",
        *([f"log: {log_path}"] if log_path is not None else []),
        "next: run `rpi4-vault` (or set GLUCOSE_VAULT_DIR / --vault-dir) and re-run the "
        "report; see deploy/README.md § Cron the sync and weekly report",
    ]
    return _bounded(f"{REPORT_SUBJECT_NOT_DELIVERED} (exit {EXIT_UNDELIVERED}) — {today}", lines)


# --- the Telegram body --------------------------------------------------------------


def render_telegram(
    contract: report.ReportContract, *, max_chars: int = MAX_MESSAGE_CHARS
) -> str:
    """The rendered markdown, shortened only in its flags list to fit the chat cap.

    The full markdown (vault note) is never shortened; the caveat block is never shortened
    here either — the only variable-length section is ``flags``, so it is shortened from
    the end and the dropped count is stated. Deterministic: same contract, same bytes.
    """
    full = report.render_markdown(contract)
    if len(full) <= max_chars:
        return full
    total = len(contract.flags)
    for shown in range(total - 1, -1, -1):
        note = f"({total - shown} more flag(s) not shown here; the full list is in the vault note)"
        trimmed = replace(contract, flags=contract.flags[:shown] + (note,))
        text = report.render_markdown(trimmed)
        if len(text) <= max_chars:
            return text
    # Unreachable with the fixed caveat block under the cap; still bounded, never unbounded.
    return full[: max_chars - 20].rstrip() + "\n[truncated]"


# --- the vault note -----------------------------------------------------------------


def vault_note_path(vault_dir: str | Path, contract: report.ReportContract) -> Path:
    """``<vault>/GlucoseLedger/<window_end>-weekly.md`` (or ``no-readings-weekly.md``)."""
    name = f"{contract.window_end or 'no-readings'}-weekly.md"
    return Path(vault_dir) / VAULT_SUBDIR / name


def write_vault_note(
    vault_dir: str | Path,
    contract: report.ReportContract,
    markdown: str,
) -> dict[str, Any]:
    """Write the note atomically, ``0600`` in a ``0700`` folder; unchanged bytes are a no-op.

    Returns ``{"path", "changed", "bytes"}``. A re-run of the same week rewrites the same
    path with the same bytes, so the vault never collects duplicate notes for one window.
    """
    root = Path(vault_dir)
    folder = root / VAULT_SUBDIR
    created = not folder.exists()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    if created:
        try:
            os.chmod(folder, 0o700)
        except OSError:  # pragma: no cover - a filesystem without modes
            pass

    path = vault_note_path(root, contract)
    content = markdown if markdown.endswith("\n") else markdown + "\n"
    changed = True
    if path.is_file():
        try:
            changed = path.read_text(encoding="utf-8") != content
        except (OSError, UnicodeDecodeError):
            changed = True

    if changed:
        tmp = path.with_name(f".{path.name}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:  # pragma: no cover - best effort cleanup
                pass
            raise
        os.replace(tmp, path)

    return {"path": str(path), "changed": changed, "bytes": len(content.encode("utf-8"))}


def resolve_vault_dir(
    explicit: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    runner: Runner | None = None,
) -> Path:
    """Find the mounted vault: ``--vault-dir``, then ``$GLUCOSE_VAULT_DIR``, then ``rpi4-vault``.

    The directory must already exist and be a directory: this never creates a vault, because
    a missing mount that silently became a local folder would hide every delivered note on
    the wrong host.
    """
    if explicit is not None:
        candidate = Path(explicit).expanduser()
    else:
        environment = os.environ if env is None else env
        value = environment.get(VAULT_ENV, "").strip()
        if value:
            candidate = Path(value).expanduser()
        else:
            pointer = runner or run_process
            result = pointer([VAULT_POINTER], VAULT_TIMEOUT)
            if result.returncode != 0:
                detail = _last_line(result.stderr or result.stdout) or "no output"
                raise VaultError(
                    f"`{VAULT_POINTER}` exited {result.returncode} ({detail}); pass --vault-dir "
                    f"or set ${VAULT_ENV}"
                )
            printed = [line.strip() for line in result.stdout.splitlines() if line.strip()]
            if not printed:
                raise VaultError(
                    f"`{VAULT_POINTER}` printed no path; pass --vault-dir or set ${VAULT_ENV}"
                )
            candidate = Path(printed[0]).expanduser()
    if not candidate.is_dir():
        raise VaultError(f"vault directory not found or not readable: {candidate}")
    return candidate


# --- running subprocesses -----------------------------------------------------------


def run_process(argv: Sequence[str], timeout: float) -> Command:
    """Run a command and capture both streams; never raises on a non-zero exit."""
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


def run_sync_process(argv: Sequence[str], timeout: float) -> Command:
    """Run ``python -m glucoseledger sync`` — the same entry point a human runs."""
    return run_process(argv, timeout)


def _default_sync_argv(
    db: str | Path | None,
    secret_env: str | Path | None,
    now_ms: int | None,
    extra_args: Sequence[str],
) -> list[str]:
    argv = [sys.executable, "-m", "glucoseledger", "sync"]
    if db is not None:
        argv.extend(["--db", str(db)])
    if secret_env is not None:
        argv.extend(["--secret-env", str(secret_env)])
    if now_ms is not None:
        argv.extend(["--now-ms", str(int(now_ms))])
    argv.extend(extra_args)
    return argv


def _lock_for(log: Path, job: str) -> Path:
    return log.with_suffix(f".{job}.lock")


# --- the nightly sync ---------------------------------------------------------------


def run_sync_cron(
    *,
    db: str | Path | None = None,
    secret_env: str | Path | None = None,
    now_ms: int | None = None,
    extra_args: Sequence[str] = (),
    log_path: str | Path | None = None,
    lock_path: str | Path | None = None,
    target: str = DEFAULT_TARGET,
    dry_run: bool = False,
    today: str | None = None,
    now_utc: str | None = None,
    runner: Runner | None = None,
    sender: Sender | None = None,
) -> tuple[DeliveryResult, Alert | None]:
    """Run the nightly sync once: silent on pass, alert on failure, exit 3 if no alert."""
    runner = runner or run_sync_process
    sender = sender or send_via_hermes
    log = Path(log_path).expanduser() if log_path is not None else DEFAULT_LOG_PATH
    lock = Path(lock_path).expanduser() if lock_path is not None else _lock_for(log, "sync")
    day = today or datetime.now(LOCAL_TZ).date().isoformat()
    stamp = now_utc or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    database = str(db) if db is not None else "(default)"
    argv = _default_sync_argv(db, secret_env, now_ms, extra_args)

    with _exclusive(lock) as held:
        if not held:
            _append_log(log, f"{stamp} job=sync status=skipped exit=0 reason=locked")
            return (
                DeliveryResult("sync", "skipped", EXIT_PASS, detail={"log": str(log)}),
                None,
            )

        completed = runner(argv, SYNC_TIMEOUT)
        returncode = completed.returncode
        output = "\n".join(part for part in (completed.stdout, completed.stderr) if part)

        if returncode == EXIT_PASS:
            counts = _sync_counts(completed.stdout)
            suffix = (
                f" inserted_entries={counts[0]} inserted_treatments={counts[1]}"
                if counts is not None
                else ""
            )
            _append_log(log, f"{stamp} job=sync status=pass exit=0{suffix}")
            return DeliveryResult("sync", "pass", EXIT_PASS, detail={"log": str(log)}), None

        alert = build_sync_alert(
            returncode=returncode, output=output, database=database, today=day, log_path=log
        )

        if dry_run:
            _append_log(log, f"{stamp} job=sync status=failed exit={returncode} alert=dry-run")
            return (
                DeliveryResult(
                    "sync",
                    "failed",
                    returncode,
                    delivered=None,
                    detail={"log": str(log), "dry_run": True, "sync_exit": returncode},
                ),
                alert,
            )

        sent = sender(target, alert.text)
        if sent.returncode == 0:
            _append_log(log, f"{stamp} job=sync status=failed exit={returncode} alert=sent")
            return (
                DeliveryResult(
                    "sync",
                    "failed",
                    returncode,
                    delivered=True,
                    detail={"log": str(log), "target": target, "sync_exit": returncode},
                ),
                alert,
            )

        reason = (sent.stderr or sent.stdout or "no output").strip().splitlines()
        detail_msg = reason[-1] if reason else "no output"
        _append_log(
            log,
            f"{stamp} job=sync status=failed exit={returncode} alert=undelivered "
            f"notifier_exit={sent.returncode}",
        )
        print(
            f"reportcron: the sync alert was not delivered (hermes exit {sent.returncode}): "
            f"{detail_msg}",
            file=sys.stderr,
        )
        return (
            DeliveryResult(
                "sync",
                "failed",
                EXIT_UNDELIVERED,
                delivered=False,
                detail={
                    "log": str(log),
                    "target": target,
                    "notifier_exit": sent.returncode,
                    "sync_exit": returncode,
                },
            ),
            alert,
        )


# --- the weekly report --------------------------------------------------------------


def run_report_cron(
    *,
    db: str | Path | None = None,
    window_days: int = report.DEFAULT_WINDOW_DAYS,
    end_date: str | None = None,
    vault_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    log_path: str | Path | None = None,
    lock_path: str | Path | None = None,
    target: str = DEFAULT_TARGET,
    dry_run: bool = False,
    today: str | None = None,
    now_utc: str | None = None,
    sender: Sender | None = None,
    vault_runner: Runner | None = None,
) -> tuple[DeliveryResult, str | None]:
    """Render the weekly report and deliver it to the vault note and Telegram.

    Returns ``(result, text)`` where ``text`` is what a human would have received: the report
    markdown on a dry run or a failed push (the stdout fallback), the failure alert when one
    was built, and ``None`` on a clean pass (already pushed — printing it would duplicate it).
    """
    sender = sender or send_via_hermes
    log = Path(log_path).expanduser() if log_path is not None else DEFAULT_LOG_PATH
    lock = Path(lock_path).expanduser() if lock_path is not None else _lock_for(log, "report")
    day = today or datetime.now(LOCAL_TZ).date().isoformat()
    stamp = now_utc or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    environment = os.environ if env is None else env
    database = str(store.resolve_path(db))

    with _exclusive(lock) as held:
        if not held:
            _append_log(log, f"{stamp} job=report status=skipped exit=0 reason=locked")
            return (
                DeliveryResult("report", "skipped", EXIT_PASS, detail={"log": str(log)}),
                None,
            )

        try:
            target_path = store.resolve_path(db)
            if not target_path.exists():
                raise store.SchemaError(f"no database at {target_path}; run `make db-init`")
            conn = store.connect(target_path, create_parents=False)
            try:
                contract = report.compute_report(
                    conn, window_days=window_days, end_date=end_date
                )
            finally:
                conn.close()
        except (store.SchemaError, ValueError) as exc:
            alert = build_report_alert(
                reason=f"the report could not be computed: {exc}",
                database=database,
                today=day,
                log_path=log,
            )
            return _report_alert(
                status="mirror_failed",
                exit_code=EXIT_FAILED,
                alert=alert,
                target=target,
                log=log,
                stamp=stamp,
                sender=sender,
                dry_run=dry_run,
                extra={"database": database},
            )

        markdown = report.render_markdown(contract)
        telegram_text = render_telegram(contract)
        window = f"{contract.window_start}..{contract.window_end}"

        if dry_run:
            _append_log(log, f"{stamp} job=report status=dry_run exit=0 window={window}")
            return (
                DeliveryResult(
                    "report",
                    "dry_run",
                    EXIT_PASS,
                    delivered=None,
                    detail={
                        "log": str(log),
                        "dry_run": True,
                        "window": window,
                        "insufficient_data": contract.insufficient_data,
                    },
                ),
                telegram_text,
            )

        try:
            resolved = resolve_vault_dir(vault_dir, env=environment, runner=vault_runner)
            note = write_vault_note(resolved, contract, markdown)
        except (VaultError, OSError) as exc:
            alert = build_vault_alert(
                reason=str(exc), contract=contract, today=day, log_path=log
            )
            return _report_alert(
                status="vault_failed",
                exit_code=EXIT_UNDELIVERED,
                alert=alert,
                target=target,
                log=log,
                stamp=stamp,
                sender=sender,
                dry_run=False,
                extra={"window": window, "vault_error": str(exc)},
            )

        sent = sender(target, telegram_text)
        if sent.returncode != 0:
            reason = (sent.stderr or sent.stdout or "no output").strip().splitlines()
            detail_msg = reason[-1] if reason else "no output"
            _append_log(
                log,
                f"{stamp} job=report status=telegram_failed exit={EXIT_UNDELIVERED} "
                f"window={window} vault={note['path']} notifier_exit={sent.returncode}",
            )
            print(
                f"reportcron: the report was not delivered to {target} "
                f"(hermes exit {sent.returncode}): {detail_msg}",
                file=sys.stderr,
            )
            return (
                DeliveryResult(
                    "report",
                    "telegram_failed",
                    EXIT_UNDELIVERED,
                    delivered=False,
                    detail={
                        "log": str(log),
                        "target": target,
                        "notifier_exit": sent.returncode,
                        "vault": note["path"],
                        "window": window,
                    },
                ),
                telegram_text,
            )

        _append_log(
            log,
            f"{stamp} job=report status=pass exit=0 window={window} vault={note['path']} "
            f"changed={int(bool(note['changed']))}",
        )
        return (
            DeliveryResult(
                "report",
                "pass",
                EXIT_PASS,
                delivered=True,
                detail={
                    "log": str(log),
                    "target": target,
                    "vault": note["path"],
                    "window": window,
                    "bytes": note["bytes"],
                    "changed": note["changed"],
                    "insufficient_data": contract.insufficient_data,
                },
            ),
            None,
        )


def _report_alert(
    *,
    status: str,
    exit_code: int,
    alert: Alert,
    target: str,
    log: Path,
    stamp: str,
    sender: Sender,
    dry_run: bool,
    extra: dict[str, Any],
) -> tuple[DeliveryResult, str]:
    """Push a failure alert; exit 3 instead of ``exit_code`` when it could not be sent."""
    if dry_run:
        _append_log(log, f"{stamp} job=report status={status} exit={exit_code} alert=dry-run")
        return (
            DeliveryResult(
                "report",
                status,
                exit_code,
                delivered=None,
                detail={"log": str(log), "dry_run": True, **extra},
            ),
            alert.text,
        )

    sent = sender(target, alert.text)
    if sent.returncode == 0:
        _append_log(log, f"{stamp} job=report status={status} exit={exit_code} alert=sent")
        return (
            DeliveryResult(
                "report",
                status,
                exit_code,
                delivered=True,
                detail={"log": str(log), "target": target, **extra},
            ),
            alert.text,
        )

    reason = (sent.stderr or sent.stdout or "no output").strip().splitlines()
    detail_msg = reason[-1] if reason else "no output"
    _append_log(
        log,
        f"{stamp} job=report status={status} exit={exit_code} alert=undelivered "
        f"notifier_exit={sent.returncode}",
    )
    print(
        f"reportcron: the report alert was not delivered (hermes exit {sent.returncode}): "
        f"{detail_msg}",
        file=sys.stderr,
    )
    return (
        DeliveryResult(
            "report",
            status,
            EXIT_UNDELIVERED,
            delivered=False,
            detail={
                "log": str(log),
                "target": target,
                "notifier_exit": sent.returncode,
                **extra,
            },
        ),
        alert.text,
    )


# --- CLI ----------------------------------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--log", type=Path, default=None, help=f"append-only run log (default: {DEFAULT_LOG_PATH})"
    )
    parser.add_argument(
        "--lock", type=Path, default=None, help="flock file (default: beside the log)"
    )
    parser.add_argument(
        "--to",
        default=os.environ.get("GLUCOSE_ALERT_TARGET", DEFAULT_TARGET),
        help=f"gateway target for Telegram delivery (default: {DEFAULT_TARGET})",
    )
    parser.add_argument(
        "--today", default=None, help="date named in an alert, YYYY-MM-DD (default: today, local)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the message and write/send nothing"
    )
    parser.add_argument("--json", action="store_true", help="print the JSON result instead")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="glucoseledger.reportcron",
        description=(
            "Scheduled delivery: nightly `sync` (silent on success) and the weekly report "
            "to the vault note and Telegram. Exit 0 pass/skip/dry-run, 1 failed with the "
            "alert sent, 3 not delivered."
        ),
    )
    sub = parser.add_subparsers(dest="job", required=True)

    sync_parser = sub.add_parser(
        "sync", help="pull new entries and treatments since the mirror's watermark"
    )
    sync_parser.add_argument("--db", default=None, help="database path (see `sync --help`)")
    sync_parser.add_argument("--secret-env", default=None, help="secrets file path")
    sync_parser.add_argument("--now-ms", type=int, default=None, help="epoch-ms to stamp the run")
    _add_common(sync_parser)

    report_parser = sub.add_parser(
        "report", help="render the weekly report -> vault note + Telegram"
    )
    report_parser.add_argument("--db", default=None, help="database path (see `report --help`)")
    report_parser.add_argument(
        "--window-days",
        type=int,
        default=report.DEFAULT_WINDOW_DAYS,
        help=f"window width in local days (default: {report.DEFAULT_WINDOW_DAYS})",
    )
    report_parser.add_argument(
        "--end-date",
        default=None,
        help="last local day of the window, YYYY-MM-DD (default: last live reading's day)",
    )
    report_parser.add_argument(
        "--vault-dir",
        default=None,
        help=f"vault root (default: ${VAULT_ENV}, then the path printed by {VAULT_POINTER})",
    )
    _add_common(report_parser)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch ``sync`` or ``report``. Returns the process exit code."""
    args = _parser().parse_args(argv)

    if args.job == "sync":
        result, alert = run_sync_cron(
            db=args.db,
            secret_env=args.secret_env,
            now_ms=args.now_ms,
            log_path=args.log,
            lock_path=args.lock,
            target=args.to,
            dry_run=args.dry_run,
            today=args.today,
        )
        if args.json:
            payload = result.as_json()
            if alert is not None:
                payload["alert"] = alert.as_json()
            _emit(payload)
        elif alert is not None and (args.dry_run or result.delivered is not True):
            # The local harness, or the fallback where the gateway refused the alert.
            print(alert.text)
        elif result.exit_code != 0:
            print(
                f"reportcron: sync {result.status} (exit {result.exit_code}); "
                f"alert delivered via {args.to}",
                file=sys.stderr,
            )
        # pass and skipped are silent: the log has the record, and a quiet channel is a read one.
        return result.exit_code

    result, text = run_report_cron(
        db=args.db,
        window_days=args.window_days,
        end_date=args.end_date,
        vault_dir=args.vault_dir,
        log_path=args.log,
        lock_path=args.lock,
        target=args.to,
        dry_run=args.dry_run,
        today=args.today,
    )
    if args.json:
        payload = result.as_json()
        if text is not None:
            payload["message"] = text
        _emit(payload)
    elif result.status in ("pass", "skipped"):
        pass
    elif result.status == "dry_run" or result.status == "telegram_failed":
        print(text)
    elif result.delivered is not True:
        print(text)
    elif result.exit_code != 0:
        print(
            f"reportcron: report {result.status} (exit {result.exit_code}); "
            f"alert delivered via {args.to}",
            file=sys.stderr,
        )
    return result.exit_code


if __name__ == "__main__":  # pragma: no cover - exercised through main() in tests
    raise SystemExit(main())
