"""M5-T4 — the wording guard: banned phrases over rendered report text.

BUILD_PLAN M5-T4, PRD task T27 and PRD §Closed-World Invariants ``[review]``: *"Report
wording describes the series, never prescribes behaviour (no 'you should', no dosing, no
risk prediction)"*, and PRD §Data Contracts: TIR/TBR/TAR/CV/GMI *"are descriptive
statistics of a series. They are never labelled good/bad, and never accompanied by
advice."*

The guard is a scanner, not a renderer: :func:`scan` takes the exact bytes a human would
read — the markdown (:func:`glucoseledger.report.render_markdown`), the Telegram body
(:func:`glucoseledger.reportcron.render_telegram`), the caveat block, the JSON contract or
a vault note read back from disk — and returns every match against :data:`BANNED_PHRASES`,
each tagged with the line it sits on and the category it breaks.

Six categories, each a distinct failure mode:

``advice``
    Telling the reader what to do or what to think ("you should", "recommend", "consider",
    "consult", "make sure").
``diagnosis``
    Naming or implying a medical condition ("diagnosis", "diabetes", "hypoglycemia").
``dosing``
    Medication and dose vocabulary ("insulin", "dose", "dosage", "prescription").
``evaluation``
    Judging the series instead of describing it ("good", "bad", "healthy", "normal",
    "excellent", "poor", "spike", "safe").
``prediction``
    Forecasting future values ("predict", "forecast", "expected to", "likely to", "will
    rise", "probability").
``alarm``
    Urgency and hazard framing ("warning", "danger", "risk", "urgent", "emergency").

Patterns match whole words, case-insensitively: ``normal`` must not fire inside
``normaliser``, and ``good`` must not fire inside ``goodwill``. Domain vocabulary that is
*data*, not judgement, is deliberately allowed — ``treatment`` (``Meal Bolus`` / ``Carb
Correction`` / "not a basis for a treatment decision"), ``suspect`` (the
``compression_suspect`` flag name), ``gap`` and ``excluded`` — because the guard exists to
catch advice and labels in rendered prose, not to rename the mirror's own columns.

Nothing here reads a clock, a random source or the environment: the phrase list is a
fixed tuple in a fixed order, regexes are compiled once at import, and :func:`scan`
iterates text in order, so two scans of the same bytes produce the same violations in
the same order.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = [
    "BANNED_PHRASES",
    "CATEGORIES",
    "BannedPhrase",
    "Violation",
    "scan",
]

#: The six ways rendered prose can slip from description into prescription.
CATEGORIES = ("advice", "diagnosis", "dosing", "evaluation", "prediction", "alarm")


@dataclass(frozen=True)
class BannedPhrase:
    """One forbidden pattern, its category and why it is forbidden."""

    category: str
    pattern: str
    explanation: str


@dataclass(frozen=True)
class Violation:
    """One match of a banned phrase, located in the text it was scanned from."""

    line_number: int
    category: str
    pattern: str
    matched: str
    line: str

    def __str__(self) -> str:
        return (
            f"line {self.line_number}: [{self.category}] {self.matched!r} "
            f"matched {self.pattern!r} in {self.line.strip()!r}"
        )


#: Every banned pattern, in a fixed order, grouped by category. Whole-word matches,
#: case-insensitive. A pattern that fires on a legitimate report line is a bug in the
#: code that rendered it (or in this list), never something to paper over in a test.
BANNED_PHRASES: tuple[BannedPhrase, ...] = (
    # --- advice: nothing tells the reader what to do ---------------------------------
    BannedPhrase("advice", r"\byou should\b", "second-person advice"),
    BannedPhrase("advice", r"\byou (need|must|have) to\b", "second-person instruction"),
    BannedPhrase("advice", r"\bshould\b", "prescriptive modal"),
    BannedPhrase("advice", r"\brecommend\w*", "recommendation"),
    BannedPhrase("advice", r"\badvice\b", "explicit advice"),
    BannedPhrase("advice", r"\bconsult\b", "referral instruction"),
    BannedPhrase("advice", r"\bconsider\b", "suggestion"),
    BannedPhrase("advice", r"\btry to\b", "instruction"),
    BannedPhrase("advice", r"\bmake sure\b", "instruction"),
    BannedPhrase("advice", r"\btalk to\b", "referral instruction"),
    BannedPhrase("advice", r"\bcall your\b", "referral instruction"),
    # --- diagnosis: nothing names or implies a medical condition ---------------------
    BannedPhrase("diagnosis", r"\bdiagnos\w*", "diagnosis vocabulary"),
    BannedPhrase("diagnosis", r"\bdiabet\w*", "condition named"),
    BannedPhrase("diagnosis", r"\bhypoglyc\w*", "condition named"),
    BannedPhrase("diagnosis", r"\bhyperglyc\w*", "condition named"),
    BannedPhrase("diagnosis", r"\bdisease\b", "condition named"),
    BannedPhrase("diagnosis", r"\bsymptom\w*", "symptom interpretation"),
    BannedPhrase("diagnosis", r"\bmedical condition\w*", "condition named"),
    # --- dosing: no medication vocabulary --------------------------------------------
    BannedPhrase("dosing", r"\binsulin\b", "medication"),
    BannedPhrase("dosing", r"\bdos(e|es|ed|ing|age)\b", "dose vocabulary"),
    BannedPhrase("dosing", r"\bprescri\w*", "prescription vocabulary"),
    BannedPhrase("dosing", r"\bmedicat\w*", "medication vocabulary"),
    # --- evaluation: describe the series, do not grade it -----------------------------
    BannedPhrase("evaluation", r"\bgood\b", "good/bad label"),
    BannedPhrase("evaluation", r"\bbad\b", "good/bad label"),
    BannedPhrase("evaluation", r"\bhealthy\b", "health judgement"),
    BannedPhrase("evaluation", r"\bunhealthy\b", "health judgement"),
    BannedPhrase("evaluation", r"\bnormal\b", "normal/abnormal label"),
    BannedPhrase("evaluation", r"\babnormal\b", "normal/abnormal label"),
    BannedPhrase("evaluation", r"\bexcellent\b", "quality judgement"),
    BannedPhrase("evaluation", r"\bpoor\b", "quality judgement"),
    BannedPhrase("evaluation", r"\bideal\b", "quality judgement"),
    BannedPhrase("evaluation", r"\bperfect\b", "quality judgement"),
    BannedPhrase("evaluation", r"\bconcerning\b", "judgement"),
    BannedPhrase("evaluation", r"\buncontrolled\b", "judgement"),
    BannedPhrase("evaluation", r"\bwell[- ]controlled\b", "judgement"),
    BannedPhrase("evaluation", r"\bspike\w*", "judgement-laden label"),
    BannedPhrase("evaluation", r"\bsafe\b", "safety claim"),
    BannedPhrase("evaluation", r"\bunsafe\b", "safety claim"),
    # --- prediction: no forecast of future values -------------------------------------
    BannedPhrase("prediction", r"\bpredict\w*", "prediction"),
    BannedPhrase("prediction", r"\bforecast\w*", "forecast"),
    BannedPhrase("prediction", r"\bexpected to\b", "expectation about a future value"),
    BannedPhrase("prediction", r"\blikely to\b", "likelihood claim"),
    BannedPhrase(
        "prediction",
        r"\bwill (rise|fall|drop|spike|increase|decrease)\b",
        "forecast of a future movement",
    ),
    BannedPhrase("prediction", r"\bchance of\b", "probability claim"),
    BannedPhrase("prediction", r"\bprobabilit\w*", "probability claim"),
    # --- alarm: urgency and hazard framing --------------------------------------------
    BannedPhrase("alarm", r"\bwarning\w*", "alarm framing"),
    BannedPhrase("alarm", r"\bdanger\w*", "hazard framing"),
    BannedPhrase("alarm", r"\brisk\w*", "risk framing"),
    BannedPhrase("alarm", r"\burgent\w*", "urgency"),
    BannedPhrase("alarm", r"\bemergency\b", "urgency"),
    BannedPhrase("alarm", r"\bcall 911\b", "emergency instruction"),
    BannedPhrase("alarm", r"\bseek medical\b", "referral instruction"),
)

_COMPILED: tuple[tuple[BannedPhrase, re.Pattern[str]], ...] = tuple(
    (phrase, re.compile(phrase.pattern, re.IGNORECASE)) for phrase in BANNED_PHRASES
)


def scan(text: str) -> tuple[Violation, ...]:
    """Every banned-phrase match in ``text``, in line then phrase-list order.

    Scans line by line so each violation names the line a reader would point at. Empty
    tuple means the text is descriptive only. Deterministic: same text, same result.
    """
    found: list[Violation] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for phrase, regex in _COMPILED:
            for match in regex.finditer(line):
                found.append(
                    Violation(
                        line_number=line_number,
                        category=phrase.category,
                        pattern=phrase.pattern,
                        matched=match.group(0),
                        line=line,
                    )
                )
    return tuple(found)
