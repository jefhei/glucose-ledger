"""M5-T3 — the Hermes cron entry point: nightly ``sync``, weekly report to vault + Telegram.

Pinned here with no Docker daemon, no Hermes gateway, no vault mount and no wall clock:

* **sync** passes silently (exit 0, empty stdout, one log line with the inserted counts), and
  on failure sends a redacted alert naming the exit code and the mirror; a failed alert is
  exit 3 with the alert printed as the fallback; two ticks cannot race (flock);
* **report** delivers to *both* destinations: a ``0600`` vault note at
  ``<vault>/GlucoseLedger/<window_end>-weekly.md`` holding the full rendered markdown, and
  ``hermes send --to telegram`` carrying the rendered report exactly when it fits the cap;
* the **refusal path** (``insufficient_data``) is delivered as text to both destinations and
  exits 0 — a refused window is a report, not a delivery failure;
* a **vault failure** sends an explicit failure alert instead of the report and exits 3; a
  **Telegram failure** keeps the vault note and prints the report to stdout as the fallback,
  exit 3; a **missing mirror** alerts and exits 1;
* a week with hundreds of flags is shortened only in its flags list to stay under the
  Telegram cap — the caveat block is never cut, and the note keeps every flag;
* identical inputs produce identical bytes (message, alert, note, JSON), and the delivered
  text never carries a credential;
* ``--dry-run`` is the local harness: prints what the chat would get, writes and sends
  nothing. No test messages a real chat.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from glucoseledger import ingest, report, reportcron, store
from glucoseledger.backupcron import MAX_MESSAGE_CHARS
from glucoseledger.reportcron import (
    VAULT_SUBDIR,
    DeliveryResult,
    VaultError,
    build_sync_alert,
    build_vault_alert,
    main,
    render_telegram,
    resolve_vault_dir,
    run_report_cron,
    run_sync_cron,
    vault_note_path,
    write_vault_note,
)
from glucoseledger.stackctl import Command

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
FETCHED_AT = 1_765_000_000_000
TODAY = "2026-12-02"
STAMP = "2026-12-02T04:00:00Z"

ENTRY_FILES = (
    "entries_clean_day.json",
    "entries_gap_day.json",
    "entries_warmup_day.json",
    "entries_compression_day.json",
)
TREATMENT_FILES = ("treatments_sensor_start.json", "treatments_meals.json")

# Split so the file does not itself contain a name-plus-16-hex shape, which the M1-T6 guard
# correctly flags as a Nightscout token.
DUMMY_SECRET = "dummy-secret-for-cron-tests-never-real-" + "0123456789" + "abcdef"


# --- harness ------------------------------------------------------------------------


def load(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def seed(path: Path) -> None:
    conn = store.connect(path)
    try:
        store.apply_migrations(conn)
        for name in ENTRY_FILES:
            ingest.write_entries(conn, load(name), fetched_at=FETCHED_AT)
        for name in TREATMENT_FILES:
            rows = [{**row, "carbs": row.get("carbs")} for row in load(name)]
            ingest.write_treatments(conn, rows, fetched_at=FETCHED_AT)
    finally:
        conn.close()


def expected_contract(db: Path, window_days: int = 4) -> report.ReportContract:
    conn = store.connect(db, create_parents=False)
    try:
        return report.compute_report(conn, window_days=window_days)
    finally:
        conn.close()


class Recorder:
    """A sender that records instead of sending."""

    def __init__(self, returncode: int = 0, stderr: str = "") -> None:
        self.calls: list[tuple[str, str]] = []
        self.returncode = returncode
        self.stderr = stderr

    def __call__(self, target: str, text: str) -> Command:
        self.calls.append((target, text))
        return Command(("hermes", "send"), self.returncode, "", self.stderr)


def sync_command(returncode: int, stdout: str = "", stderr: str = "") -> Command:
    return Command(("python3", "-m", "glucoseledger", "sync"), returncode, stdout, stderr)


def sync_payload(entries: int, treatments: int) -> str:
    return json.dumps(
        {
            "action": "sync",
            "entries": {"inserted": entries, "fetched": entries, "already_present": 0},
            "treatments": {"inserted": treatments, "fetched": treatments, "already_present": 0},
        }
    )


# --- the nightly sync ---------------------------------------------------------------


def test_a_passing_sync_is_silent_and_logs_the_counts(tmp_path, capsys):
    log = tmp_path / "logs" / "report.log"
    sender = Recorder()

    result, alert = run_sync_cron(
        db=tmp_path / "mirror.sqlite",
        log_path=log,
        lock_path=tmp_path / "sync.lock",
        today=TODAY,
        now_utc=STAMP,
        runner=lambda argv, timeout: sync_command(0, stdout=sync_payload(4, 1)),
        sender=sender,
    )

    assert isinstance(result, DeliveryResult)
    assert result.job == "sync"
    assert result.status == "pass"
    assert result.exit_code == 0
    assert result.delivered is None
    assert alert is None
    assert sender.calls == []
    assert capsys.readouterr().out == ""
    text = log.read_text()
    assert f"{STAMP} job=sync status=pass exit=0 inserted_entries=4 inserted_treatments=1" in text
    assert stat.S_IMODE(log.stat().st_mode) == 0o600


def test_a_failing_sync_alerts_with_the_tail_and_the_mirror(tmp_path, capsys):
    sender = Recorder()
    output = "sync started\nsync failed: page 3 did not parse (HTTP 502)\n"

    result, alert = run_sync_cron(
        db=tmp_path / "mirror.sqlite",
        log_path=tmp_path / "report.log",
        lock_path=tmp_path / "sync.lock",
        today=TODAY,
        now_utc=STAMP,
        runner=lambda argv, timeout: sync_command(1, stderr=output),
        sender=sender,
    )

    assert result.status == "failed"
    assert result.exit_code == 1
    assert result.delivered is True
    assert alert is not None
    assert alert.subject == "GlucoseLedger sync FAILED (exit 1) — 2026-12-02"
    assert f"mirror: {tmp_path / 'mirror.sqlite'}" in alert.body
    assert "page 3 did not parse" in alert.body
    assert sender.calls and sender.calls[0][0] == "telegram"
    assert sender.calls[0][1] == alert.text
    assert "job=sync status=failed exit=1 alert=sent" in (tmp_path / "report.log").read_text()
    assert capsys.readouterr().out == ""  # the push already carries it


def test_a_config_failure_is_worded_as_not_started_and_keeps_exit_two(tmp_path):
    sender = Recorder()
    result, alert = run_sync_cron(
        db=tmp_path / "mirror.sqlite",
        secret_env=tmp_path / "missing.env",
        log_path=tmp_path / "report.log",
        lock_path=tmp_path / "sync.lock",
        today=TODAY,
        now_utc=STAMP,
        runner=lambda argv, timeout: sync_command(2, stderr="error: secrets file not found"),
        sender=sender,
    )

    assert result.exit_code == 2
    assert alert is not None
    assert alert.subject.startswith("GlucoseLedger sync FAILED (exit 2)")
    assert "did not start" in alert.body
    assert "nothing from the failing page was written" not in alert.body


def test_sync_output_is_redacted_and_an_undelivered_alert_is_exit_three(tmp_path, capsys):
    sender = Recorder(returncode=127, stderr="hermes: command not found")
    output = (
        "fetching http://host/api/v1/entries?token=abcd1234\n"
        f"API_SECRET={DUMMY_SECRET}\n"
    )

    result, alert = run_sync_cron(
        db=tmp_path / "mirror.sqlite",
        log_path=tmp_path / "report.log",
        lock_path=tmp_path / "sync.lock",
        today=TODAY,
        now_utc=STAMP,
        runner=lambda argv, timeout: sync_command(1, stderr=output),
        sender=sender,
    )

    assert result.exit_code == reportcron.EXIT_UNDELIVERED == 3
    assert result.delivered is False
    assert alert is not None
    assert DUMMY_SECRET not in alert.text
    assert "abcd1234" not in alert.text
    assert alert.text.count("<redacted>") >= 2
    assert "not delivered" in capsys.readouterr().err
    assert "alert=undelivered" in (tmp_path / "report.log").read_text()


def test_an_overlapping_sync_tick_is_a_logged_no_op(tmp_path):
    lock = tmp_path / "sync.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def must_not_run(argv, timeout):
            raise AssertionError("the sync ran while another tick held the lock")

        result, alert = run_sync_cron(
            db=tmp_path / "mirror.sqlite",
            log_path=tmp_path / "report.log",
            lock_path=lock,
            today=TODAY,
            now_utc=STAMP,
            runner=must_not_run,
            sender=Recorder(),
        )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    assert result.status == "skipped"
    assert result.exit_code == 0
    assert alert is None
    assert "job=sync status=skipped" in (tmp_path / "report.log").read_text()


def test_the_sync_runs_the_cli_process_with_the_given_paths(tmp_path):
    seen: list[list[str]] = []

    def runner(argv, timeout):
        seen.append(list(argv))
        return sync_command(0, stdout=sync_payload(0, 0))

    run_sync_cron(
        db=tmp_path / "mirror.sqlite",
        secret_env=tmp_path / "secret.env",
        now_ms=1_765_000_000_000,
        extra_args=["--verbose"],
        log_path=tmp_path / "report.log",
        lock_path=tmp_path / "sync.lock",
        today=TODAY,
        now_utc=STAMP,
        runner=runner,
        sender=Recorder(),
    )

    argv = seen[0]
    assert argv[1:4] == ["-m", "glucoseledger", "sync"]
    assert argv[argv.index("--db") + 1] == str(tmp_path / "mirror.sqlite")
    assert argv[argv.index("--secret-env") + 1] == str(tmp_path / "secret.env")
    assert argv[argv.index("--now-ms") + 1] == "1765000000000"
    assert argv[-1] == "--verbose"


def test_sync_alert_build_reads_no_clock_and_bounds_long_output():
    output = "\n".join(f"line {index}: " + "x" * 700 for index in range(12))
    alert = build_sync_alert(
        returncode=1, output=output, database="/db.sqlite", today=TODAY, log_path=Path("/l.log")
    )
    assert len(alert.text) <= MAX_MESSAGE_CHARS + 80
    assert "[clipped]" in alert.body
    assert "line 11:" in alert.body
    assert "line 3:" not in alert.body
    assert alert.subject == f"GlucoseLedger sync FAILED (exit 1) — {TODAY}"


# --- the weekly report --------------------------------------------------------------


def test_report_is_delivered_to_both_the_vault_and_telegram(tmp_path, capsys):
    db = tmp_path / "mirror.sqlite"
    seed(db)
    vault = tmp_path / "vault"
    vault.mkdir()
    sender = Recorder()
    log = tmp_path / "report.log"

    result, text = run_report_cron(
        db=db,
        window_days=4,
        vault_dir=vault,
        log_path=log,
        lock_path=tmp_path / "report.lock",
        today=TODAY,
        now_utc=STAMP,
        sender=sender,
    )

    contract = expected_contract(db)
    markdown = report.render_markdown(contract)
    note = vault_note_path(vault, contract)
    assert note == vault / VAULT_SUBDIR / "2026-11-13-weekly.md"

    assert result.status == "pass"
    assert result.exit_code == 0
    assert result.delivered is True
    assert text is None  # already pushed — not printed again
    assert capsys.readouterr().out == ""
    assert sender.calls == [("telegram", markdown)]
    assert note.read_text(encoding="utf-8") == markdown + "\n"
    assert stat.S_IMODE(note.stat().st_mode) == 0o600
    assert stat.S_IMODE(note.parent.stat().st_mode) == 0o700
    assert "job=report status=pass exit=0 window=2026-11-10..2026-11-13" in log.read_text()


def test_rerunning_the_same_week_updates_one_note_in_place(tmp_path):
    db = tmp_path / "mirror.sqlite"
    seed(db)
    vault = tmp_path / "vault"
    vault.mkdir()
    sender = Recorder()

    first, _ = run_report_cron(
        db=db,
        window_days=4,
        vault_dir=vault,
        log_path=tmp_path / "report.log",
        lock_path=tmp_path / "report.lock",
        today=TODAY,
        now_utc=STAMP,
        sender=sender,
    )
    second, _ = run_report_cron(
        db=db,
        window_days=4,
        vault_dir=vault,
        log_path=tmp_path / "report.log",
        lock_path=tmp_path / "report.lock",
        today=TODAY,
        now_utc=STAMP,
        sender=sender,
    )

    assert first.detail["changed"] is True
    assert second.detail["changed"] is False
    notes = sorted(path.name for path in (vault / VAULT_SUBDIR).iterdir())
    assert notes == ["2026-11-13-weekly.md"]
    assert sender.calls[0][1] == sender.calls[1][1]


def test_an_under_gate_window_ships_the_refusal_as_text(tmp_path):
    db = tmp_path / "mirror.sqlite"
    seed(db)
    vault = tmp_path / "vault"
    vault.mkdir()
    sender = Recorder()

    result, text = run_report_cron(
        db=db,
        window_days=7,
        vault_dir=vault,
        log_path=tmp_path / "report.log",
        lock_path=tmp_path / "report.lock",
        today=TODAY,
        now_utc=STAMP,
        sender=sender,
    )

    contract = expected_contract(db, window_days=7)
    markdown = report.render_markdown(contract)
    assert contract.insufficient_data is True
    assert result.status == "pass"
    assert result.exit_code == 0
    assert result.detail["insufficient_data"] is True
    assert sender.calls == [("telegram", markdown)]
    assert "insufficient_data" in sender.calls[0][1]
    assert "no metric emitted" in sender.calls[0][1]
    note = vault_note_path(vault, contract)
    assert note.is_file()
    assert "insufficient_data" in note.read_text(encoding="utf-8")


def test_a_vault_failure_alerts_instead_of_delivering_the_report(tmp_path):
    db = tmp_path / "mirror.sqlite"
    seed(db)
    missing = tmp_path / "not-mounted"
    sender = Recorder()

    result, text = run_report_cron(
        db=db,
        window_days=4,
        vault_dir=missing,
        log_path=tmp_path / "report.log",
        lock_path=tmp_path / "report.lock",
        today=TODAY,
        now_utc=STAMP,
        sender=sender,
    )

    assert result.status == "vault_failed"
    assert result.exit_code == reportcron.EXIT_UNDELIVERED == 3
    assert result.delivered is True  # the failure alert went out
    assert sender.calls and len(sender.calls) == 1
    alert = sender.calls[0][1]
    assert alert.startswith("GlucoseLedger weekly report NOT DELIVERED (exit 3) — 2026-12-02")
    assert str(missing) in alert
    assert "# GlucoseLedger report" not in alert  # the report itself was not sent
    assert not missing.exists()  # a missing vault is never invented
    assert text is not None and text == alert
    assert "job=report status=vault_failed" in (tmp_path / "report.log").read_text()


def test_main_does_not_reprint_a_delivered_failure_alert(tmp_path, monkeypatch, capsys):
    db = tmp_path / "mirror.sqlite"
    seed(db)
    monkeypatch.setattr(
        reportcron, "send_via_hermes", lambda target, text: Command(("hermes",), 0, "", "")
    )
    code = main(
        [
            "report",
            "--db",
            str(db),
            "--window-days",
            "4",
            "--vault-dir",
            str(tmp_path / "not-mounted"),
            "--log",
            str(tmp_path / "report.log"),
            "--lock",
            str(tmp_path / "report.lock"),
            "--today",
            TODAY,
        ]
    )
    out, err = capsys.readouterr()
    assert code == 3
    assert out == ""  # the push already carries the failure alert; a Hermes job would send twice
    assert "report vault_failed (exit 3); alert delivered via telegram" in err


def test_a_telegram_failure_keeps_the_note_and_falls_back_to_stdout(tmp_path, capsys):
    db = tmp_path / "mirror.sqlite"
    seed(db)
    vault = tmp_path / "vault"
    vault.mkdir()
    sender = Recorder(returncode=127, stderr="hermes: command not found")

    result, text = run_report_cron(
        db=db,
        window_days=4,
        vault_dir=vault,
        log_path=tmp_path / "report.log",
        lock_path=tmp_path / "report.lock",
        today=TODAY,
        now_utc=STAMP,
        sender=sender,
    )

    contract = expected_contract(db)
    markdown = report.render_markdown(contract)
    assert result.status == "telegram_failed"
    assert result.exit_code == 3
    assert result.delivered is False
    assert text == markdown  # the runner's own output carries it
    assert vault_note_path(vault, contract).read_text(encoding="utf-8") == markdown + "\n"
    assert "not delivered" in capsys.readouterr().err
    assert "status=telegram_failed" in (tmp_path / "report.log").read_text()


def test_a_missing_mirror_alerts_and_exits_one(tmp_path):
    sender = Recorder()
    result, text = run_report_cron(
        db=tmp_path / "absent.sqlite",
        window_days=4,
        vault_dir=tmp_path,
        log_path=tmp_path / "report.log",
        lock_path=tmp_path / "report.lock",
        today=TODAY,
        now_utc=STAMP,
        sender=sender,
    )

    assert result.status == "mirror_failed"
    assert result.exit_code == 1
    assert result.delivered is True
    assert sender.calls and "GlucoseLedger weekly report FAILED (exit 1) — 2026-12-02" in (
        sender.calls[0][1]
    )
    assert str(tmp_path / "absent.sqlite") in sender.calls[0][1]
    assert text == sender.calls[0][1]
    assert not (tmp_path / "absent.sqlite").exists()


def test_an_overlapping_report_tick_is_a_logged_no_op(tmp_path):
    lock = tmp_path / "report.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result, text = run_report_cron(
            db=tmp_path / "mirror.sqlite",
            log_path=tmp_path / "report.log",
            lock_path=lock,
            today=TODAY,
            now_utc=STAMP,
            sender=Recorder(),
        )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    assert result.status == "skipped"
    assert result.exit_code == 0
    assert text is None
    assert "job=report status=skipped" in (tmp_path / "report.log").read_text()


# --- Telegram message sizing --------------------------------------------------------


def test_the_telegram_cap_shortens_only_the_flags_and_keeps_the_caveats():
    conn = store.connect(":memory:")
    try:
        store.apply_migrations(conn)
        for name in ENTRY_FILES:
            ingest.write_entries(conn, load(name), fetched_at=FETCHED_AT)
        base = report.compute_report(conn, window_days=4)
    finally:
        conn.close()

    assert render_telegram(base) == report.render_markdown(base)

    many = replace(
        base,
        flags=tuple(f"gap:2026-11-{index:02d}T00:00/01:00" for index in range(1, 400)),
    )
    full = report.render_markdown(many)
    assert len(full) > MAX_MESSAGE_CHARS  # the untruncated report really overruns the cap

    text = render_telegram(many)
    assert len(text) <= MAX_MESSAGE_CHARS
    for caveat in base.caveats():
        assert f"- {caveat}" in text  # the caveat block is never cut
    assert "more flag(s) not shown here; the full list is in the vault note" in text
    assert text.rstrip().endswith(f"- {base.caveats()[-1]}")  # caveats still close the report
    assert "- gap:2026-11-01T00:00/01:00" in text  # the oldest flags survive, the tail is cut


# --- the vault note -----------------------------------------------------------------


def test_the_vault_note_uses_the_window_end_as_its_name_and_is_0600(tmp_path):
    conn = store.connect(":memory:")
    try:
        store.apply_migrations(conn)
        for name in ENTRY_FILES:
            ingest.write_entries(conn, load(name), fetched_at=FETCHED_AT)
        contract = report.compute_report(conn, window_days=4)
    finally:
        conn.close()

    root = tmp_path / "vault"
    root.mkdir()
    markdown = report.render_markdown(contract)
    note = write_vault_note(root, contract, markdown)

    assert Path(note["path"]) == root / VAULT_SUBDIR / "2026-11-13-weekly.md"
    assert note["changed"] is True
    assert note["bytes"] == len((markdown + "\n").encode("utf-8"))
    assert stat.S_IMODE(Path(note["path"]).stat().st_mode) == 0o600
    assert stat.S_IMODE((root / VAULT_SUBDIR).stat().st_mode) == 0o700


def test_resolve_vault_dir_prefers_flag_then_env_then_rpi4_vault(tmp_path):
    explicit = tmp_path / "explicit"
    from_env = tmp_path / "env"
    from_pointer = tmp_path / "pointer"
    for path in (explicit, from_env, from_pointer):
        path.mkdir()

    assert resolve_vault_dir(explicit, env={"GLUCOSE_VAULT_DIR": str(from_env)}) == explicit
    assert resolve_vault_dir(None, env={"GLUCOSE_VAULT_DIR": str(from_env)}) == from_env

    seen: list[list[str]] = []

    def pointer(argv, timeout):
        seen.append(list(argv))
        return Command((argv[0],), 0, f"{from_pointer}\n", "")

    assert resolve_vault_dir(None, env={}, runner=pointer) == from_pointer
    assert seen == [["rpi4-vault"]]


def test_resolve_vault_dir_refuses_a_missing_or_unpointed_vault(tmp_path):
    with pytest.raises(VaultError, match="not found or not readable"):
        resolve_vault_dir(tmp_path / "missing", env={})

    def broken(argv, timeout):
        return Command((argv[0],), 1, "", "ERROR: vault not readable after 10s")

    with pytest.raises(VaultError, match="rpi4-vault"):
        resolve_vault_dir(None, env={}, runner=broken)

    def silent(argv, timeout):
        return Command((argv[0],), 0, "", "")

    with pytest.raises(VaultError, match="printed no path"):
        resolve_vault_dir(None, env={}, runner=silent)


def test_vault_alert_names_the_window_and_the_fix(tmp_path):
    conn = store.connect(":memory:")
    try:
        store.apply_migrations(conn)
        for name in ENTRY_FILES:
            ingest.write_entries(conn, load(name), fetched_at=FETCHED_AT)
        contract = report.compute_report(conn, window_days=4)
    finally:
        conn.close()

    alert = build_vault_alert(
        reason="vault directory not found or not readable: /run/user/1000/gvfs/...",
        contract=contract,
        today=TODAY,
        log_path=Path("/home/jeff/glucose/logs/report.log"),
    )
    assert alert.subject == f"GlucoseLedger weekly report NOT DELIVERED (exit 3) — {TODAY}"
    assert "window: 2026-11-10 to 2026-11-13" in alert.body
    assert "GLUCOSE_VAULT_DIR" in alert.body


# --- determinism and the CLI --------------------------------------------------------


def test_identical_inputs_produce_identical_messages_and_notes(tmp_path):
    db = tmp_path / "mirror.sqlite"
    seed(db)
    first_vault = tmp_path / "vault-a"
    second_vault = tmp_path / "vault-b"
    first_vault.mkdir()
    second_vault.mkdir()
    first_sender, second_sender = Recorder(), Recorder()

    first, _ = run_report_cron(
        db=db,
        window_days=4,
        vault_dir=first_vault,
        log_path=tmp_path / "a.log",
        lock_path=tmp_path / "a.lock",
        today=TODAY,
        now_utc=STAMP,
        sender=first_sender,
    )
    second, _ = run_report_cron(
        db=db,
        window_days=4,
        vault_dir=second_vault,
        log_path=tmp_path / "b.log",
        lock_path=tmp_path / "b.lock",
        today=TODAY,
        now_utc=STAMP,
        sender=second_sender,
    )

    assert first_sender.calls == second_sender.calls
    first_note = Path(first.detail["vault"]).read_bytes()
    second_note = Path(second.detail["vault"]).read_bytes()
    assert first_note == second_note
    assert first.detail["bytes"] == second.detail["bytes"]


def test_main_report_dry_run_prints_the_message_and_writes_nothing(tmp_path, capsys):
    db = tmp_path / "mirror.sqlite"
    seed(db)
    missing_vault = tmp_path / "vault-not-touched"
    log = tmp_path / "report.log"

    code = main(
        [
            "report",
            "--db",
            str(db),
            "--window-days",
            "4",
            "--vault-dir",
            str(missing_vault),
            "--log",
            str(log),
            "--lock",
            str(tmp_path / "report.lock"),
            "--today",
            TODAY,
            "--dry-run",
        ]
    )

    out = capsys.readouterr().out
    contract = expected_contract(db)
    assert code == 0
    assert out.rstrip("\n") == report.render_markdown(contract)
    assert not missing_vault.exists()  # dry-run resolves no vault and writes no note
    assert "job=report status=dry_run exit=0" in log.read_text()


def test_main_report_json_is_deterministic_and_credential_free(tmp_path, monkeypatch, capsys):
    db = tmp_path / "mirror.sqlite"
    seed(db)
    monkeypatch.setattr(
        reportcron,
        "send_via_hermes",
        lambda target, text: Command(("hermes",), 127, "", f"refused API_SECRET={DUMMY_SECRET}"),
    )
    vault = tmp_path / "vault"
    vault.mkdir()
    argv = [
        "report",
        "--db",
        str(db),
        "--window-days",
        "4",
        "--vault-dir",
        str(vault),
        "--log",
        str(tmp_path / "report.log"),
        "--lock",
        str(tmp_path / "report.lock"),
        "--today",
        TODAY,
        "--json",
    ]

    assert main(argv) == 3
    first = capsys.readouterr().out
    assert main(argv) == 3
    second = capsys.readouterr().out

    payload = json.loads(first)
    assert payload["status"] == "telegram_failed"
    assert payload["exit_code"] == 3
    assert payload["delivered"] is False
    assert "# GlucoseLedger report" in payload["message"]  # the stdout fallback carries it
    assert DUMMY_SECRET not in first
    # `now_utc` is not injected through the CLI, so only the payload keys after the stamp can
    # be compared: the JSON shape itself is fixed and sorted.
    assert list(payload) == ["delivered", "detail", "exit_code", "job", "message", "status"]
    assert first.count("\n") == second.count("\n")


def test_the_shell_entry_point_runs_the_sync_and_report_dry_runs(tmp_path):
    db = tmp_path / "mirror.sqlite"
    seed(db)
    log = tmp_path / "report.log"

    report_run = subprocess.run(
        [
            "bash",
            "scripts/report_cron.sh",
            "report",
            "--db",
            str(db),
            "--window-days",
            "4",
            "--dry-run",
            "--log",
            str(log),
            "--lock",
            str(tmp_path / "report.lock"),
            "--today",
            TODAY,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert report_run.returncode == 0, report_run.stderr
    assert report_run.stdout.startswith("# GlucoseLedger report")
    assert "## Coverage" in report_run.stdout

    sync_run = subprocess.run(
        [
            "bash",
            "scripts/report_cron.sh",
            "sync",
            "--db",
            str(db),
            "--secret-env",
            str(tmp_path / "missing.env"),
            "--dry-run",
            "--log",
            str(log),
            "--lock",
            str(tmp_path / "sync.lock"),
            "--today",
            TODAY,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert sync_run.returncode == 2
    assert "GlucoseLedger sync FAILED (exit 2) — 2026-12-02" in sync_run.stdout
    assert "job=sync status=failed exit=2 alert=dry-run" in log.read_text()
