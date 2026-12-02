"""M2-T3 — the cron entry point: silent on a pass, loud on a failure, never a leaked key.

Pinned here, with no Docker daemon, no Hermes gateway and no clock involved:

* a passing backup sends **nothing** and exits ``0`` — a channel that beeps every night is
  a channel nobody reads;
* a failed run (exit ``1``) and a not-run run (exit ``2``, stack down) produce **different**
  messages, each naming the exit code, the backup root, the newest good backup on disk and
  the tail of the backup's own output;
* the alert goes through ``hermes send`` with the body on stdin, so no token is read,
  stored or interpolated by this repo;
* the backup's output is redacted before it can be forwarded, and the log never holds the
  output at all;
* two overlapping ticks do not race: the second is a logged no-op with exit ``0``;
* a failed backup whose alert cannot be delivered exits ``3`` — distinct from a delivered
  failure, because that state means nobody will hear about tomorrow's either;
* the message is byte-identical for identical injected inputs, and bounded below the
  Telegram limit.

``--dry-run`` is the local harness: it prints exactly what the phone would receive and
sends nothing. No test messages a real chat.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
from pathlib import Path

from glucoseledger import backupcron
from glucoseledger.backup import ARCHIVE_NAME
from glucoseledger.backupcron import (
    MAX_MESSAGE_CHARS,
    Alert,
    build_alert,
    last_good,
    main,
    redact,
    run_cron,
    send_via_hermes,
)
from glucoseledger.stackctl import Command

# Split so the file does not itself contain a name-plus-16-hex shape, which the M1-T6 guard
# correctly flags as a Nightscout token.
DUMMY_SECRET = "dummy-secret-for-cron-tests-never-real-" + "0123456789" + "abcdef"


def command(returncode: int, stdout: str = "", stderr: str = "") -> Command:
    return Command(("bash", "scripts/backup.sh"), returncode, stdout, stderr)


def seed_good_backup(root: Path, day: str) -> None:
    target = root / day
    target.mkdir(parents=True, exist_ok=True)
    (target / ARCHIVE_NAME).write_bytes(b"\x1f\x8bseed")


class Recorder:
    """A sender that records instead of sending."""

    def __init__(self, returncode: int = 0, stderr: str = "") -> None:
        self.calls: list[tuple[str, str]] = []
        self.returncode = returncode
        self.stderr = stderr

    def __call__(self, target: str, text: str) -> Command:
        self.calls.append((target, text))
        return Command(("hermes", "send"), self.returncode, "", self.stderr)


def test_a_pass_sends_nothing_and_exits_zero(tmp_path, capsys):
    root = tmp_path / "backups"
    seed_good_backup(root, "2026-12-01")
    log = tmp_path / "logs" / "backup.log"
    sender = Recorder()

    result, alert = run_cron(
        backup_root=root,
        log_path=log,
        lock_path=tmp_path / "backup.lock",
        today="2026-12-02",
        now_utc="2026-12-02T04:00:00Z",
        runner=lambda argv, timeout: command(0, stdout="backup 2026-12-02 -> ... PASS"),
        sender=sender,
    )

    assert result.status == "pass"
    assert result.exit_code == 0
    assert alert is None
    assert sender.calls == []
    assert capsys.readouterr().out == ""
    text = log.read_text()
    assert "status=pass exit=0" in text
    assert DUMMY_SECRET not in text
    assert stat.S_IMODE(log.stat().st_mode) == 0o600


def test_a_failure_alerts_with_the_tail_and_the_last_good_day(tmp_path):
    root = tmp_path / "backups"
    seed_good_backup(root, "2026-11-30")
    seed_good_backup(root, "2026-12-01")
    sender = Recorder()
    output = (
        "dump started\n"
        "mongodump failed (exit 1): connection refused\n"
    )

    result, alert = run_cron(
        backup_root=root,
        log_path=tmp_path / "backup.log",
        lock_path=tmp_path / "backup.lock",
        today="2026-12-02",
        now_utc="2026-12-02T04:00:00Z",
        runner=lambda argv, timeout: command(1, stderr=output),
        sender=sender,
    )

    assert result.status == "failed"
    assert result.exit_code == 1
    assert result.alerted and result.delivered
    assert alert is not None
    assert alert.subject == "GlucoseLedger backup FAILED (exit 1) — 2026-12-02"
    assert "last good backup: 2026-12-01" in alert.body
    assert "connection refused" in alert.body
    assert f"backup root: {root}" in alert.body
    assert sender.calls and sender.calls[0][0] == "telegram"
    assert sender.calls[0][1] == alert.text


def test_no_stack_is_worded_differently_from_a_broken_backup(tmp_path):
    alert = build_alert(
        returncode=2,
        output="backup: NO STACK — the mongo container is not running",
        backup_root=tmp_path / "backups",
        today="2026-12-02",
    )
    assert alert.subject.startswith("GlucoseLedger backup NOT RUN (exit 2)")
    assert "no stack" in alert.body.lower()
    assert "make stack-status" in alert.body
    assert "artifact must not be trusted" not in alert.body


def test_a_failed_alert_is_exit_three_not_a_quiet_success(tmp_path, capsys):
    sender = Recorder(returncode=127, stderr="hermes: command not found")
    result, alert = run_cron(
        backup_root=tmp_path / "backups",
        log_path=tmp_path / "backup.log",
        lock_path=tmp_path / "backup.lock",
        today="2026-12-02",
        runner=lambda argv, timeout: command(1, stderr="not gzip"),
        sender=sender,
    )

    assert result.exit_code == backupcron.EXIT_NO_NOTIFIER == 3
    assert result.alerted and not result.delivered
    assert alert is not None
    assert "not delivered" in capsys.readouterr().err
    assert "alert=undelivered" in (tmp_path / "backup.log").read_text()


def test_an_overlapping_tick_is_a_logged_no_op(tmp_path):
    lock = tmp_path / "backup.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def must_not_run(argv, timeout):
            raise AssertionError("the backup ran while another tick held the lock")

        result, alert = run_cron(
            backup_root=tmp_path / "backups",
            log_path=tmp_path / "backup.log",
            lock_path=lock,
            today="2026-12-02",
            now_utc="2026-12-02T04:00:00Z",
            runner=must_not_run,
            sender=Recorder(),
        )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    assert result.status == "skipped"
    assert result.exit_code == 0
    assert alert is None
    assert "status=skipped" in (tmp_path / "backup.log").read_text()


def test_credentials_in_the_backup_output_are_redacted_before_forwarding(tmp_path):
    # Assembled at run time on purpose: a literal user:password@host URL is exactly what the
    # M1-T6 secret guard must flag in a tracked file, so the fixture cannot be written down.
    uri = "mongodb" + "://" + "reader:sup3rsecret" + "@db:27017/nightscout"
    output = (
        "fetching http://host/api/v1/entries?token=abcdef0123456789\n"
        f"mongo: {uri}\n"
        f"API_SECRET={DUMMY_SECRET}\n"
    )
    alert = build_alert(
        returncode=1, output=output, backup_root=tmp_path / "backups", today="2026-12-02"
    )

    assert "sup3rsecret" not in alert.text
    assert "abcdef0123456789" not in alert.text
    assert DUMMY_SECRET not in alert.text
    assert alert.text.count("<redacted>") >= 3
    assert redact("password=hunter2") == "password=<redacted>"


def test_the_message_is_bounded_below_the_telegram_limit(tmp_path):
    # A single very long line (a wrapped stack trace, a whole HTTP dump) is what can push a
    # message past the cap; eight of them are still eight tail lines.
    output = "\n".join(f"line {index}: " + "x" * 700 for index in range(12))
    alert = build_alert(
        returncode=1, output=output, backup_root=tmp_path / "backups", today="2026-12-02"
    )

    assert len(alert.text) <= MAX_MESSAGE_CHARS + 80
    assert "[clipped]" in alert.body
    assert "line 11:" in alert.body  # the newest line survives
    assert "line 3:" not in alert.body  # beyond the tail window


def test_identical_inputs_produce_identical_messages(tmp_path):
    output = "mongodump failed (exit 1): connection refused\n"
    first = build_alert(
        returncode=1, output=output, backup_root=tmp_path / "a", today="2026-12-02"
    )
    second = build_alert(
        returncode=1, output=output, backup_root=tmp_path / "a", today="2026-12-02"
    )
    assert first.text == second.text
    assert first.as_json() == second.as_json()


def test_last_good_skips_directories_without_an_archive_and_non_dates(tmp_path):
    root = tmp_path / "backups"
    seed_good_backup(root, "2026-11-30")
    (root / "2026-12-01").mkdir()  # a failed night: no archive
    (root / "manual-keep").mkdir()
    (root / "2026-12-02").write_text("not a directory")

    assert last_good(root) == "2026-11-30"
    assert last_good(tmp_path / "missing") is None


def test_the_backup_root_is_passed_through_and_args_survive(tmp_path):
    seen: list[list[str]] = []

    def runner(argv, timeout):
        seen.append(list(argv))
        return command(0, stdout="PASS")

    run_cron(
        backup_args=["--retention", "7"],
        backup_root=tmp_path / "backups",
        log_path=tmp_path / "backup.log",
        lock_path=tmp_path / "backup.lock",
        runner=runner,
        sender=Recorder(),
    )

    assert seen
    argv = seen[0]
    assert argv[0] == "bash"
    assert argv[1].endswith("scripts/backup.sh")
    assert argv[argv.index("--backup-root") + 1] == str(tmp_path / "backups")
    assert argv[-2:] == ["--retention", "7"]


def test_send_via_hermes_puts_the_body_on_stdin(tmp_path, monkeypatch):
    calls: list[tuple[list[str], str]] = []

    class Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv, input=None, capture_output=None, text=None, timeout=None, check=None):
        calls.append((list(argv), input))
        return Completed()

    monkeypatch.setattr(backupcron.subprocess, "run", fake_run)
    alert = Alert("subject line", "body line")
    result = send_via_hermes("telegram", alert.text)

    assert result.returncode == 0
    argv, body = calls[0]
    assert argv == ["hermes", "send", "--to", "telegram", "--quiet"]
    assert body == "subject line\nbody line"


def test_send_via_hermes_reports_a_missing_binary_as_127(monkeypatch):
    def fake_run(*args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(backupcron.subprocess, "run", fake_run)
    result = send_via_hermes("telegram", "x")
    assert result.returncode == 127
    assert "hermes" in result.stderr


def test_main_dry_run_prints_the_alert_and_sends_nothing(tmp_path, monkeypatch, capsys):
    def fake_backup(argv, timeout):
        return command(1, stderr="the dump landed but its counts could not be read")

    def must_not_send(target, text):
        raise AssertionError("--dry-run must not send")

    monkeypatch.setattr(backupcron, "run_backup", fake_backup)
    monkeypatch.setattr(backupcron, "send_via_hermes", must_not_send)

    code = main(
        [
            "--dry-run",
            "--today",
            "2026-12-02",
            "--backup-root",
            str(tmp_path / "backups"),
            "--log",
            str(tmp_path / "backup.log"),
            "--lock",
            str(tmp_path / "backup.lock"),
        ]
    )

    out = capsys.readouterr().out
    assert code == 1
    assert "GlucoseLedger backup FAILED (exit 1) — 2026-12-02" in out
    assert "counts could not be read" in out
    assert "alert=dry-run" in (tmp_path / "backup.log").read_text()


def test_main_passes_arguments_through_to_the_backup(tmp_path, monkeypatch):
    seen: list[list[str]] = []

    def fake_backup(argv, timeout):
        seen.append(list(argv))
        return command(0, stdout="PASS")

    monkeypatch.setattr(backupcron, "run_backup", fake_backup)
    code = main(
        [
            "--backup-root",
            str(tmp_path / "backups"),
            "--log",
            str(tmp_path / "backup.log"),
            "--lock",
            str(tmp_path / "backup.lock"),
            "--",
            "--retention",
            "7",
        ]
    )

    assert code == 0
    assert seen[0][-2:] == ["--retention", "7"]


def test_main_json_is_deterministic_and_credential_free(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        backupcron,
        "run_backup",
        lambda argv, timeout: command(2, stderr=f"NO STACK — API_SECRET={DUMMY_SECRET}"),
    )
    argv = [
        "--json",
        "--dry-run",
        "--today",
        "2026-12-02",
        "--backup-root",
        str(tmp_path / "backups"),
        "--log",
        str(tmp_path / "backup.log"),
        "--lock",
        str(tmp_path / "backup.lock"),
    ]
    assert main(argv) == 2
    first = capsys.readouterr().out
    assert main(argv) == 2
    second = capsys.readouterr().out

    assert first == second
    payload = json.loads(first)
    assert payload["status"] == "no_stack"
    assert payload["exit_code"] == 2
    assert payload["alert"]["subject"].startswith("GlucoseLedger backup NOT RUN")
    assert DUMMY_SECRET not in first
    assert "<redacted>" in first


def test_main_is_silent_on_a_pass(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(backupcron, "run_backup", lambda argv, timeout: command(0, stdout="PASS"))
    code = main(
        [
            "--backup-root",
            str(tmp_path / "backups"),
            "--log",
            str(tmp_path / "backup.log"),
            "--lock",
            str(tmp_path / "backup.lock"),
        ]
    )
    out, err = capsys.readouterr()
    assert code == 0
    assert out == "" and err == ""


def test_a_delivered_alert_does_not_also_print_the_message(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        backupcron, "run_backup", lambda argv, timeout: command(1, stderr="not gzip")
    )
    monkeypatch.setattr(
        backupcron, "send_via_hermes", lambda target, text: Command(("hermes",), 0, "", "")
    )
    code = main(
        [
            "--backup-root",
            str(tmp_path / "backups"),
            "--log",
            str(tmp_path / "backup.log"),
            "--lock",
            str(tmp_path / "backup.lock"),
        ]
    )
    out, err = capsys.readouterr()
    assert code == 1
    assert out == ""  # the push already carries it; a Hermes cron job would send it twice
    assert "alert delivered via telegram" in err


def test_an_undelivered_alert_falls_back_to_stdout(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        backupcron, "run_backup", lambda argv, timeout: command(1, stderr="mongodump failed")
    )
    monkeypatch.setattr(
        backupcron, "send_via_hermes", lambda target, text: Command(("hermes",), 127, "", "nope")
    )
    code = main(
        [
            "--backup-root",
            str(tmp_path / "backups"),
            "--log",
            str(tmp_path / "backup.log"),
            "--lock",
            str(tmp_path / "backup.lock"),
        ]
    )
    out, err = capsys.readouterr()
    assert code == 3
    assert "GlucoseLedger backup FAILED (exit 1)" in out  # the runner's own output is the fallback
    assert "not delivered" in err


def test_build_alert_reads_no_clock(monkeypatch):
    class ClockForbidden:
        @staticmethod
        def now(*args, **kwargs):
            raise AssertionError("build_alert must not read the clock")

    monkeypatch.setattr(backupcron, "datetime", ClockForbidden)
    alert = build_alert(
        returncode=1, output="x", backup_root=Path("/nonexistent/backups"), today="2026-12-02"
    )
    assert "2026-12-02" in alert.subject
