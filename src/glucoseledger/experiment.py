"""M7-T1 — the N-of-1 experiment runner: pre-registered config, fixed N, washout.

BUILD_PLAN M7-T1, PRD F11. An experiment is a *registration file* fixed before the first
session, and this module is the runner that resolves that registration against the live
mirror. Three things make it an experiment rather than a look at the data afterwards:

* **Pre-registered config.** :func:`load_registration` reads one JSON file and validates it
  strictly: unknown keys are refused (a typo that silently drops a condition would change
  the test), the metric must be one of the two M4-T6 outputs, and every condition carries a
  tag that identifies its sessions in the treatment notes. Nothing about the design is
  chosen at analysis time — the metric, the number of arms and the washout are read from
  the file every run.
* **Fixed N.** ``n_per_arm`` is declared per arm; the sample closes when an arm has that
  many enrolments. Later sessions of a full arm are reported as ``beyond_fixed_n`` and never
  enter the sample, so a long-running experiment cannot drift into a bigger N than the one
  that was registered. ``sample_complete`` is true only when every arm reached its N.
* **Washout.** ``washout_hours`` is the minimum gap between two *enrolled* sessions
  (regardless of arm, because carryover is not arm-specific). A session closer than the
  washout to the previous enrolled session is excluded as ``washout_violation``; an excluded
  session never advances the washout clock, so a run of rejected meals cannot mask a later
  violation.

Sessions are the meal treatments whose ``notes`` contain one of the registered condition
tags as a whole whitespace/punctuation-delimited token, in chronological ``(date, _id)``
order. Each session's numbers come from :mod:`glucoseledger.postprandial` run over the live
series (``v_live_entries``) with the M4-T2 flag rules applied — ``imports_raw`` is never
joined in, a gap is never bridged, and a session under the data gate is excluded as
``insufficient_data`` with the postprandial reasons carried through, never counted toward N
and never given a number.

Exclusion reasons, in the fixed order they are assigned (the first that applies wins):
``ambiguous_condition`` (notes carry more than one condition tag), ``not_meal_event`` (a
tagged treatment that is not a ``Meal Bolus`` / ``Carb Correction``), then for a meal event:
``insufficient_data``, ``beyond_fixed_n``, ``washout_violation``.

This module is the *runner* — it resolves the sample and reports each session. The
result output (per-arm summary, sample-size note, inconclusive branch) is M7-T2 and reads
this module's :class:`Experiment`. Nothing here grades, advises or predicts: a status is
``enrolled`` or ``excluded`` with machine-readable reasons, and no clock, random source or
environment is read, so two runs over the same mirror produce byte-identical JSON stamped
with :data:`store.CODE_VERSION`.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date as date_cls
from datetime import datetime
from pathlib import Path
from typing import Any

from glucoseledger import gate, metrics, postprandial, store

__all__ = [
    "ALLOWED_KEYS",
    "ENROLLED",
    "EXCLUDED",
    "METRICS",
    "METRIC_DEFINITIONS",
    "REASON_AMBIGUOUS_CONDITION",
    "REASON_BEYOND_FIXED_N",
    "REASON_INSUFFICIENT_DATA",
    "REASON_NOT_MEAL_EVENT",
    "REASON_WASHOUT",
    "REQUIRED_KEYS",
    "ArmCount",
    "Condition",
    "Experiment",
    "Registration",
    "RegistrationError",
    "Session",
    "from_mapping",
    "load_registration",
    "main",
    "render_text",
    "run",
]

# --- fixed vocabulary ---------------------------------------------------------------

#: Session statuses. ``enrolled`` means the session is inside the fixed-N sample; every
#: other session is ``excluded`` and carries at least one reason.
ENROLLED = "enrolled"
EXCLUDED = "excluded"

#: The pre-declared metric may only be one of the two M4-T6 outputs. Picking a metric after
#: seeing the data is the thing a pre-registration exists to prevent.
METRICS = ("iauc_mgdl_min", "peak_delta")

#: How each allowed metric is computed — fixed text, echoed so a reader of the output knows
#: what the registered word means without opening the source.
METRIC_DEFINITIONS = {
    "iauc_mgdl_min": f"incremental area above baseline (mg/dL*min); {postprandial.IAUC_METHOD}",
    "peak_delta": (
        "largest analysed sgv reading in the 2-h response window minus the baseline, "
        f"baseline = {postprandial.BASELINE_DEFINITION}"
    ),
}

#: Machine-readable refusal reasons for a session, in the order they are assigned.
REASON_AMBIGUOUS_CONDITION = "ambiguous_condition"
REASON_NOT_MEAL_EVENT = "not_meal_event"
REASON_INSUFFICIENT_DATA = "insufficient_data"
REASON_BEYOND_FIXED_N = "beyond_fixed_n"
REASON_WASHOUT = "washout_violation"

#: Registration file keys. Required ones are never defaulted: a pre-registration that leaves
#: out its N or its washout is not a pre-registration.
REQUIRED_KEYS = ("experiment_id", "metric", "conditions", "n_per_arm", "washout_hours")
OPTIONAL_KEYS = ("title", "preregistered_on", "notes")
ALLOWED_KEYS = REQUIRED_KEYS + OPTIONAL_KEYS
_CONDITION_KEYS = ("name", "tag")

EXPERIMENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
CONDITION_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
#: Tags are matched case-insensitively as one token. No whitespace, no delimiters the note
#: splitter cuts on, and no dots, so a tag can never be half-matched inside another token.
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_:/+=@-]*$")
_NOTE_SPLIT_RE = re.compile(r"[\s,;()\[\]\"'.]+")

LOCAL_TZ = metrics.LOCAL_TZ


class RegistrationError(ValueError):
    """The experiment registration file is missing, unreadable, or not a valid config."""


# --- registration -------------------------------------------------------------------


@dataclass(frozen=True)
class Condition:
    """One declared arm: its name, and the note tag that marks a session as this arm."""

    name: str
    tag: str

    def as_json(self) -> dict[str, Any]:
        return {"name": self.name, "tag": self.tag}


@dataclass(frozen=True)
class Registration:
    """A validated, pre-registered experiment design."""

    experiment_id: str
    title: str
    metric: str
    conditions: tuple[Condition, ...]
    n_per_arm: int
    washout_hours: float
    preregistered_on: str | None = None
    notes: str = ""
    code_version: str = field(default_factory=lambda: store.CODE_VERSION)

    @property
    def fixed_n(self) -> int:
        """The registered total sample size: ``n_per_arm`` for each declared arm."""
        return self.n_per_arm * len(self.conditions)

    @property
    def washout_ms(self) -> int:
        """The washout as epoch ms, so the comparison is integer arithmetic."""
        return int(round(self.washout_hours * 3_600_000))

    def as_json(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "title": self.title,
            "metric": self.metric,
            "metric_definition": METRIC_DEFINITIONS[self.metric],
            "conditions": [condition.as_json() for condition in self.conditions],
            "n_per_arm": self.n_per_arm,
            "fixed_n": self.fixed_n,
            "washout_hours": self.washout_hours,
            "washout_ms": self.washout_ms,
            "preregistered_on": self.preregistered_on,
            "notes": self.notes,
            "code_version": self.code_version,
        }


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _condition(raw: object, experiment_id: str, index: int) -> Condition:
    if not isinstance(raw, Mapping):
        raise RegistrationError(f"conditions[{index}] must be an object with a name")
    unknown = sorted(set(raw) - set(_CONDITION_KEYS))
    if unknown:
        raise RegistrationError(f"conditions[{index}] has unknown key(s): {', '.join(unknown)}")
    name = raw.get("name")
    if not isinstance(name, str) or not CONDITION_NAME_RE.match(name):
        raise RegistrationError(
            f"conditions[{index}].name must match {CONDITION_NAME_RE.pattern}, got {name!r}"
        )
    tag = raw.get("tag", f"exp:{experiment_id}:{name}")
    if not isinstance(tag, str) or not TAG_RE.match(tag):
        raise RegistrationError(
            f"conditions[{index}].tag must match {TAG_RE.pattern} (one token, no whitespace), "
            f"got {tag!r}"
        )
    return Condition(name=name, tag=tag)


def from_mapping(data: object) -> Registration:
    """Validate a parsed registration object. Raises :class:`RegistrationError` on any fault."""
    if not isinstance(data, Mapping):
        raise RegistrationError("the experiment config must be a JSON object")

    missing = [key for key in REQUIRED_KEYS if key not in data]
    if missing:
        raise RegistrationError(f"missing required key(s): {', '.join(missing)}")
    unknown = sorted(set(data) - set(ALLOWED_KEYS))
    if unknown:
        raise RegistrationError(
            f"unknown key(s): {', '.join(unknown)}; allowed keys are {', '.join(ALLOWED_KEYS)}"
        )

    experiment_id = data["experiment_id"]
    if not isinstance(experiment_id, str) or not EXPERIMENT_ID_RE.match(experiment_id):
        raise RegistrationError(
            f"experiment_id must match {EXPERIMENT_ID_RE.pattern}, got {experiment_id!r}"
        )

    metric = data["metric"]
    if not isinstance(metric, str) or metric not in METRICS:
        raise RegistrationError(
            f"metric must be one of {', '.join(METRICS)} — the metric is pre-declared at "
            f"registration, not chosen at analysis time — got {metric!r}"
        )

    raw_conditions = data["conditions"]
    if not isinstance(raw_conditions, (list, tuple)) or len(raw_conditions) < 2:
        raise RegistrationError(
            "conditions must be a list of at least two arms, got "
            f"{raw_conditions!r}"
        )
    conditions = tuple(
        _condition(raw, experiment_id, index) for index, raw in enumerate(raw_conditions)
    )
    names = [condition.name for condition in conditions]
    if len(set(names)) != len(names):
        raise RegistrationError(f"condition names must be unique, got {names}")
    tags_lowered = [condition.tag.lower() for condition in conditions]
    if len(set(tags_lowered)) != len(tags_lowered):
        raise RegistrationError(
            f"condition tags must be unique (case-insensitively), got "
            f"{[condition.tag for condition in conditions]}"
        )

    n_per_arm = data["n_per_arm"]
    if not _is_int(n_per_arm) or n_per_arm < 1:
        raise RegistrationError(f"n_per_arm must be a positive integer, got {n_per_arm!r}")

    washout_hours = data["washout_hours"]
    if not _is_number(washout_hours) or float(washout_hours) < 0:
        raise RegistrationError(
            f"washout_hours must be a declared number of hours >= 0, got {washout_hours!r}"
        )

    title = data.get("title", "")
    if not isinstance(title, str):
        raise RegistrationError(f"title must be a string, got {title!r}")
    notes = data.get("notes", "")
    if not isinstance(notes, str):
        raise RegistrationError(f"notes must be a string, got {notes!r}")

    preregistered_on = data.get("preregistered_on")
    if preregistered_on is not None:
        if not isinstance(preregistered_on, str):
            raise RegistrationError(
                f"preregistered_on must be a YYYY-MM-DD string, got {preregistered_on!r}"
            )
        try:
            parsed = date_cls.fromisoformat(preregistered_on)
        except ValueError as exc:
            raise RegistrationError(
                f"preregistered_on must be a YYYY-MM-DD date, got {preregistered_on!r}"
            ) from exc
        if parsed.isoformat() != preregistered_on:
            raise RegistrationError(
                f"preregistered_on must be a YYYY-MM-DD date, got {preregistered_on!r}"
            )

    return Registration(
        experiment_id=experiment_id,
        title=title,
        metric=metric,
        conditions=conditions,
        n_per_arm=int(n_per_arm),
        washout_hours=float(washout_hours),
        preregistered_on=preregistered_on,
        notes=notes,
    )


def load_registration(path: str | Path) -> Registration:
    """Read and validate one registration JSON file. Never creates or edits anything."""
    source = Path(path)
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise RegistrationError(
            f"cannot read experiment config {source}: {exc.strerror or exc}"
        ) from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RegistrationError(f"{source} is not valid JSON: {exc}") from exc
    try:
        return from_mapping(data)
    except RegistrationError as exc:
        raise RegistrationError(f"{source}: {exc}") from exc


# --- resolving the sample -----------------------------------------------------------


@dataclass(frozen=True)
class Session:
    """One tagged treatment as a session: its arm, its status, and its number if enrolled."""

    treatment_id: str
    meal_utc_ms: int
    meal_local: str
    event_type: str
    carbs: float | None
    notes: str
    condition: str | None
    status: str
    reasons: tuple[str, ...] = ()
    metric_value: float | None = None
    postprandial: dict[str, Any] | None = None
    code_version: str = field(default_factory=lambda: store.CODE_VERSION)

    def as_json(self) -> dict[str, Any]:
        return {
            "treatment_id": self.treatment_id,
            "meal_utc_ms": self.meal_utc_ms,
            "meal_local": self.meal_local,
            "event_type": self.event_type,
            "carbs": self.carbs,
            "notes": self.notes,
            "condition": self.condition,
            "status": self.status,
            "reasons": list(self.reasons),
            "metric_value": self.metric_value,
            "postprandial": self.postprandial,
            "code_version": self.code_version,
        }


@dataclass(frozen=True)
class ArmCount:
    """Enrolment for one declared arm."""

    condition: str
    tag: str
    enrolled: int
    n_per_arm: int

    @property
    def remaining(self) -> int:
        return self.n_per_arm - self.enrolled

    def as_json(self) -> dict[str, Any]:
        return {
            "condition": self.condition,
            "tag": self.tag,
            "enrolled": self.enrolled,
            "n_per_arm": self.n_per_arm,
            "remaining": self.remaining,
        }


@dataclass(frozen=True)
class Experiment:
    """A registration resolved against the mirror: arms, fixed-N status and every session."""

    registration: Registration
    sessions: tuple[Session, ...]
    arms: tuple[ArmCount, ...]

    @property
    def enrolled_n(self) -> int:
        return sum(arm.enrolled for arm in self.arms)

    @property
    def fixed_n(self) -> int:
        return self.registration.fixed_n

    @property
    def sample_complete(self) -> bool:
        """True only when every arm reached its registered ``n_per_arm``."""
        return all(arm.enrolled == arm.n_per_arm for arm in self.arms)

    def as_json(self) -> dict[str, Any]:
        return {
            "registration": self.registration.as_json(),
            "arms": [arm.as_json() for arm in self.arms],
            "enrolled_n": self.enrolled_n,
            "fixed_n": self.fixed_n,
            "sample_complete": self.sample_complete,
            "sessions": [session.as_json() for session in self.sessions],
        }


def _local_stamp(ms: int) -> str:
    """``YYYY-MM-DDTHH:MM`` in ``America/Chicago``, explicitly — never the host zone."""
    return datetime.fromtimestamp(ms / 1000, tz=LOCAL_TZ).strftime("%Y-%m-%dT%H:%M")


def _tokens(notes: str) -> set[str]:
    """Lower-cased whole tokens of a treatment note, for exact tag matching."""
    return {token for token in _NOTE_SPLIT_RE.split(notes.lower()) if token}


def _candidates(
    conn: sqlite3.Connection,
) -> list[tuple[str, str, int, float | None, str]]:
    """Every treatment carrying any note text, oldest first, ties broken by ``_id``."""
    rows = conn.execute(
        "SELECT _id, eventType, date, carbs, notes FROM treatments_raw "
        "WHERE notes IS NOT NULL AND trim(notes) <> '' ORDER BY date, _id"
    )
    return [
        (
            str(row[0]),
            str(row[1] or ""),
            int(row[2]),
            None if row[3] is None else float(row[3]),
            str(row[4]),
        )
        for row in rows
    ]


def run(
    conn: sqlite3.Connection,
    registration: Registration,
    *,
    flag_set: Any = None,
) -> Experiment:
    """Resolve ``registration`` against the mirror. Reads only; writes nothing.

    ``flag_set`` lets a caller pass the M4-T2 flag set it already computed; otherwise the
    rules are recomputed from the raw layer, the same exclusion set
    :mod:`glucoseledger.postprandial` uses.
    """
    from glucoseledger import flags as quality

    store.require_schema(conn)
    if flag_set is None:
        flag_set = quality.compute(conn)
    post_rows = {
        row.treatment_id: row for row in postprandial.compute(conn, flag_set=flag_set)
    }
    meal_types = {kind.lower() for kind in postprandial.MEAL_EVENT_TYPES}

    enrolled = {condition.name: 0 for condition in registration.conditions}
    last_enrolled_ms: int | None = None
    sessions: list[Session] = []

    for treatment_id, event_type, when_ms, carbs, notes in _candidates(conn):
        tokens = _tokens(notes)
        hits = [
            condition.name
            for condition in registration.conditions
            if condition.tag.lower() in tokens
        ]
        if not hits:
            continue

        condition: str | None = hits[0] if len(hits) == 1 else None
        base: dict[str, Any] = {
            "treatment_id": treatment_id,
            "meal_utc_ms": when_ms,
            "meal_local": _local_stamp(when_ms),
            "event_type": event_type,
            "carbs": carbs,
            "notes": notes,
            "condition": condition,
        }

        if len(hits) > 1:
            sessions.append(
                Session(
                    **base,
                    status=EXCLUDED,
                    reasons=(REASON_AMBIGUOUS_CONDITION,),
                )
            )
            continue

        if event_type.strip().lower() not in meal_types:
            sessions.append(
                Session(**base, status=EXCLUDED, reasons=(REASON_NOT_MEAL_EVENT,))
            )
            continue

        # Same event filter as postprandial._meals, so a tagged meal always has a row.
        row = post_rows[treatment_id]
        row_json = row.as_json()
        assert condition is not None

        if row.insufficient_data:
            sessions.append(
                Session(
                    **base,
                    status=EXCLUDED,
                    reasons=(REASON_INSUFFICIENT_DATA, *row.reasons),
                    postprandial=row_json,
                )
            )
            continue

        if enrolled[condition] >= registration.n_per_arm:
            sessions.append(
                Session(
                    **base,
                    status=EXCLUDED,
                    reasons=(REASON_BEYOND_FIXED_N,),
                    postprandial=row_json,
                )
            )
            continue

        if last_enrolled_ms is not None and when_ms - last_enrolled_ms < registration.washout_ms:
            sessions.append(
                Session(
                    **base,
                    status=EXCLUDED,
                    reasons=(REASON_WASHOUT,),
                    postprandial=row_json,
                )
            )
            continue

        enrolled[condition] += 1
        last_enrolled_ms = when_ms
        sessions.append(
            Session(
                **base,
                status=ENROLLED,
                metric_value=float(row_json[registration.metric]),
                postprandial=row_json,
            )
        )

    arms = tuple(
        ArmCount(
            condition=condition.name,
            tag=condition.tag,
            enrolled=enrolled[condition.name],
            n_per_arm=registration.n_per_arm,
        )
        for condition in registration.conditions
    )
    return Experiment(registration=registration, sessions=tuple(sessions), arms=arms)


# --- rendering ----------------------------------------------------------------------


def render_text(experiment: Experiment) -> str:
    """Plain text: the registration, the fixed-N status, then one line per session."""
    reg = experiment.registration
    heading = (
        f"experiment {reg.experiment_id} — {reg.title}"
        if reg.title
        else f"experiment {reg.experiment_id}"
    )
    arms_text = ", ".join(
        f"{arm.condition} {arm.enrolled}/{arm.n_per_arm}" for arm in experiment.arms
    )
    registered = f"; registered {reg.preregistered_on}" if reg.preregistered_on else ""
    lines = [
        heading,
        f"pre-declared metric: {reg.metric} — {METRIC_DEFINITIONS[reg.metric]}",
        f"conditions: {', '.join(f'{c.name} (tag {c.tag})' for c in reg.conditions)}; "
        f"fixed N: {reg.n_per_arm} per arm ({reg.fixed_n} total); "
        f"washout {reg.washout_hours:g} h{registered}",
        f"sample: {experiment.enrolled_n}/{experiment.fixed_n} enrolled — {arms_text}; "
        f"sample_complete: {'yes' if experiment.sample_complete else 'no'}",
    ]
    if not experiment.sessions:
        lines.append("no sessions tagged for this experiment in the mirror")
        return "\n".join(lines)

    lines.append("sessions:")
    for session in experiment.sessions:
        head = f"  {session.meal_local}  {session.event_type}  id={session.treatment_id}"
        if session.condition is not None:
            head += f"  condition={session.condition}"
        if session.status == ENROLLED:
            lines.append(f"{head}  enrolled  {reg.metric}={session.metric_value:.1f}")
        else:
            lines.append(f"{head}  excluded: {', '.join(session.reasons)}")
    return "\n".join(lines)


# --- CLI ----------------------------------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m glucoseledger.experiment",
        description="Resolve a pre-registered N-of-1 experiment against the mirror.",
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
    """Run one registered experiment. Exit 0 ok, 2 registration or mirror problem."""
    args = _parser().parse_args(argv)

    try:
        registration = load_registration(args.config)
    except RegistrationError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    try:
        target = store.resolve_path(args.db)
        if not target.exists():
            raise store.SchemaError(f"no database at {target}; run `make db-init`")
        conn = store.connect(target, create_parents=False)
        try:
            experiment = run(conn, registration)
        finally:
            conn.close()
    except store.SchemaError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    if args.format == "text":
        sys.stdout.write(render_text(experiment) + "\n")
        return 0

    _emit(
        {
            "action": "experiment",
            "database": str(target),
            "code_version": store.CODE_VERSION,
            "baseline_definition": postprandial.BASELINE_DEFINITION,
            "response_window_minutes": postprandial.RESPONSE_WINDOW_MINUTES,
            "min_n": gate.MIN_N,
            "min_coverage_pct": gate.MIN_COVERAGE_PCT,
            **experiment.as_json(),
        }
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
