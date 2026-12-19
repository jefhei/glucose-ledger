"""M5-T4 — banned-phrase wording test over the rendered report.

BUILD_PLAN M5-T4, PRD task T27 and PRD §Closed-World Invariants ``[review]`` ("Report
wording describes the series, never prescribes behaviour"). The guard is
:mod:`glucoseledger.wording`; what is pinned here, each as an independent assertion over
the bytes a human would actually read:

* **Every rendered branch is clean** — the sufficient four-day window, the refused seven-day
  window (``insufficient_data``), a dark window past the last reading, and the empty mirror.
  Markdown, the caveat block and the JSON contract are each scanned; the refusal branches
  really do render text (so a clean scan cannot come from empty output).
* **The delivered bytes are clean** — the vault note read back from disk and the Telegram
  body the cron would push, including the trimmed-flags variant when a week has too many
  flags for the chat cap, and the CLI's own markdown and JSON stdout.
* **The scanner is not vacuous** — at least one sentence per category trips it, and the
  category set in the test is the category set the module defines.
* **Whole words, not innocent substrings** — domain vocabulary that is data rather than
  judgement (``Meal Bolus``, ``compression_suspect``, "treatment decision", ``normaliser``,
  ``goodwill``) is allowed; there is no need to purge the report's own vocabulary.
* **Located and deterministic** — a violation names its line and category, and two scans of
  the same text are identical.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from glucoseledger import ingest, report, reportcron, store, wording
from glucoseledger.backupcron import MAX_MESSAGE_CHARS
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


# --- harness ------------------------------------------------------------------------


def load(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def seed(conn) -> None:
    store.apply_migrations(conn)
    for name in ENTRY_FILES:
        ingest.write_entries(conn, load(name), fetched_at=FETCHED_AT)
    for name in TREATMENT_FILES:
        rows = [{**row, "carbs": row.get("carbs")} for row in load(name)]
        ingest.write_treatments(conn, rows, fetched_at=FETCHED_AT)


def seed_file(path: Path) -> None:
    conn = store.connect(path)
    try:
        seed(conn)
    finally:
        conn.close()


def contract_for(*, window_days: int = 4, end_date: str | None = None):
    conn = store.connect(":memory:")
    try:
        seed(conn)
        return report.compute_report(conn, window_days=window_days, end_date=end_date)
    finally:
        conn.close()


class Recorder:
    """A sender that records the message instead of sending it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, target: str, text: str) -> Command:
        self.calls.append((target, text))
        return Command(("hermes", "send"), 0, "", "")


def assert_descriptive(label: str, text: str) -> None:
    violations = wording.scan(text)
    assert not violations, (
        f"banned wording in {label}: " + "; ".join(str(v) for v in violations)
    )
    assert text.strip(), f"{label} rendered no text at all"


# --- every rendered branch of the report ---------------------------------------------


@pytest.mark.parametrize("window_days", [1, 4, 7])
def test_rendered_report_markdown_caveats_and_json_are_descriptive(window_days):
    contract = contract_for(window_days=window_days)
    assert_descriptive(f"markdown window={window_days}", report.render_markdown(contract))
    assert_descriptive(f"caveats window={window_days}", "\n".join(contract.caveats()))
    assert_descriptive(
        f"json window={window_days}",
        json.dumps(contract.as_json(), indent=2, sort_keys=True),
    )


def test_insufficient_data_dark_window_and_empty_mirror_are_descriptive():
    # Refused by coverage: 7 days over the 4 fixture days (52.3 %).
    refused = contract_for(window_days=7)
    assert refused.insufficient_data is True
    refused_md = report.render_markdown(refused)
    assert "insufficient_data" in refused_md and "## Coverage" in refused_md
    assert_descriptive("refused markdown", refused_md)
    assert_descriptive("refused caveats", "\n".join(refused.caveats()))
    assert_descriptive("refused json", json.dumps(refused.as_json(), sort_keys=True))

    # A dark window past the last reading: zero present, gate closed, still rendered.
    dark = contract_for(window_days=2, end_date="2026-11-15")
    assert dark.insufficient_data is True and dark.n_entries == 0
    dark_md = report.render_markdown(dark)
    assert "insufficient_data" in dark_md
    assert_descriptive("dark window markdown", dark_md)
    assert_descriptive("dark window caveats", "\n".join(dark.caveats()))

    # The empty mirror: no window is invented, the refusal still ships as text.
    conn = store.connect(":memory:")
    try:
        store.apply_migrations(conn)
        empty = report.compute_report(conn)
    finally:
        conn.close()
    assert empty.insufficient_data is True and empty.window_start is None
    empty_md = report.render_markdown(empty)
    assert "no readings in the mirror" in empty_md and "insufficient_data" in empty_md
    assert_descriptive("empty mirror markdown", empty_md)
    assert_descriptive("empty mirror caveats", "\n".join(empty.caveats()))
    assert_descriptive("empty mirror json", json.dumps(empty.as_json(), sort_keys=True))


def test_cli_markdown_and_json_stdout_are_descriptive(tmp_path, capsys):
    path = tmp_path / "mirror.sqlite"
    seed_file(path)

    assert report.main(["--db", str(path), "--window-days", "4"]) == 0
    markdown = capsys.readouterr().out
    assert "# GlucoseLedger report" in markdown
    assert_descriptive("cli markdown", markdown)

    assert report.main(["--db", str(path), "--window-days", "4", "--format", "json"]) == 0
    payload = capsys.readouterr().out
    assert json.loads(payload)["action"] == "report"
    assert_descriptive("cli json", payload)


# --- the bytes actually delivered ----------------------------------------------------


def test_vault_note_and_telegram_body_are_descriptive(tmp_path):
    path = tmp_path / "mirror.sqlite"
    seed_file(path)
    vault = tmp_path / "vault"
    vault.mkdir()
    sender = Recorder()

    result, text = reportcron.run_report_cron(
        db=path,
        window_days=4,
        vault_dir=vault,
        log_path=tmp_path / "report.log",
        lock_path=tmp_path / "report.lock",
        today=TODAY,
        now_utc=STAMP,
        sender=sender,
    )

    assert result.status == "pass" and result.delivered is True
    assert text is None  # already pushed; stdout would duplicate it
    assert len(sender.calls) == 1
    target, telegram = sender.calls[0]
    assert target == reportcron.DEFAULT_TARGET
    assert_descriptive("telegram body", telegram)

    note = vault / reportcron.VAULT_SUBDIR / "2026-11-13-weekly.md"
    assert note.is_file()
    assert_descriptive("vault note", note.read_text(encoding="utf-8"))


def test_telegram_body_with_trimmed_flags_is_descriptive():
    base = contract_for(window_days=4)
    many = replace(
        base,
        flags=tuple(f"gap:2026-11-{index:02d}T00:00/01:00" for index in range(1, 400)),
    )
    assert len(report.render_markdown(many)) > MAX_MESSAGE_CHARS

    trimmed = reportcron.render_telegram(many)
    assert len(trimmed) <= MAX_MESSAGE_CHARS
    assert "more flag(s) not shown here; the full list is in the vault note" in trimmed
    assert_descriptive("trimmed telegram body", trimmed)

    assert_descriptive("untrimmed telegram body", reportcron.render_telegram(base))


# --- the scanner itself --------------------------------------------------------------


def test_the_scanner_catches_at_least_one_sentence_per_category():
    assert set(wording.CATEGORIES) == {
        "advice",
        "diagnosis",
        "dosing",
        "evaluation",
        "prediction",
        "alarm",
    }
    assert {phrase.category for phrase in wording.BANNED_PHRASES} == set(wording.CATEGORIES)

    examples = {
        "advice": "You should check the numbers before breakfast.",
        "diagnosis": "This pattern suggests a diagnosis of diabetes.",
        "dosing": "Take insulin before the meal.",
        "evaluation": "That was a good day with bad control.",
        "prediction": "Values will rise tonight.",
        "alarm": "Warning: this is a dangerous risk.",
    }
    assert set(examples) == set(wording.CATEGORIES)
    for category, sentence in examples.items():
        violations = wording.scan(sentence)
        assert violations, f"scanner missed its own {category} example: {sentence!r}"
        assert category in {v.category for v in violations}, (
            f"expected a {category!r} violation for {sentence!r}, got "
            f"{[str(v) for v in violations]}"
        )


def test_plain_descriptive_text_and_domain_vocabulary_pass_the_scanner():
    assert wording.scan("") == ()
    assert wording.scan("Mean: 128.3 mg/dL\nTime in range (70-180 mg/dL): 97.6%") == ()

    # Data vocabulary, not judgement: treatments are rows, `suspect` names a flag, gaps are
    # gaps. None of it may be press-ganged out of the report by this guard.
    domain = (
        "Meals logged: 5 (analysed: 5), Meal Bolus and Carb Correction.\n"
        "- compression_suspect:2026-11-13T02:45/03:20\n"
        "Scope: descriptive statistics of the stored series only; not a medical device, "
        "and not a basis for a treatment decision.\n"
        "Gaps: a gap is reported as a gap; no value is interpolated, forward-filled or "
        "zero-filled."
    )
    assert_descriptive("domain vocabulary", domain)

    # Whole-word matching: innocent words that merely contain a banned stem are ignored.
    innocent = "normaliser goodwill badge consideration renormalized"
    assert wording.scan(innocent) == ()


def test_violations_name_their_line_and_category_and_scan_is_deterministic():
    text = "# GlucoseLedger report\n\nMean: 128.3 mg/dL\nYou should eat less.\n"
    first = wording.scan(text)
    second = wording.scan(text)
    assert first == second
    assert first, "scanner did not flag the planted sentence"
    violation = first[0]
    assert violation.line_number == 4
    assert violation.category == "advice"
    assert violation.matched.lower() == "you should"
    assert "line 4" in str(violation) and "[advice]" in str(violation)
