"""M7-T2 — the experiment result: per-arm summary, sample-size note, inconclusive branch.

BUILD_PLAN M7-T2, PRD F11 ("result printed with a sample-size warning"). M7-T1 resolves a
pre-registered experiment into enrolled and excluded sessions; this module turns that
:class:`~glucoseledger.experiment.Experiment` into the result a reader sees, without ever
adding a claim the registration did not declare:

* **Per-arm summary from the enrolled sessions only.** Every declared arm gets one summary:
  its enrolled count, the enrolled session ids in chronological order, the pre-declared
  metric values, and descriptive statistics of those values — mean, min, max, and sample
  standard deviation when there are at least two values (NULL otherwise, never zero-filled).
  Excluded sessions never enter a summary; their reasons stay in the runner's session list.
* **The sample-size note is always printed.** A fixed-N N-of-1 design is a small-sample
  design by construction, so every result — complete or inconclusive — carries a note
  rendered from its own fields: how many sessions enrolled of how many were registered,
  what the registered N per arm was, and that no statistical test is computed. It is a
  statement about the sample, not advice and not a label.
* **The inconclusive branch.** A result is ``complete`` only when every arm reached its
  registered ``n_per_arm`` *and* every arm has at least :data:`MIN_ARM_N` enrolled sessions
  (a per-arm spread needs two values; a registered 1-vs-1 design is reported as
  ``arm_below_min_n`` rather than dressed up). Otherwise ``result_status`` is
  ``inconclusive`` and ``inconclusive_reasons`` carries machine-readable reasons in a fixed
  order: ``no_enrolled_sessions`` (nothing enrolled at all; this is the only reason in that
  case), ``sample_incomplete`` (at least one arm is short of its registered N), and
  ``arm_below_min_n`` (at least one arm has fewer than two enrolled sessions). An
  inconclusive result prints the per-arm counts and existing values — they were measured —
  but emits no between-arm contrast.
* **Contrast, for two-arm designs only.** When the result is complete and the registration
  declares exactly two arms, a :class:`Contrast` records the difference between the first
  declared arm's mean and the second's (arm a minus arm b, rounded like the printed means)
  and a descriptive direction (``a_higher`` / ``b_higher`` / ``equal``). No p-value, no
  significance word, no rating: a difference of two descriptive means, nothing more. A
  complete design with more than two arms reports every arm's summary and a null contrast.
* **Versioned caveat block.** Rendered from the result's own fields and carried in the JSON
  as ``caveats``, stamped with :data:`CAVEAT_VERSION`; a change to the wording must bump the
  version (same rule as the M5-T2 report block).
* **Deterministic and read-only.** Nothing here reads a clock, a random source or the
  environment; arms keep registration order, values keep the runner's chronological order,
  JSON keys are fixed, and two runs over the same mirror produce byte-identical JSON stamped
  with :data:`store.CODE_VERSION`. ``imports_raw`` is never joined — the runner this reads
  resolves only the live series.

Descriptive only: counts and statistics of the enrolled sessions. No advice, no diagnosis,
no dosing, no good/bad labels, no prediction.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from glucoseledger import experiment, gate, postprandial, store

__all__ = [
    "CAVEAT_VERSION",
    "COMPLETE",
    "INCONCLUSIVE",
    "METRIC_UNITS",
    "MIN_ARM_N",
    "REASON_ARM_BELOW_MIN_N",
    "REASON_NO_ENROLLED",
    "REASON_SAMPLE_INCOMPLETE",
    "ArmSummary",
    "Contrast",
    "ExperimentResult",
    "compute_result",
    "main",
    "render_caveats",
    "render_text",
    "run",
]

#: Result statuses. ``complete`` means every arm reached its registered N with at least
#: :data:`MIN_ARM_N` enrolled sessions; every other result is ``inconclusive``.
COMPLETE = "complete"
INCONCLUSIVE = "inconclusive"

#: Minimum enrolled sessions per arm for a result to be complete. A per-arm spread needs
#: two values; a complete 1-per-arm sample is reported as ``arm_below_min_n``.
MIN_ARM_N = 2

#: Machine-readable inconclusive reasons, in the fixed order they are reported.
REASON_NO_ENROLLED = "no_enrolled_sessions"
REASON_SAMPLE_INCOMPLETE = "sample_incomplete"
REASON_ARM_BELOW_MIN_N = "arm_below_min_n"

#: Version of the result caveat text. Bump this whenever the wording below changes.
CAVEAT_VERSION = "2026-12-25"

#: Display units for the two pre-declared metrics (M4-T6 outputs).
METRIC_UNITS = {
    "iauc_mgdl_min": "mg/dL*min",
    "peak_delta": "mg/dL",
}

#: Fixed wording of the sample-size note, rendered from the result's own fields so it can
#: never describe a sample it did not come from. Deliberately avoids alarm vocabulary.
SAMPLE_SIZE_NOTE_TEMPLATE = (
    "Sample size: small-sample N-of-1 design — {enrolled} of {fixed} registered sessions "
    "enrolled ({n_per_arm} per arm fixed at registration); the per-arm numbers describe "
    "those enrolled sessions only, and no statistical test is computed."
)


@dataclass(frozen=True)
class ArmSummary:
    """Descriptive summary of one arm's enrolled sessions (enrolled sessions only)."""

    condition: str
    tag: str
    n_per_arm: int
    enrolled: int
    session_ids: tuple[str, ...]
    values: tuple[float, ...]
    mean: float | None
    min: float | None
    max: float | None
    sd: float | None

    def as_json(self) -> dict[str, Any]:
        return {
            "condition": self.condition,
            "tag": self.tag,
            "n_per_arm": self.n_per_arm,
            "enrolled": self.enrolled,
            "session_ids": list(self.session_ids),
            "values": list(self.values),
            "mean": self.mean,
            "min": self.min,
            "max": self.max,
            "sd": self.sd,
        }


@dataclass(frozen=True)
class Contrast:
    """Difference between two arms' descriptive means: arm a minus arm b, unordered."""

    a_condition: str
    b_condition: str
    a_mean: float
    b_mean: float
    mean_difference: float
    direction: str

    def as_json(self) -> dict[str, Any]:
        return {
            "a_condition": self.a_condition,
            "b_condition": self.b_condition,
            "a_mean": self.a_mean,
            "b_mean": self.b_mean,
            "mean_difference": self.mean_difference,
            "direction": self.direction,
        }


@dataclass(frozen=True)
class ExperimentResult:
    """The resolved experiment plus its per-arm summaries and result status."""

    experiment: experiment.Experiment
    arms: tuple[ArmSummary, ...]
    result_status: str
    inconclusive_reasons: tuple[str, ...] = ()
    contrast: Contrast | None = None
    caveat_version: str = CAVEAT_VERSION
    #: Resolved when a result is built, so a result and its CLI payload never quote two
    #: different code versions.
    code_version: str = field(default_factory=lambda: store.CODE_VERSION)

    @property
    def registration(self) -> experiment.Registration:
        return self.experiment.registration

    @property
    def enrolled_n(self) -> int:
        return self.experiment.enrolled_n

    @property
    def fixed_n(self) -> int:
        return self.experiment.fixed_n

    @property
    def sample_complete(self) -> bool:
        return self.experiment.sample_complete

    @property
    def inconclusive(self) -> bool:
        return self.result_status == INCONCLUSIVE

    def sample_size_note(self) -> str:
        """The sample-size note, rendered from this result's own fields."""
        return SAMPLE_SIZE_NOTE_TEMPLATE.format(
            enrolled=self.enrolled_n,
            fixed=self.fixed_n,
            n_per_arm=self.registration.n_per_arm,
        )

    def caveats(self) -> tuple[str, ...]:
        """The versioned caveat block, rendered from this result's own fields."""
        return render_caveats(self)

    def as_json(self) -> dict[str, Any]:
        return {
            "registration": self.registration.as_json(),
            "arms": [arm.as_json() for arm in self.arms],
            "sessions": [session.as_json() for session in self.experiment.sessions],
            "enrolled_n": self.enrolled_n,
            "fixed_n": self.fixed_n,
            "sample_complete": self.sample_complete,
            "result_status": self.result_status,
            "inconclusive": self.inconclusive,
            "inconclusive_reasons": list(self.inconclusive_reasons),
            "contrast": None if self.contrast is None else self.contrast.as_json(),
            "sample_size_note": self.sample_size_note(),
            "caveat_version": self.caveat_version,
            "caveats": list(self.caveats()),
            "code_version": self.code_version,
        }


def render_caveats(result: ExperimentResult) -> tuple[str, ...]:
    """The versioned result caveat block, rendered from the result's own fields."""
    reg = result.registration
    arms_text = ", ".join(
        f"{arm.condition} {arm.enrolled}/{arm.n_per_arm}" for arm in result.arms
    )
    lines: list[str] = [
        f"Caveat block version {result.caveat_version}; code version {result.code_version}.",
        f"Registration: {reg.experiment_id}; pre-declared metric {reg.metric} — "
        f"{experiment.METRIC_DEFINITIONS[reg.metric]}.",
        f"Sample: {result.enrolled_n} of {result.fixed_n} registered sessions enrolled "
        f"({arms_text}); sample_complete: {'yes' if result.sample_complete else 'no'}.",
    ]
    if result.inconclusive:
        reasons = ", ".join(result.inconclusive_reasons)
        lines.append(
            f"Result: inconclusive ({reasons}); no between-arm difference is computed from "
            "an incomplete or under-sized sample."
        )
    else:
        lines.append(
            "Result: complete — every arm reached its registered N with at least "
            f"{MIN_ARM_N} enrolled sessions."
        )
    lines.extend(
        [
            result.sample_size_note(),
            "Imports: offline CSV rows (imports_raw) are never joined into the experiment "
            "sample.",
            "Gaps: a gap is reported as a gap; no value is interpolated, forward-filled or "
            "zero-filled.",
            "Exclusions: an excluded session stays in the session list with its reasons; "
            "nothing is deleted.",
            "Scope: descriptive statistics of the stored series only; not a medical device, "
            "and not a basis for a treatment decision.",
        ]
    )
    return tuple(lines)


# --- pure calculation ---------------------------------------------------------------


def _round1(value: float) -> float:
    return round(value, 1)


def _summarise_arm(
    arm: experiment.ArmCount, sessions: Sequence[experiment.Session]
) -> ArmSummary:
    """One arm's summary from the sessions the runner marked enrolled for that arm."""
    enrolled_sessions = [
        session
        for session in sessions
        if session.status == experiment.ENROLLED
        and session.condition == arm.condition
        and session.metric_value is not None
    ]
    values = tuple(
        float(session.metric_value)
        for session in enrolled_sessions
        if session.metric_value is not None
    )
    session_ids = tuple(session.treatment_id for session in enrolled_sessions)

    if not values:
        return ArmSummary(
            condition=arm.condition,
            tag=arm.tag,
            n_per_arm=arm.n_per_arm,
            enrolled=0,
            session_ids=(),
            values=(),
            mean=None,
            min=None,
            max=None,
            sd=None,
        )

    raw_mean = math.fsum(values) / len(values)
    sd: float | None = None
    if len(values) >= 2:
        variance = math.fsum((value - raw_mean) ** 2 for value in values) / (len(values) - 1)
        sd = _round1(math.sqrt(variance))

    return ArmSummary(
        condition=arm.condition,
        tag=arm.tag,
        n_per_arm=arm.n_per_arm,
        enrolled=len(values),
        session_ids=session_ids,
        values=values,
        mean=_round1(raw_mean),
        min=_round1(min(values)),
        max=_round1(max(values)),
        sd=sd,
    )


def compute_result(resolved: experiment.Experiment) -> ExperimentResult:
    """Turn a resolved :class:`~glucoseledger.experiment.Experiment` into its result.

    Pure: no database access, no clock, no environment. Arms keep registration order and
    values keep the runner's chronological order, so the output is deterministic.
    """
    arms = tuple(
        _summarise_arm(arm, resolved.sessions) for arm in resolved.arms
    )
    enrolled_n = sum(arm.enrolled for arm in arms)

    reasons: list[str] = []
    if enrolled_n == 0:
        reasons.append(REASON_NO_ENROLLED)
    else:
        if not resolved.sample_complete:
            reasons.append(REASON_SAMPLE_INCOMPLETE)
        if any(arm.enrolled < MIN_ARM_N for arm in arms):
            reasons.append(REASON_ARM_BELOW_MIN_N)

    status = COMPLETE if not reasons else INCONCLUSIVE
    contrast: Contrast | None = None
    if status == COMPLETE and len(arms) == 2:
        first, second = arms
        if first.mean is None or second.mean is None:  # pragma: no cover - complete implies values
            raise AssertionError("complete result with an arm that has no mean")
        difference = _round1(first.mean - second.mean)
        if difference > 0:
            direction = "a_higher"
        elif difference < 0:
            direction = "b_higher"
        else:
            direction = "equal"
        contrast = Contrast(
            a_condition=first.condition,
            b_condition=second.condition,
            a_mean=first.mean,
            b_mean=second.mean,
            mean_difference=difference,
            direction=direction,
        )

    return ExperimentResult(
        experiment=resolved,
        arms=arms,
        result_status=status,
        inconclusive_reasons=tuple(reasons),
        contrast=contrast,
    )


def run(
    conn: sqlite3.Connection,
    registration: experiment.Registration,
    *,
    flag_set: Any = None,
) -> ExperimentResult:
    """Resolve ``registration`` against the mirror and summarise the result. Reads only."""
    resolved = experiment.run(conn, registration, flag_set=flag_set)
    return compute_result(resolved)


# --- rendering ----------------------------------------------------------------------


def _metric_value_text(metric: str, value: float | None) -> str:
    if value is None:
        return "none"
    return f"{value:.1f} {METRIC_UNITS[metric]}"


def render_text(result: ExperimentResult) -> str:
    """Plain text: registration, sample-size note, per-arm summary, contrast, sessions."""
    reg = result.registration
    metric = reg.metric
    heading = (
        f"experiment {reg.experiment_id} — {reg.title} — result"
        if reg.title
        else f"experiment {reg.experiment_id} — result"
    )
    arms_text = ", ".join(
        f"{arm.condition} {arm.enrolled}/{arm.n_per_arm}" for arm in result.arms
    )
    lines = [
        heading,
        f"pre-declared metric: {metric} — {experiment.METRIC_DEFINITIONS[metric]}",
        f"sample: {result.enrolled_n}/{result.fixed_n} enrolled — {arms_text}; "
        f"sample_complete: {'yes' if result.sample_complete else 'no'}",
        result.sample_size_note(),
    ]

    if result.inconclusive:
        lines.append(
            f"result: inconclusive — reasons: {', '.join(result.inconclusive_reasons)}; "
            "no between-arm contrast is computed."
        )
    else:
        lines.append("result: complete")

    lines.append("arms:")
    for arm in result.arms:
        if arm.enrolled == 0:
            lines.append(f"  {arm.condition} (tag {arm.tag}): enrolled 0/{arm.n_per_arm}")
            continue
        sd_text = "none" if arm.sd is None else f"{arm.sd:.1f}"
        lines.append(
            f"  {arm.condition} (tag {arm.tag}): enrolled {arm.enrolled}/{arm.n_per_arm}; "
            f"mean={_metric_value_text(metric, arm.mean)}; "
            f"min={_metric_value_text(metric, arm.min)}; "
            f"max={_metric_value_text(metric, arm.max)}; sd={sd_text}"
        )

    if result.contrast is not None:
        contrast = result.contrast
        unit = METRIC_UNITS[metric]
        lines.append(
            f"contrast: {contrast.a_condition} - {contrast.b_condition} = "
            f"{contrast.mean_difference:+.1f} {unit} "
            f"(a_mean={contrast.a_mean:.1f}, b_mean={contrast.b_mean:.1f}; "
            f"direction={contrast.direction})"
        )
    elif result.inconclusive:
        lines.append("contrast: not computed (result inconclusive)")
    else:
        lines.append("contrast: not computed (contrast is defined for two-arm registrations only)")

    if result.experiment.sessions:
        lines.append("sessions:")
        for session in result.experiment.sessions:
            head = f"  {session.meal_local}  {session.event_type}  id={session.treatment_id}"
            if session.condition is not None:
                head += f"  condition={session.condition}"
            if session.status == experiment.ENROLLED:
                lines.append(f"{head}  enrolled  {metric}={session.metric_value:.1f}")
            else:
                lines.append(f"{head}  excluded: {', '.join(session.reasons)}")
    return "\n".join(lines)


# --- CLI ----------------------------------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m glucoseledger.experimentresult",
        description="Summarise a pre-registered N-of-1 experiment: per-arm summaries, "
        "sample-size note and the inconclusive branch. Reads only.",
    )
    parser.add_argument(
        "--config", required=True,
        help="path to the pre-registered experiment config (JSON)",
    )
    parser.add_argument(
        "--db", default=None,
        help=f"database path (default: ${store.ENV_OVERRIDE} or ~/glucose/data/glucose.sqlite)",
    )
    parser.add_argument(
        "--format", choices=("json", "text"), default="json",
        help="json for a machine (default), text for a terminal",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one registered experiment and print its result. Exit 0 ok, 2 bad input/mirror."""
    args = _parser().parse_args(argv)

    try:
        registration = experiment.load_registration(Path(args.config))
    except experiment.RegistrationError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    try:
        target = store.resolve_path(args.db)
        if not target.exists():
            raise store.SchemaError(f"no database at {target}; run `make db-init`")
        conn = store.connect(target, create_parents=False)
        try:
            result = run(conn, registration)
        finally:
            conn.close()
    except store.SchemaError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    if args.format == "text":
        sys.stdout.write(render_text(result) + "\n")
        return 0

    _emit(
        {
            "action": "experiment_result",
            "database": str(target),
            "code_version": store.CODE_VERSION,
            "baseline_definition": postprandial.BASELINE_DEFINITION,
            "response_window_minutes": postprandial.RESPONSE_WINDOW_MINUTES,
            "min_n": gate.MIN_N,
            "min_coverage_pct": gate.MIN_COVERAGE_PCT,
            "min_arm_n": MIN_ARM_N,
            **result.as_json(),
        }
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
