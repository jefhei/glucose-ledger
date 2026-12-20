"""M5-T5 — the ``insufficient_data`` path, exercised end to end with a fixture.

BUILD_PLAN M5-T5: *"Exercise the insufficient_data path end-to-end with a fixture, and
prove it ships as text rather than a silent skip."* The gate itself is pinned by M4-T3 and
the report's refusal by M5-T1; what this module adds is the whole chain in one run, on the
fixture built for it (``entries_sparse_day.json``, 2026-11-14):

  Nightscout-shaped JSON -> SQLite mirror (the real ``ingest.write_entries``)
    -> ``python -m glucoseledger.report`` (real CLI, markdown + JSON)
    -> ``python -m glucoseledger.reportcron report`` (real CLI, dry-run and delivered)
    -> the vault note on disk + the exact bytes handed to ``hermes send`` on stdin.

What is pinned, each against the fixture rather than against the module:

* **The fixture refuses by coverage alone.** 192 of 288 readings present = 66.7 %, under the
  70 % floor, while n = 192 is far above the 12-reading floor — so the refusal names
  ``coverage_below_min`` and nothing else. The hole 07:55 -> 16:00 is a hole: one gap is
  counted, no row is added, no metric is computed.
* **The report CLI prints the refusal as text.** Exit 0, non-empty markdown, coverage
  first, the refusal line naming the reason, every metric field ``null`` in the JSON, and
  no number line anywhere in the markdown.
* **The cron CLI ships it to both destinations and is not a silent skip.** ``--dry-run``
  prints the refusal on stdout; a real run writes the ``0600`` vault note
  ``2026-11-14-weekly.md`` and pipes the same markdown to ``hermes send --to telegram``
  (a fake ``hermes`` on ``PATH`` records stdin), logs ``status=pass`` — not ``skipped`` —
  and exits 0.
* **An empty mirror is refused in text too** — the other end of the same path: a migrated
  mirror with no rows delivers ``no-readings-weekly.md`` and the refusal text, never a
  silent skip.
* **The refusal is still not a number's neighbour.** A window ending past the last reading
  keeps the dark day in the denominator (33.3 % coverage), refuses, and the delivered text
  says so.

No test messages a real chat: delivery goes through an injected recorder or a fake
``hermes`` script in ``tmp_path``. No clock is read: ``today`` and ``now_utc`` are passed.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

from glucoseledger import gate, ingest, report, reportcron, store
from glucoseledger.reportcron import VAULT_SUBDIR, run_report_cron, vault_note_path
from glucoseledger.stackctl import Command

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
FETCHED_AT = 1_765_000_000_000
TODAY = "2026-12-02"
STAMP = "2026-12-02T04:00:00Z"

SPARSE = "entries_sparse_day.json"
SPARSE_DAY = "2026-11-14"

METRIC_FIELDS = ("mean", "tir_pct", "below_pct", "above_pct", "cv_pct", "gmi_pct")


# --- harness ------------------------------------------------------------------------


def load(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def sparse_seed(path: Path) -> None:
    """A mirror holding only the sparse fixture day, written by the real ingest path."""
    conn = store.connect(path)
    try:
        store.apply_migrations(conn)
        result = ingest.write_entries(conn, load(SPARSE), fetched_at=FETCHED_AT)
    finally:
        conn.close()
    assert result.inserted == 192, "the sparse fixture must land as its 192 rows"


def empty_seed(path: Path) -> None:
    """A migrated mirror with no readings at all."""
    conn = store.connect(path)
    try:
        store.apply_migrations(conn)
    finally:
        conn.close()


def compute(path: Path, **kwargs) -> report.ReportContract:
    conn = store.connect(path, create_parents=False)
    try:
        return report.compute_report(conn, **kwargs)
    finally:
        conn.close()


def run_module(module: str, args: list[str], *, env: dict[str, str] | None = None):
    """Run ``python -m <module>`` in a subprocess — the same entry point a human runs."""
    environment = dict(os.environ if env is None else env)
    environment["PYTHONPATH"] = (
        str(REPO_ROOT / "src") + os.pathsep + environment.get("PYTHONPATH", "")
    )
    return subprocess.run(
        [sys.executable, "-m", module, *args],
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
    )


class Recorder:
    """A sender that records instead of sending."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, target: str, text: str) -> Command:
        self.calls.append((target, text))
        return Command(("hermes", "send"), 0, "", "")


def install_fake_hermes(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A ``hermes`` on ``PATH`` that records argv and stdin to files and exits 0."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    args_out = tmp_path / "hermes.args"
    body_out = tmp_path / "hermes.body"
    script = bin_dir / "hermes"
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" > "{args_out}"\n'
        f'cat > "{body_out}"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return bin_dir, args_out, body_out


def assert_refusal_markdown(markdown: str, *, coverage: str = "66.7%") -> None:
    """The text-shape of a refusal: coverage first, the refusal line, no number line."""
    assert markdown.startswith("# GlucoseLedger report\n")
    assert f"Coverage: {coverage}" in markdown
    assert "insufficient_data: no metric emitted for this window" in markdown
    assert "## Coverage" in markdown and "## Flags" in markdown and "## Caveats" in markdown
    assert markdown.index("## Coverage") < markdown.index("## Metrics") < markdown.index(
        "## Flags"
    ) < markdown.index("## Caveats")
    for absent in ("Mean:", "Time in range", "Below 70", "Above 180", "CV:", "GMI:"):
        assert absent not in markdown, f"a number line leaked into a refused report: {absent}"


# --- the fixture in the mirror ------------------------------------------------------


def test_sparse_day_refuses_by_coverage_alone_and_fills_no_hole(tmp_path):
    db = tmp_path / "mirror.sqlite"
    sparse_seed(db)
    contract = compute(db, window_days=1)

    rows = load(SPARSE)
    present = len(rows)
    assert present == 192
    assert contract.window_days == 1
    assert contract.window_start == contract.window_end == SPARSE_DAY
    assert contract.n_entries == present
    assert contract.n_analysed == present  # nothing flagged; no reading was dropped
    assert contract.n_excluded == 0
    assert contract.coverage_pct == round(100.0 * present / 288, 1) == 66.7
    assert contract.coverage_pct < gate.MIN_COVERAGE_PCT
    assert contract.n_analysed >= gate.MIN_N, "coverage is the only failing half"
    assert contract.insufficient_data is True
    assert contract.reasons == (gate.COVERAGE_REASON,) == ("coverage_below_min",)
    for field_name in METRIC_FIELDS:
        assert getattr(contract, field_name) is None, field_name

    # The 8-hour hole is reported as a gap, and the mirror holds no invented row inside it.
    assert contract.gap_count == 1
    assert contract.flags == (f"gap:{SPARSE_DAY}T07:55/16:00",)
    conn = store.connect(db, create_parents=False)
    try:
        count = conn.execute("SELECT COUNT(*) FROM entries_raw").fetchone()[0]
        inside = conn.execute(
            "SELECT COUNT(*) FROM entries_raw WHERE date > ? AND date < ?",
            (
                next(row["date"] for row in rows if row["dateString"][11:16] == "07:55"),
                next(row["date"] for row in rows if row["dateString"][11:16] == "16:00"),
            ),
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 192
    assert inside == 0, "a row was fabricated inside the hole"


# --- the report CLI -----------------------------------------------------------------


def test_report_cli_prints_the_refusal_as_markdown_and_as_json(tmp_path):
    db = tmp_path / "mirror.sqlite"
    sparse_seed(db)
    contract = compute(db, window_days=1)

    markdown_run = run_module("glucoseledger.report", ["--db", str(db), "--window-days", "1"])
    assert markdown_run.returncode == 0, markdown_run.stderr
    assert markdown_run.stdout == report.render_markdown(contract) + "\n"
    assert_refusal_markdown(markdown_run.stdout)
    assert "coverage_below_min" in markdown_run.stdout

    json_run = run_module(
        "glucoseledger.report", ["--db", str(db), "--window-days", "1", "--format", "json"]
    )
    assert json_run.returncode == 0, json_run.stderr
    payload = json.loads(json_run.stdout)
    body = payload["report"]
    assert payload["code_version"] == store.CODE_VERSION
    assert body["insufficient_data"] is True
    assert body["reasons"] == ["coverage_below_min"]
    assert body["coverage_pct"] == 66.7
    assert body["n_analysed"] == 192
    assert body["flags"] == [f"gap:{SPARSE_DAY}T07:55/16:00"]
    for field_name in METRIC_FIELDS:
        assert body[field_name] is None, field_name
    assert any("no metric is emitted" in line for line in body["caveats"])


# --- the cron CLI: dry-run is the local harness -------------------------------------


def test_reportcron_dry_run_prints_the_refusal_and_writes_nothing(tmp_path):
    db = tmp_path / "mirror.sqlite"
    sparse_seed(db)
    contract = compute(db, window_days=1)
    markdown = report.render_markdown(contract)

    run = run_module(
        "glucoseledger.reportcron",
        [
            "report",
            "--db",
            str(db),
            "--window-days",
            "1",
            "--log",
            str(tmp_path / "report.log"),
            "--lock",
            str(tmp_path / "report.lock"),
            "--today",
            TODAY,
            "--dry-run",
        ],
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout == markdown + "\n"
    assert_refusal_markdown(run.stdout)
    assert not (tmp_path / "vault").exists(), "a dry run must not create a vault"

    log = (tmp_path / "report.log").read_text(encoding="utf-8")
    assert "job=report status=dry_run exit=0" in log
    assert "status=skipped" not in log

    json_run = run_module(
        "glucoseledger.reportcron",
        [
            "report",
            "--db",
            str(db),
            "--window-days",
            "1",
            "--log",
            str(tmp_path / "report.log"),
            "--lock",
            str(tmp_path / "report.lock"),
            "--today",
            TODAY,
            "--dry-run",
            "--json",
        ],
    )
    assert json_run.returncode == 0, json_run.stderr
    payload = json.loads(json_run.stdout)
    assert payload["status"] == "dry_run"
    assert payload["exit_code"] == 0
    assert payload["detail"]["insufficient_data"] is True
    assert payload["detail"]["window"] == f"{SPARSE_DAY}..{SPARSE_DAY}"
    assert payload["message"] == markdown


# --- the cron CLI: delivered for real, against a fake hermes -------------------------


def test_reportcron_cli_ships_the_refusal_to_vault_and_telegram_text(tmp_path):
    """Both destinations receive the refusal text; the run is not a silent skip."""
    db = tmp_path / "mirror.sqlite"
    sparse_seed(db)
    vault = tmp_path / "vault"
    vault.mkdir()
    log = tmp_path / "report.log"
    lock = tmp_path / "report.lock"
    bin_dir, args_out, body_out = install_fake_hermes(tmp_path)

    env = dict(os.environ)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    run = run_module(
        "glucoseledger.reportcron",
        [
            "report",
            "--db",
            str(db),
            "--window-days",
            "1",
            "--vault-dir",
            str(vault),
            "--log",
            str(log),
            "--lock",
            str(lock),
            "--to",
            "telegram",
            "--today",
            TODAY,
        ],
        env=env,
    )

    contract = compute(db, window_days=1)
    markdown = report.render_markdown(contract)
    assert contract.insufficient_data is True

    assert run.returncode == 0, run.stderr
    assert run.stdout == "", (
        "a clean delivery is silent on stdout; the text went to the destinations"
    )

    # Destination 1: the vault note, 0600 in a 0700 folder, holding the refusal markdown.
    note = vault_note_path(vault, contract)
    assert note == vault / VAULT_SUBDIR / f"{SPARSE_DAY}-weekly.md"
    assert note.is_file()
    assert note.read_text(encoding="utf-8") == markdown + "\n"
    assert_refusal_markdown(note.read_text(encoding="utf-8"))
    assert stat.S_IMODE(note.stat().st_mode) == 0o600
    assert stat.S_IMODE(note.parent.stat().st_mode) == 0o700
    assert sorted(path.name for path in (vault / VAULT_SUBDIR).iterdir()) == [
        f"{SPARSE_DAY}-weekly.md"
    ]

    # Destination 2: hermes send --to telegram, body in on stdin.
    assert args_out.read_text(encoding="utf-8").strip() == "send --to telegram --quiet"
    telegram_text = body_out.read_text(encoding="utf-8")
    assert telegram_text == markdown
    assert_refusal_markdown(telegram_text)

    # The run recorded itself as a pass — never as skipped — and named the refusal.
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert "job=report status=pass exit=0" in lines[0]
    assert f"window={SPARSE_DAY}..{SPARSE_DAY}" in lines[0]
    assert "status=skipped" not in lines[0]


def test_run_report_cron_delivers_the_refusal_twice_without_duplicate_notes(tmp_path):
    """Re-running the same week is idempotent: one note, same bytes, still delivered."""
    db = tmp_path / "mirror.sqlite"
    sparse_seed(db)
    vault = tmp_path / "vault"
    vault.mkdir()
    sender = Recorder()
    kwargs = dict(
        db=db,
        window_days=1,
        vault_dir=vault,
        log_path=tmp_path / "report.log",
        lock_path=tmp_path / "report.lock",
        today=TODAY,
        now_utc=STAMP,
        sender=sender,
    )

    first, first_text = run_report_cron(**kwargs)
    second, second_text = run_report_cron(**kwargs)

    contract = compute(db, window_days=1)
    markdown = report.render_markdown(contract)
    for result in (first, second):
        assert result.status == "pass"
        assert result.exit_code == 0
        assert result.delivered is True
        assert result.detail["insufficient_data"] is True
    assert first_text is None and second_text is None, "a delivered report is not re-printed"
    assert first.detail["changed"] is True
    assert second.detail["changed"] is False
    assert sender.calls == [("telegram", markdown), ("telegram", markdown)]
    assert sorted(path.name for path in (vault / VAULT_SUBDIR).iterdir()) == [
        f"{SPARSE_DAY}-weekly.md"
    ]


# --- the other insufficient shapes, through the same delivery path -------------------


def test_an_empty_mirror_ships_a_refusal_note_and_message(tmp_path):
    db = tmp_path / "mirror.sqlite"
    empty_seed(db)
    vault = tmp_path / "vault"
    vault.mkdir()
    sender = Recorder()

    result, text = run_report_cron(
        db=db,
        vault_dir=vault,
        log_path=tmp_path / "report.log",
        lock_path=tmp_path / "report.lock",
        today=TODAY,
        now_utc=STAMP,
        sender=sender,
    )

    contract = compute(db)
    markdown = report.render_markdown(contract)
    assert contract.insufficient_data is True
    assert contract.window_start is None
    assert result.status == "pass" and result.exit_code == 0
    assert result.detail["insufficient_data"] is True
    assert text is None
    assert sender.calls == [("telegram", markdown)]
    assert "no readings in the mirror" in sender.calls[0][1]
    assert "insufficient_data" in sender.calls[0][1]
    assert "Mean:" not in sender.calls[0][1]

    note = vault / VAULT_SUBDIR / "no-readings-weekly.md"
    assert note.is_file()
    assert note.read_text(encoding="utf-8") == markdown + "\n"
    assert "no readings in the mirror" in note.read_text(encoding="utf-8")


def test_a_window_ending_past_the_last_reading_keeps_the_dark_day_and_ships_text(tmp_path):
    db = tmp_path / "mirror.sqlite"
    sparse_seed(db)
    vault = tmp_path / "vault"
    vault.mkdir()
    sender = Recorder()

    result, text = run_report_cron(
        db=db,
        window_days=2,
        end_date="2026-11-15",
        vault_dir=vault,
        log_path=tmp_path / "report.log",
        lock_path=tmp_path / "report.lock",
        today=TODAY,
        now_utc=STAMP,
        sender=sender,
    )

    contract = compute(db, window_days=2, end_date="2026-11-15")
    assert contract.window_start == SPARSE_DAY and contract.window_end == "2026-11-15"
    assert contract.coverage_pct == 33.3  # 192 of 576: the dark day stays in the denominator
    assert contract.insufficient_data is True
    assert contract.reasons == ("coverage_below_min",)
    assert result.status == "pass" and result.exit_code == 0
    assert text is None

    delivered = sender.calls[0][1]
    assert delivered == report.render_markdown(contract)
    assert "33.3%" in delivered
    assert "reasons: coverage_below_min" in delivered
    assert "no metric emitted" in delivered
    assert_refusal_markdown(delivered, coverage="33.3%")
    note = vault_note_path(vault, contract)
    assert note == vault / VAULT_SUBDIR / "2026-11-15-weekly.md"
    assert note.read_text(encoding="utf-8") == delivered + "\n"
    assert "status=pass" in (tmp_path / "report.log").read_text(encoding="utf-8")


def test_a_refused_report_carries_no_metric_keys_in_the_json_contract(tmp_path):
    """The contract JSON for the sparse day: the gate, the refusal, no numbers."""
    db = tmp_path / "mirror.sqlite"
    sparse_seed(db)
    contract = compute(db, window_days=1)
    payload = contract.as_json()

    assert payload["insufficient_data"] is True
    assert payload["reasons"] == ["coverage_below_min"]
    assert payload["coverage_pct"] == 66.7
    for field_name in METRIC_FIELDS:
        assert payload[field_name] is None, field_name
    # The report is still complete: coverage, counts, gaps, flags, caveats all present.
    assert payload["n_entries"] == 192
    assert payload["gap_count"] == 1
    assert payload["flags"] == [f"gap:{SPARSE_DAY}T07:55/16:00"]
    assert payload["caveat_version"] == report.CAVEAT_VERSION
    assert any("closed" in line and "coverage_below_min" in line for line in payload["caveats"])
    assert reportcron.render_telegram(contract) == report.render_markdown(contract)
