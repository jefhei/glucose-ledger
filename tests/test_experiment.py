"""M7-T1 — the N-of-1 experiment runner: pre-registered config, fixed N, washout.

BUILD_PLAN M7-T1, PRD F11. What is pinned here, each as an independent reading of the rule:

* **The registration is validated strictly** — required keys missing, unknown keys, a metric
  outside the two M4-T6 outputs, fewer than two arms, duplicate names or tags, a non-integer
  or non-positive N, a negative washout and a malformed date are all refused; a condition
  without a tag gets the documented ``exp:<id>:<arm>`` default.
* **Fixed N holds** — a full arm's later sessions are ``beyond_fixed_n`` with no
  ``metric_value``; ``sample_complete`` is true only when every arm reached its N.
* **Washout holds between enrolled sessions** — exactly ``washout_hours`` apart enrolls,
  anything closer is ``washout_violation``, and an excluded session never advances the clock.
* **A session under the data gate is excluded, never counted, never given a number** — and a
  gap in the 2-h window is ``insufficient_data`` with ``gap_in_window``, never a trapezoid.
* **Only meal events with one whole condition tag are sessions**; a tagged Note is
  ``not_meal_event``, two tags in one note is ``ambiguous_condition``.
* **imports_raw is never joined in:** importing the Lingo CSV changes no session.
* **Determinism and honesty:** byte-identical JSON twice, code version stamped, no clock,
  text clears the M5-T4 wording guard.
"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime as RealDatetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from glucoseledger import experiment, flags, importer, ingest, postprandial, store, wording

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
EXAMPLE_CONFIG = REPO_ROOT / "experiments" / "example.json"
FETCHED_AT = 1_765_000_000_000

CADENCE_MS = 5 * 60 * 1000
HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS

TAG_PROTEIN = "exp:protein-first:protein"
TAG_CARBS = "exp:protein-first:carbs"

DEFAULT_BASELINE = (100, 100, 100)
DEFAULT_WINDOW = (110, 120, 130, 140, 130, 120, 115, 110, 105) + (100,) * 16

def local_ms(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    when = RealDatetime(year, month, day, hour, minute, tzinfo=ZoneInfo("America/Chicago"))
    return int(when.timestamp() * 1000)


def day_ms(offset_days: int, hour: int = 8) -> int:
    """2026-12-01 08:00 America/Chicago plus whole days (December has no DST shift)."""
    return local_ms(2026, 12, 1, hour) + offset_days * DAY_MS


def entry_row(entry_id: str, when_ms: int, sgv: int) -> dict:
    return {
        "_id": entry_id,
        "sgv": sgv,
        "date": when_ms,
        "dateString": RealDatetime.fromtimestamp(
            when_ms / 1000, tz=ZoneInfo("America/Chicago")
        ).isoformat(),
        "type": "sgv",
        "direction": "Flat",
        "device": "test",
        "delta": None,
    }


def treatment_row(
    treatment_id: str, when_ms: int, notes: str = "", event_type: str = "Meal Bolus",
    carbs: float | None = 45.0,
) -> dict:
    return {
        "_id": treatment_id,
        "eventType": event_type,
        "created_at": RealDatetime.fromtimestamp(when_ms / 1000).isoformat(),
        "date": when_ms,
        "carbs": carbs,
        "notes": notes,
        "enteredBy": "test",
    }


def add_samples(
    conn, prefix: str, when_ms: int, samples: list[tuple[int, int]], *, notes: str = "",
    event_type: str = "Meal Bolus", carbs: float | None = 45.0,
) -> None:
    """Write readings at ``when_ms + offset_minutes`` plus one treatment at ``when_ms``."""
    if samples:
        rows = [
            entry_row(f"{prefix}e{index:02d}", when_ms + offset * 60_000, sgv)
            for index, (offset, sgv) in enumerate(samples)
        ]
        ingest.write_entries(conn, rows, fetched_at=FETCHED_AT)
    ingest.write_treatments(
        conn, [treatment_row(f"{prefix}m", when_ms, notes, event_type, carbs)],
        fetched_at=FETCHED_AT,
    )


def add_meal(
    conn, prefix: str, when_ms: int, notes: str = "", *, event_type: str = "Meal Bolus",
    carbs: float | None = 45.0, baseline: tuple[int, ...] = DEFAULT_BASELINE,
    window: tuple[int, ...] = DEFAULT_WINDOW,
) -> None:
    """A meal with a full 15-min baseline and its 2-h window at 5-min cadence."""
    samples = [(-15 + index * 5, sgv) for index, sgv in enumerate(baseline)]
    samples += [(index * 5, sgv) for index, sgv in enumerate(window)]
    add_samples(conn, prefix, when_ms, samples, notes=notes, event_type=event_type, carbs=carbs)


def add_treatment_only(conn, treatment_id: str, when_ms: int, notes: str,
                       event_type: str = "Meal Bolus") -> None:
    ingest.write_treatments(
        conn, [treatment_row(treatment_id, when_ms, notes, event_type)],
        fetched_at=FETCHED_AT,
    )


def config_data(**overrides) -> dict:
    data: dict = {
        "experiment_id": "protein-first",
        "metric": "iauc_mgdl_min",
        "conditions": [{"name": "protein"}, {"name": "carbs"}],
        "n_per_arm": 2,
        "washout_hours": 48,
    }
    data.update(overrides)
    return data


def registration(**overrides) -> experiment.Registration:
    return experiment.from_mapping(config_data(**overrides))


def write_config(tmp_path: Path, data: dict, name: str = "exp.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def connect():
    conn = store.connect(":memory:")
    store.apply_migrations(conn)
    return conn


# --- registration -------------------------------------------------------------------


def test_the_example_registration_loads_fixed_n_and_washout():
    reg = experiment.load_registration(EXAMPLE_CONFIG)

    assert reg.experiment_id == "protein-first-vs-carbs-first"
    assert reg.metric == "iauc_mgdl_min"
    assert [c.name for c in reg.conditions] == ["protein_first", "carbs_first"]
    assert [c.tag for c in reg.conditions] == [
        "exp:protein-first-vs-carbs-first:protein_first",
        "exp:protein-first-vs-carbs-first:carbs_first",
    ]
    assert reg.n_per_arm == 6
    assert reg.fixed_n == 12
    assert reg.washout_hours == 48.0
    assert reg.washout_ms == 48 * HOUR_MS
    assert reg.preregistered_on == "2026-12-24"

    payload = reg.as_json()
    assert payload["metric_definition"] == experiment.METRIC_DEFINITIONS["iauc_mgdl_min"]
    assert payload["fixed_n"] == 12
    assert payload["code_version"] == store.CODE_VERSION
    assert payload["conditions"][0] == {
        "name": "protein_first",
        "tag": "exp:protein-first-vs-carbs-first:protein_first",
    }


def test_a_condition_without_a_tag_defaults_to_exp_id_arm():
    reg = registration()

    assert [c.tag for c in reg.conditions] == [TAG_PROTEIN, TAG_CARBS]


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (lambda d: d.pop("metric"), "missing required key"),
        (lambda d: d.pop("washout_hours"), "missing required key"),
        (lambda d: d.pop("n_per_arm"), "missing required key"),
        (lambda d: d.pop("conditions"), "missing required key"),
        (lambda d: d.pop("experiment_id"), "missing required key"),
        (lambda d: d.update({"extra": 1}), "unknown key"),
        (lambda d: d.update({"metric": "mean"}), "metric must be one of"),
        (lambda d: d.update({"metric": None}), "metric must be one of"),
        (lambda d: d.update({"conditions": [{"name": "protein"}]}), "at least two arms"),
        (lambda d: d.update({"conditions": "protein"}), "at least two arms"),
        (lambda d: d.update({"conditions": ["protein", "carbs"]}), "must be an object"),
        (
            lambda d: d.update({"conditions": [{"name": "a"}, {"name": "a"}]}),
            "condition names must be unique",
        ),
        (
            lambda d: d.update(
                {"conditions": [{"name": "a", "tag": "exp:X"}, {"name": "b", "tag": "exp:x"}]}
            ),
            "condition tags must be unique",
        ),
        (
            lambda d: d["conditions"][0].update({"name": "Protein"}),
            "conditions\\[0\\].name must match",
        ),
        (
            lambda d: d["conditions"][0].update({"tag": "exp tag"}),
            "conditions\\[0\\].tag must match",
        ),
        (
            lambda d: d["conditions"][0].update({"weight": 3}),
            "conditions\\[0\\] has unknown key",
        ),
        (lambda d: d.update({"n_per_arm": 0}), "positive integer"),
        (lambda d: d.update({"n_per_arm": -2}), "positive integer"),
        (lambda d: d.update({"n_per_arm": True}), "positive integer"),
        (lambda d: d.update({"n_per_arm": 2.0}), "positive integer"),
        (lambda d: d.update({"n_per_arm": "2"}), "positive integer"),
        (lambda d: d.update({"washout_hours": -1}), "washout_hours"),
        (lambda d: d.update({"washout_hours": True}), "washout_hours"),
        (lambda d: d.update({"washout_hours": "48"}), "washout_hours"),
        (lambda d: d.update({"washout_hours": math.nan}), "washout_hours"),
        (lambda d: d.update({"experiment_id": "-bad"}), "experiment_id must match"),
        (lambda d: d.update({"experiment_id": "Protein First"}), "experiment_id must match"),
        (lambda d: d.update({"preregistered_on": "2026-13-01"}), "YYYY-MM-DD"),
        (lambda d: d.update({"preregistered_on": "20261224"}), "YYYY-MM-DD"),
        (lambda d: d.update({"preregistered_on": 5}), "YYYY-MM-DD"),
        (lambda d: d.update({"title": 5}), "title must be a string"),
        (lambda d: d.update({"notes": ["x"]}), "notes must be a string"),
    ],
)
def test_invalid_registrations_are_refused(mutate, fragment):
    data = config_data()
    mutate(data)
    with pytest.raises(experiment.RegistrationError, match=fragment):
        experiment.from_mapping(data)


def test_a_non_object_registration_is_refused():
    with pytest.raises(experiment.RegistrationError, match="JSON object"):
        experiment.from_mapping(["protein", "carbs"])


def test_load_registration_refuses_a_missing_file_bad_json_and_bad_config(tmp_path):
    with pytest.raises(experiment.RegistrationError, match="cannot read experiment config"):
        experiment.load_registration(tmp_path / "nope.json")

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(experiment.RegistrationError, match="not valid JSON"):
        experiment.load_registration(broken)

    bad = write_config(tmp_path, config_data(metric="mean"), "bad.json")
    with pytest.raises(experiment.RegistrationError, match="metric must be one of"):
        experiment.load_registration(bad)


# --- fixed N ------------------------------------------------------------------------


def test_enrollment_stops_at_fixed_n_and_extra_sessions_are_beyond_fixed_n():
    conn = connect()
    try:
        for index in range(4):
            add_meal(conn, f"p{index}", day_ms(index * 2),
                     notes=f"lunch {TAG_PROTEIN} session {index}")
        reg = registration(n_per_arm=2, washout_hours=48)
        result = experiment.run(conn, reg)
        post = {row.treatment_id: row for row in postprandial.compute(conn)}
    finally:
        conn.close()

    assert [s.treatment_id for s in result.sessions] == ["p0m", "p1m", "p2m", "p3m"]
    assert [s.status for s in result.sessions] == [
        experiment.ENROLLED, experiment.ENROLLED, experiment.EXCLUDED, experiment.EXCLUDED,
    ]
    assert result.sessions[2].reasons == (experiment.REASON_BEYOND_FIXED_N,)
    assert result.sessions[3].reasons == (experiment.REASON_BEYOND_FIXED_N,)
    assert result.sessions[2].metric_value is None
    assert result.sessions[3].metric_value is None
    # The numbers are still shown on the beyond-fixed-N rows, just not counted.
    assert result.sessions[2].postprandial["iauc_mgdl_min"] == post["p2m"].iauc_mgdl_min
    assert result.sessions[2].postprandial["insufficient_data"] is False

    # Enrolled values are the M4-T6 pre-declared metric, untouched.
    for session in result.sessions[:2]:
        assert session.metric_value == post[session.treatment_id].iauc_mgdl_min
        assert session.metric_value is not None and session.metric_value > 0

    assert result.enrolled_n == 2
    assert result.fixed_n == 4
    assert result.sample_complete is False
    assert [arm.as_json() for arm in result.arms] == [
        {"condition": "protein", "tag": TAG_PROTEIN, "enrolled": 2, "n_per_arm": 2,
         "remaining": 0},
        {"condition": "carbs", "tag": TAG_CARBS, "enrolled": 0, "n_per_arm": 2, "remaining": 2},
    ]


def test_sample_complete_only_when_every_arm_reaches_its_fixed_n():
    conn = connect()
    try:
        add_meal(conn, "a0", day_ms(0), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "b0", day_ms(1), notes=f"lunch {TAG_CARBS}")
        add_meal(conn, "a1", day_ms(2), notes=f"lunch {TAG_PROTEIN}")
        reg = registration(n_per_arm=2, washout_hours=24)
        partial = experiment.run(conn, reg)

        add_meal(conn, "b1", day_ms(3), notes=f"lunch {TAG_CARBS}")
        complete = experiment.run(conn, reg)
    finally:
        conn.close()

    assert partial.enrolled_n == 3 and partial.sample_complete is False
    assert complete.enrolled_n == 4 and complete.sample_complete is True
    assert [s.status for s in complete.sessions] == [experiment.ENROLLED] * 4
    assert [arm.remaining for arm in complete.arms] == [0, 0]


# --- washout ------------------------------------------------------------------------


def test_washout_hours_apart_enrolls_and_closer_is_a_violation_that_does_not_move_the_clock():
    conn = connect()
    try:
        add_meal(conn, "a0", day_ms(0, 8), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "b0", day_ms(0, 20), notes=f"dinner {TAG_CARBS}")  # 12 h after a0
        add_meal(conn, "b1", day_ms(2, 8), notes=f"lunch {TAG_CARBS}")   # exactly 48 h after a0
        add_meal(conn, "a1", day_ms(2, 20), notes=f"dinner {TAG_PROTEIN}")  # 12 h after b1
        reg = registration(n_per_arm=3, washout_hours=48)
        result = experiment.run(conn, reg)
    finally:
        conn.close()

    by_id = {s.treatment_id: s for s in result.sessions}
    assert by_id["a0m"].status == experiment.ENROLLED
    assert by_id["b0m"].status == experiment.EXCLUDED
    assert by_id["b0m"].reasons == (experiment.REASON_WASHOUT,)
    assert by_id["b0m"].metric_value is None
    # b0m did not advance the washout clock: b1m is exactly 48 h after the last *enrolled* a0m.
    assert by_id["b1m"].status == experiment.ENROLLED
    assert by_id["a1m"].status == experiment.EXCLUDED
    assert by_id["a1m"].reasons == (experiment.REASON_WASHOUT,)

    assert [arm.enrolled for arm in result.arms] == [1, 1]
    assert result.enrolled_n == 2


def test_zero_washout_allows_sessions_close_together():
    conn = connect()
    try:
        add_meal(conn, "a0", day_ms(0, 8), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "b0", day_ms(0, 14), notes=f"dinner {TAG_CARBS}")
        reg = registration(n_per_arm=1, washout_hours=0)
        result = experiment.run(conn, reg)
    finally:
        conn.close()

    assert [s.status for s in result.sessions] == [experiment.ENROLLED] * 2
    assert result.sample_complete is True


# --- data gate and gaps -------------------------------------------------------------


def test_a_session_under_the_gate_is_excluded_by_insufficient_data_with_no_number():
    conn = connect()
    try:
        add_meal(conn, "good", day_ms(0), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "short", day_ms(2), notes=f"lunch {TAG_CARBS}", window=(120,) * 5)
        add_treatment_only(conn, "empty-meal", day_ms(4), f"lunch {TAG_PROTEIN}")
        reg = registration(n_per_arm=2, washout_hours=48)
        result = experiment.run(conn, reg)
    finally:
        conn.close()

    by_id = {s.treatment_id: s for s in result.sessions}
    assert by_id["goodm"].status == experiment.ENROLLED

    short = by_id["shortm"]
    assert short.status == experiment.EXCLUDED
    assert short.reasons[0] == experiment.REASON_INSUFFICIENT_DATA
    assert "coverage_below_min" in short.reasons
    assert "n_below_min" in short.reasons
    assert short.metric_value is None
    assert short.postprandial["insufficient_data"] is True
    assert short.postprandial["iauc_mgdl_min"] is None
    assert short.postprandial["peak_delta"] is None

    empty = by_id["empty-meal"]
    assert empty.status == experiment.EXCLUDED
    assert empty.reasons[0] == experiment.REASON_INSUFFICIENT_DATA
    assert "coverage_below_min" in empty.reasons
    assert empty.postprandial["window_present"] == 0
    assert empty.metric_value is None

    assert result.enrolled_n == 1
    assert [arm.enrolled for arm in result.arms] == [1, 0]
    assert result.sample_complete is False


def test_a_gap_inside_the_window_is_insufficient_data_with_gap_in_window():
    conn = connect()
    try:
        # Baseline intact, 18 of 25 window readings (72 %) with a 40-min hole from +15 to +55.
        samples = [(-15, 100), (-10, 100), (-5, 100)]
        samples += [(minute, 120) for minute in (0, 5, 10, 15)]
        samples += [(minute, 120) for minute in range(55, 125, 5)]
        add_samples(conn, "gap", day_ms(0), samples, notes=f"lunch {TAG_PROTEIN}")
        reg = registration(n_per_arm=1, washout_hours=48)
        result = experiment.run(conn, reg)
    finally:
        conn.close()

    session = result.sessions[0]
    assert session.status == experiment.EXCLUDED
    assert session.reasons == (
        experiment.REASON_INSUFFICIENT_DATA,
        postprandial.GAP_IN_WINDOW,
    )
    assert session.metric_value is None
    assert session.postprandial["window_present"] == 18
    assert session.postprandial["window_coverage_pct"] == 72.0
    assert session.postprandial["iauc_mgdl_min"] is None
    assert result.enrolled_n == 0
    assert result.sample_complete is False


# --- tagging and session selection --------------------------------------------------


def test_a_tagged_non_meal_treatment_is_not_meal_event_and_not_counted():
    conn = connect()
    try:
        add_treatment_only(conn, "note1", day_ms(0), f"note {TAG_PROTEIN}", event_type="Note")
        add_meal(conn, "meal1", day_ms(2), notes=f"lunch {TAG_PROTEIN}")
        reg = registration(n_per_arm=1, washout_hours=48)
        result = experiment.run(conn, reg)
    finally:
        conn.close()

    by_id = {s.treatment_id: s for s in result.sessions}
    assert by_id["note1"].status == experiment.EXCLUDED
    assert by_id["note1"].reasons == (experiment.REASON_NOT_MEAL_EVENT,)
    assert by_id["note1"].postprandial is None
    assert by_id["note1"].metric_value is None
    assert by_id["meal1m"].status == experiment.ENROLLED
    assert result.enrolled_n == 1


def test_two_condition_tags_in_one_note_is_ambiguous_and_not_counted():
    conn = connect()
    try:
        add_meal(conn, "both", day_ms(0), notes=f"lunch {TAG_PROTEIN} {TAG_CARBS}")
        add_meal(conn, "carbs", day_ms(1), notes=f"lunch {TAG_CARBS}")
        reg = registration(n_per_arm=1, washout_hours=12)
        result = experiment.run(conn, reg)
    finally:
        conn.close()

    by_id = {s.treatment_id: s for s in result.sessions}
    assert by_id["bothm"].status == experiment.EXCLUDED
    assert by_id["bothm"].reasons == (experiment.REASON_AMBIGUOUS_CONDITION,)
    assert by_id["bothm"].condition is None
    assert by_id["bothm"].metric_value is None
    # The ambiguous session did not occupy an arm slot or advance the washout clock.
    assert by_id["carbsm"].status == experiment.ENROLLED
    assert result.enrolled_n == 1


def test_tags_match_only_whole_tokens_and_only_this_experiment():
    conn = connect()
    try:
        add_meal(conn, "exact", day_ms(0), notes="exp:protein-first:protein")
        add_meal(conn, "embedded", day_ms(2), notes="xexp:protein-first:protein")
        add_meal(conn, "other-tag", day_ms(4), notes="exp:protein-first:protein_first")
        add_meal(conn, "other-exp", day_ms(6), notes="exp:other-experiment:protein")
        add_meal(conn, "punct", day_ms(8), notes="lunch EXP:PROTEIN-FIRST:PROTEIN, then walk")
        add_meal(conn, "paren", day_ms(10), notes=f"lunch ({TAG_PROTEIN})")
        reg = registration(n_per_arm=10, washout_hours=48)
        result = experiment.run(conn, reg)
    finally:
        conn.close()

    assert [s.treatment_id for s in result.sessions] == [
        "exactm", "punctm", "parenm",
    ]
    assert all(s.status == experiment.ENROLLED for s in result.sessions)
    assert {s.condition for s in result.sessions} == {"protein"}


def test_a_mirror_with_no_tagged_meals_has_no_sessions():
    conn = connect()
    try:
        add_meal(conn, "plain", day_ms(0), notes="fixture lunch with no experiment tag")
        result = experiment.run(conn, registration())
    finally:
        conn.close()

    assert result.sessions == ()
    assert result.enrolled_n == 0
    assert result.sample_complete is False
    assert [arm.enrolled for arm in result.arms] == [0, 0]


def test_three_declared_arms_each_get_their_fixed_n():
    conn = connect()
    try:
        tags = ["exp:three:a", "exp:three:b", "exp:three:c"]
        conditions = [{"name": name} for name in ("a", "b", "c")]
        for index, tag in enumerate(tags):
            add_meal(conn, f"s{index}", day_ms(index), notes=f"lunch {tag}")
        reg = registration(
            experiment_id="three", conditions=conditions, n_per_arm=1, washout_hours=24
        )
        result = experiment.run(conn, reg)
    finally:
        conn.close()

    assert [arm.condition for arm in result.arms] == ["a", "b", "c"]
    assert [arm.tag for arm in result.arms] == tags
    assert result.fixed_n == 3
    assert result.enrolled_n == 3
    assert result.sample_complete is True
    assert [s.condition for s in result.sessions] == ["a", "b", "c"]


# --- metric and imports -------------------------------------------------------------


def test_the_predeclared_metric_selects_the_value_and_its_definition():
    conn = connect()
    try:
        add_meal(conn, "m0", day_ms(0), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "m1", day_ms(2), notes=f"lunch {TAG_CARBS}")
        post = {row.treatment_id: row for row in postprandial.compute(conn)}

        iauc = experiment.run(conn, registration(metric="iauc_mgdl_min", n_per_arm=1))
        peak = experiment.run(conn, registration(metric="peak_delta", n_per_arm=1))
    finally:
        conn.close()

    assert [s.metric_value for s in iauc.sessions] == [
        post["m0m"].iauc_mgdl_min, post["m1m"].iauc_mgdl_min,
    ]
    assert [s.metric_value for s in peak.sessions] == [
        post["m0m"].peak_delta, post["m1m"].peak_delta,
    ]
    assert iauc.registration.as_json()["metric_definition"] == (
        experiment.METRIC_DEFINITIONS["iauc_mgdl_min"]
    )
    assert peak.registration.as_json()["metric_definition"] == (
        experiment.METRIC_DEFINITIONS["peak_delta"]
    )
    assert experiment.METRIC_DEFINITIONS["iauc_mgdl_min"] != (
        experiment.METRIC_DEFINITIONS["peak_delta"]
    )


def test_importing_a_csv_over_the_mirror_changes_no_session():
    conn = connect()
    try:
        add_meal(conn, "live", day_ms(0), notes=f"lunch {TAG_PROTEIN}")
        add_treatment_only(conn, "hole-meal", day_ms(2), f"lunch {TAG_CARBS}")
        reg = registration(n_per_arm=2, washout_hours=48)

        before = experiment.run(conn, reg).as_json()
        importer.import_file(conn, FIXTURES / "lingo_export.csv", ingested_at=FETCHED_AT)
        after = experiment.run(conn, reg).as_json()
        imported_rows = conn.execute("SELECT count(*) FROM imports_raw").fetchone()[0]
    finally:
        conn.close()

    assert imported_rows == 288
    assert before == after, "imports_raw must never enter a live experiment sample"
    by_id = {s["treatment_id"]: s for s in after["sessions"]}
    assert by_id["hole-meal"]["status"] == experiment.EXCLUDED
    assert by_id["hole-meal"]["metric_value"] is None
    assert after["enrolled_n"] == 1


def test_run_accepts_a_precomputed_flag_set_and_gives_the_same_answer():
    conn = connect()
    try:
        add_meal(conn, "m0", day_ms(0), notes=f"lunch {TAG_PROTEIN}")
        reg = registration(n_per_arm=1)
        default = experiment.run(conn, reg).as_json()
        precomputed = experiment.run(conn, reg, flag_set=flags.compute(conn)).as_json()
    finally:
        conn.close()

    assert default == precomputed


# --- CLI, determinism, wording ------------------------------------------------------


def seed_cli_mirror(path: Path) -> None:
    conn = store.connect(path)
    try:
        store.apply_migrations(conn)
        add_meal(conn, "p0", day_ms(0), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "p1", day_ms(2), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "c0", day_ms(3), notes=f"lunch {TAG_CARBS}")  # 24 h: washout violation
        add_meal(conn, "c1", day_ms(4), notes=f"lunch {TAG_CARBS}")  # 48 h after p1m
        add_meal(conn, "c2", day_ms(6), notes=f"lunch {TAG_CARBS}")  # 48 h after c1m
    finally:
        conn.close()


def test_the_cli_prints_byte_identical_json_twice_and_stamps_the_code_version(tmp_path, capsys):
    mirror = tmp_path / "mirror.sqlite"
    seed_cli_mirror(mirror)
    config = write_config(tmp_path, config_data(n_per_arm=2, washout_hours=48))

    assert experiment.main(["--config", str(config), "--db", str(mirror)]) == 0
    first = capsys.readouterr().out
    assert experiment.main(["--config", str(config), "--db", str(mirror)]) == 0
    second = capsys.readouterr().out
    assert first == second

    payload = json.loads(first)
    assert payload["action"] == "experiment"
    assert payload["database"] == str(mirror)
    assert payload["code_version"] == store.CODE_VERSION
    assert payload["response_window_minutes"] == 120
    assert payload["baseline_definition"] == postprandial.BASELINE_DEFINITION
    assert payload["min_n"] == 12
    assert payload["min_coverage_pct"] == 70.0
    assert payload["registration"]["experiment_id"] == "protein-first"
    assert payload["registration"]["metric"] == "iauc_mgdl_min"
    assert payload["registration"]["fixed_n"] == 4
    assert payload["enrolled_n"] == 4
    assert payload["fixed_n"] == 4
    assert payload["sample_complete"] is True
    assert payload["arms"][0] == {
        "condition": "protein", "tag": TAG_PROTEIN, "enrolled": 2, "n_per_arm": 2,
        "remaining": 0,
    }
    assert [
        s["treatment_id"] for s in payload["sessions"]
    ] == ["p0m", "p1m", "c0m", "c1m", "c2m"]
    assert [s["status"] for s in payload["sessions"]] == [
        experiment.ENROLLED, experiment.ENROLLED, experiment.EXCLUDED,
        experiment.ENROLLED, experiment.ENROLLED,
    ]
    assert payload["sessions"][2]["status"] == experiment.EXCLUDED
    assert payload["sessions"][2]["reasons"] == [experiment.REASON_WASHOUT]
    assert {s["code_version"] for s in payload["sessions"]} == {store.CODE_VERSION}


def test_cli_refuses_a_bad_config_or_missing_mirror_with_exit_2(tmp_path, capsys):
    mirror = tmp_path / "mirror.sqlite"
    seed_cli_mirror(mirror)
    good = write_config(tmp_path, config_data())

    assert experiment.main(["--config", str(tmp_path / "nope.json"), "--db", str(mirror)]) == 2
    assert "cannot read experiment config" in capsys.readouterr().err

    broken = tmp_path / "broken.json"
    broken.write_text("{nope", encoding="utf-8")
    assert experiment.main(["--config", str(broken), "--db", str(mirror)]) == 2
    assert "not valid JSON" in capsys.readouterr().err

    bad = write_config(tmp_path, config_data(metric="mean"), "bad.json")
    assert experiment.main(["--config", str(bad), "--db", str(mirror)]) == 2
    assert "metric must be one of" in capsys.readouterr().err

    assert experiment.main(
        ["--config", str(good), "--db", str(tmp_path / "absent.sqlite")]
    ) == 2
    assert "no database at" in capsys.readouterr().err


def test_an_empty_mirror_runs_clean_with_no_sessions(tmp_path, capsys):
    mirror = tmp_path / "empty.sqlite"
    conn = store.connect(mirror)
    try:
        store.apply_migrations(conn)
    finally:
        conn.close()
    config = write_config(tmp_path, config_data())

    assert experiment.main(["--config", str(config), "--db", str(mirror)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["sessions"] == []
    assert payload["enrolled_n"] == 0
    assert payload["sample_complete"] is False

    assert experiment.main(
        ["--config", str(config), "--db", str(mirror), "--format", "text"]
    ) == 0
    text = capsys.readouterr().out
    assert "no sessions tagged for this experiment in the mirror" in text


def test_the_text_output_is_descriptive_and_clears_the_wording_guard(tmp_path, capsys):
    mirror = tmp_path / "mirror.sqlite"
    seed_cli_mirror(mirror)
    config = write_config(tmp_path, config_data(n_per_arm=2, washout_hours=48))

    assert experiment.main(
        ["--config", str(config), "--db", str(mirror), "--format", "text"]
    ) == 0
    text = capsys.readouterr().out

    assert "experiment protein-first" in text
    assert "pre-declared metric: iauc_mgdl_min" in text
    assert f"(tag {TAG_PROTEIN})" in text
    assert "sample: 4/4 enrolled" in text
    assert "sample_complete: yes" in text
    assert "2026-12-01T08:00" in text
    assert "enrolled" in text and "washout_violation" in text
    assert wording.scan(text) == ()


class _ClockTrap(RealDatetime):
    """A ``datetime`` whose clock reads fail; ``fromtimestamp`` still works."""

    @classmethod
    def now(cls, tz=None):
        raise AssertionError("experiment read the wall clock (datetime.now)")

    @classmethod
    def today(cls):
        raise AssertionError("experiment read the wall clock (datetime.today)")

    @classmethod
    def utcnow(cls):
        raise AssertionError("experiment read the wall clock (datetime.utcnow)")


def _refuse_clock(*args, **kwargs):
    raise AssertionError("experiment read the wall clock (time.time)")


def test_the_runner_reads_no_clock(monkeypatch):
    conn = connect()
    try:
        add_meal(conn, "p0", day_ms(0), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "c0", day_ms(2), notes=f"lunch {TAG_CARBS}")
        reg = registration(n_per_arm=1)
        baseline = json.dumps(experiment.run(conn, reg).as_json(), sort_keys=True)

        monkeypatch.setattr(experiment, "datetime", _ClockTrap)
        monkeypatch.setattr(time, "time", _refuse_clock)
        monkeypatch.setattr(time, "time_ns", _refuse_clock)

        after = json.dumps(experiment.run(conn, reg).as_json(), sort_keys=True)
    finally:
        conn.close()

    assert after == baseline
