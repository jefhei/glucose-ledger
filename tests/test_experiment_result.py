"""M7-T2 — the experiment result: per-arm summary, sample-size note, inconclusive branch.

BUILD_PLAN M7-T2, PRD F11. What is pinned here, each as an independent reading of the rule:

* **Per-arm summaries come from enrolled sessions only** — counts, session ids, pre-declared
  metric values, mean/min/max and a sample sd when n >= 2; excluded sessions (washout,
  under-gate, beyond fixed N) never enter a value, a mean or a count.
* **The sample-size note is always present** — complete and inconclusive alike — and is
  rendered from the result's own fields (enrolled of registered, registered N per arm).
* **The inconclusive branch is explicit** — ``no_enrolled_sessions`` (sole reason when
  nothing enrolled), ``sample_incomplete``, ``arm_below_min_n`` (a 1-per-arm sample, or an
  arm with one session, is not complete); an inconclusive result computes no contrast.
* **Contrast only for a complete two-arm design** — arm a mean minus arm b mean, rounded
  like the printed means, with a descriptive direction (a_higher / b_higher / equal); a
  three-arm complete design gets three summaries and a null contrast.
* **imports_raw is never joined in** — importing the Lingo CSV changes no arm summary, no
  count and no status.
* **Determinism, honesty and no clock** — byte-identical JSON twice, code version stamped,
  caveat block versioned and rendered from the fields, every rendered branch clears the M5-T4
  wording guard.
"""

from __future__ import annotations

import json
import math
import statistics
import time
from datetime import datetime as RealDatetime
from pathlib import Path
from zoneinfo import ZoneInfo

from glucoseledger import experiment, flags, importer, ingest, postprandial, store, wording
from glucoseledger import experimentresult as er

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "fixtures"
EXAMPLE_CONFIG = REPO_ROOT / "experiments" / "example.json"
FETCHED_AT = 1_765_000_000_000

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS

TAG_PROTEIN = "exp:protein-first:protein"
TAG_CARBS = "exp:protein-first:carbs"

DEFAULT_BASELINE = (100, 100, 100)
DEFAULT_WINDOW = (110, 120, 130, 140, 130, 120, 115, 110, 105) + (100,) * 16
SMALL_WINDOW = (105, 110, 115, 118, 115, 110, 105, 103, 101) + (100,) * 16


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


def add_meal(
    conn, prefix: str, when_ms: int, notes: str = "", *, event_type: str = "Meal Bolus",
    carbs: float | None = 45.0, baseline: tuple[int, ...] = DEFAULT_BASELINE,
    window: tuple[int, ...] = DEFAULT_WINDOW,
) -> None:
    """A meal with a full 15-min baseline and its 2-h window at 5-min cadence."""
    samples = [(-15 + index * 5, sgv) for index, sgv in enumerate(baseline)]
    samples += [(index * 5, sgv) for index, sgv in enumerate(window)]
    rows = [
        entry_row(f"{prefix}e{index:02d}", when_ms + offset * 60_000, sgv)
        for index, (offset, sgv) in enumerate(samples)
    ]
    ingest.write_entries(conn, rows, fetched_at=FETCHED_AT)
    ingest.write_treatments(
        conn, [treatment_row(f"{prefix}m", when_ms, notes, event_type, carbs)],
        fetched_at=FETCHED_AT,
    )


def add_treatment_only(
    conn, treatment_id: str, when_ms: int, notes: str,
    event_type: str = "Meal Bolus",
) -> None:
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


def seed_complete(
    conn, *, protein_window: tuple[int, ...] = DEFAULT_WINDOW,
    carbs_window: tuple[int, ...] = SMALL_WINDOW,
) -> None:
    """Two protein meals (days 0, 2) then two carbs meals (days 4, 6): complete 2/arm."""
    add_meal(conn, "p0", day_ms(0), notes=f"lunch {TAG_PROTEIN}", window=protein_window)
    add_meal(conn, "p1", day_ms(2), notes=f"lunch {TAG_PROTEIN}", window=protein_window)
    add_meal(conn, "c0", day_ms(4), notes=f"lunch {TAG_CARBS}", window=carbs_window)
    add_meal(conn, "c1", day_ms(6), notes=f"lunch {TAG_CARBS}", window=carbs_window)


def result_for(conn, **overrides) -> er.ExperimentResult:
    return er.run(conn, registration(**overrides))


# --- complete two-arm result ---------------------------------------------------------


def test_complete_two_arm_result_summarises_each_arm_and_contrasts_means():
    conn = connect()
    try:
        seed_complete(conn)
        result = result_for(conn)
        post = {row.treatment_id: row for row in postprandial.compute(conn)}
    finally:
        conn.close()

    assert result.result_status == er.COMPLETE
    assert result.inconclusive is False
    assert result.inconclusive_reasons == ()
    assert result.sample_complete is True
    assert result.enrolled_n == 4
    assert result.fixed_n == 4
    assert [arm.condition for arm in result.arms] == ["protein", "carbs"]
    assert [arm.tag for arm in result.arms] == [TAG_PROTEIN, TAG_CARBS]
    assert [arm.enrolled for arm in result.arms] == [2, 2]

    protein, carbs = result.arms
    protein_values = [post["p0m"].iauc_mgdl_min, post["p1m"].iauc_mgdl_min]
    carbs_values = [post["c0m"].iauc_mgdl_min, post["c1m"].iauc_mgdl_min]
    assert protein.session_ids == ("p0m", "p1m")
    assert carbs.session_ids == ("c0m", "c1m")
    assert list(protein.values) == protein_values
    assert list(carbs.values) == carbs_values
    for arm, values in ((protein, protein_values), (carbs, carbs_values)):
        assert arm.mean == round(math.fsum(values) / len(values), 1)
        assert arm.min == round(min(values), 1)
        assert arm.max == round(max(values), 1)
        assert arm.sd == round(statistics.stdev(values), 1)

    assert result.contrast is not None
    contrast = result.contrast
    assert contrast.a_condition == "protein"
    assert contrast.b_condition == "carbs"
    assert contrast.a_mean == protein.mean
    assert contrast.b_mean == carbs.mean
    assert contrast.mean_difference == round(protein.mean - carbs.mean, 1)
    assert contrast.mean_difference > 0
    assert contrast.direction == "a_higher"

    note = result.sample_size_note()
    assert "4 of 4 registered sessions enrolled" in note
    assert "2 per arm fixed at registration" in note
    assert "no statistical test is computed" in note


def test_second_arm_higher_gives_b_higher_direction():
    conn = connect()
    try:
        seed_complete(conn, protein_window=SMALL_WINDOW, carbs_window=DEFAULT_WINDOW)
        result = result_for(conn)
    finally:
        conn.close()

    assert result.result_status == er.COMPLETE
    assert result.contrast is not None
    assert result.contrast.mean_difference < 0
    assert result.contrast.direction == "b_higher"


def test_equal_arm_means_give_equal_direction():
    conn = connect()
    try:
        seed_complete(conn, protein_window=DEFAULT_WINDOW, carbs_window=DEFAULT_WINDOW)
        result = result_for(conn)
    finally:
        conn.close()

    assert result.result_status == er.COMPLETE
    assert result.contrast is not None
    assert result.contrast.mean_difference == 0.0
    assert result.contrast.direction == "equal"


def test_peak_delta_metric_is_used_for_values_and_contrast():
    conn = connect()
    try:
        seed_complete(conn)
        post = {row.treatment_id: row for row in postprandial.compute(conn)}
        result = result_for(conn, metric="peak_delta")
    finally:
        conn.close()

    assert result.registration.metric == "peak_delta"
    protein, carbs = result.arms
    assert list(protein.values) == [post["p0m"].peak_delta, post["p1m"].peak_delta]
    assert list(carbs.values) == [post["c0m"].peak_delta, post["c1m"].peak_delta]
    assert result.contrast.mean_difference == round(protein.mean - carbs.mean, 1)
    assert result.as_json()["registration"]["metric"] == "peak_delta"


# --- inconclusive branch -------------------------------------------------------------


def test_single_session_arms_are_inconclusive_with_arm_below_min_n():
    conn = connect()
    try:
        add_meal(conn, "p0", day_ms(0), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "c0", day_ms(4), notes=f"lunch {TAG_CARBS}")
        result = result_for(conn, n_per_arm=1)
    finally:
        conn.close()

    assert result.result_status == er.INCONCLUSIVE
    assert result.inconclusive is True
    assert result.sample_complete is True
    assert result.enrolled_n == 2
    assert result.inconclusive_reasons == (er.REASON_ARM_BELOW_MIN_N,)
    assert result.contrast is None
    for arm in result.arms:
        assert arm.enrolled == 1
        assert arm.mean is not None
        assert arm.sd is None
    assert "2 of 2 registered sessions enrolled" in result.sample_size_note()


def test_empty_mirror_is_inconclusive_with_no_enrolled_sessions():
    conn = connect()
    try:
        result = result_for(conn)
    finally:
        conn.close()

    assert result.result_status == er.INCONCLUSIVE
    assert result.enrolled_n == 0
    assert result.fixed_n == 4
    assert result.sample_complete is False
    assert result.inconclusive_reasons == (er.REASON_NO_ENROLLED,)
    assert result.contrast is None
    for arm in result.arms:
        assert arm.enrolled == 0
        assert arm.values == ()
        assert arm.session_ids == ()
        assert arm.mean is None
        assert arm.min is None
        assert arm.max is None
        assert arm.sd is None
    assert "0 of 4 registered sessions enrolled" in result.sample_size_note()


def test_tagged_non_meal_only_is_inconclusive_with_no_enrolled_sessions():
    conn = connect()
    try:
        add_treatment_only(conn, "note1", day_ms(0), f"note {TAG_PROTEIN}", event_type="Note")
        result = result_for(conn)
    finally:
        conn.close()

    assert result.enrolled_n == 0
    assert result.inconclusive_reasons == (er.REASON_NO_ENROLLED,)
    assert result.contrast is None
    by_id = {s.treatment_id: s for s in result.experiment.sessions}
    assert by_id["note1"].status == experiment.EXCLUDED
    assert by_id["note1"].reasons == (experiment.REASON_NOT_MEAL_EVENT,)


def test_incomplete_sample_is_inconclusive_and_has_no_contrast():
    conn = connect()
    try:
        add_meal(conn, "p0", day_ms(0), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "p1", day_ms(2), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "c0", day_ms(4), notes=f"lunch {TAG_CARBS}")
        result = result_for(conn, n_per_arm=2)
    finally:
        conn.close()

    assert result.result_status == er.INCONCLUSIVE
    assert result.sample_complete is False
    assert result.enrolled_n == 3
    assert result.inconclusive_reasons == (
        er.REASON_SAMPLE_INCOMPLETE, er.REASON_ARM_BELOW_MIN_N,
    )
    assert result.contrast is None
    assert [arm.enrolled for arm in result.arms] == [2, 1]
    assert result.arms[1].sd is None
    assert result.arms[0].sd is not None
    assert "3 of 4 registered sessions enrolled" in result.sample_size_note()


def test_incomplete_sample_with_two_per_arm_of_three_has_only_sample_incomplete():
    conn = connect()
    try:
        add_meal(conn, "p0", day_ms(0), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "p1", day_ms(2), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "c0", day_ms(4), notes=f"lunch {TAG_CARBS}")
        add_meal(conn, "c1", day_ms(6), notes=f"lunch {TAG_CARBS}")
        result = result_for(conn, n_per_arm=3)
    finally:
        conn.close()

    assert result.inconclusive is True
    assert result.inconclusive_reasons == (er.REASON_SAMPLE_INCOMPLETE,)
    assert result.contrast is None
    assert [arm.enrolled for arm in result.arms] == [2, 2]


def test_under_gate_session_is_excluded_and_never_counts_toward_n():
    conn = connect()
    try:
        add_meal(conn, "p0", day_ms(0), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "p1", day_ms(2), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "c0", day_ms(4), notes=f"lunch {TAG_CARBS}")
        add_treatment_only(conn, "c1m", day_ms(6), f"lunch {TAG_CARBS}")
        result = result_for(conn, n_per_arm=2)
    finally:
        conn.close()

    assert result.inconclusive is True
    assert result.result_status == er.INCONCLUSIVE
    assert result.inconclusive_reasons == (
        er.REASON_SAMPLE_INCOMPLETE, er.REASON_ARM_BELOW_MIN_N,
    )
    assert result.contrast is None
    assert [arm.enrolled for arm in result.arms] == [2, 1]
    assert result.arms[1].session_ids == ("c0m",)
    assert len(result.arms[1].values) == 1
    by_id = {s.treatment_id: s for s in result.experiment.sessions}
    assert by_id["c1m"].status == experiment.EXCLUDED
    assert experiment.REASON_INSUFFICIENT_DATA in by_id["c1m"].reasons
    assert by_id["c1m"].metric_value is None


def test_all_tagged_meals_under_gate_is_inconclusive_with_no_enrolled_sessions():
    conn = connect()
    try:
        add_treatment_only(conn, "p0m", day_ms(0), f"lunch {TAG_PROTEIN}")
        add_treatment_only(conn, "c0m", day_ms(4), f"lunch {TAG_CARBS}")
        result = result_for(conn)
    finally:
        conn.close()

    assert result.enrolled_n == 0
    assert result.inconclusive_reasons == (er.REASON_NO_ENROLLED,)
    assert result.contrast is None
    assert all(s.metric_value is None for s in result.experiment.sessions)


def test_washout_excluded_session_never_enters_a_value():
    conn = connect()
    try:
        add_meal(conn, "p0", day_ms(0), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "p1", day_ms(2), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "c0", day_ms(3), notes=f"lunch {TAG_CARBS}")  # 24 h: washout
        add_meal(conn, "c1", day_ms(4), notes=f"lunch {TAG_CARBS}")
        add_meal(conn, "c2", day_ms(6), notes=f"lunch {TAG_CARBS}")  # beyond fixed N
        result = result_for(conn, n_per_arm=2)
    finally:
        conn.close()

    assert result.result_status == er.COMPLETE
    carbs = result.arms[1]
    assert carbs.session_ids == ("c1m", "c2m")
    assert len(carbs.values) == 2
    by_id = {s.treatment_id: s for s in result.experiment.sessions}
    assert by_id["c0m"].reasons == (experiment.REASON_WASHOUT,)
    assert by_id["c0m"].metric_value is None


def test_three_arm_complete_design_has_no_contrast():
    conn = connect()
    try:
        tags = {"a": "exp:three:a", "b": "exp:three:b", "c": "exp:three:c"}
        order = ["a", "b", "c", "a", "b", "c"]
        for index, name in enumerate(order):
            add_meal(conn, f"s{index}", day_ms(index), notes=f"lunch {tags[name]}")
        reg = registration(
            experiment_id="three",
            conditions=[{"name": name} for name in ("a", "b", "c")],
            n_per_arm=2,
            washout_hours=24,
        )
        result = er.run(conn, reg)
    finally:
        conn.close()

    assert result.result_status == er.COMPLETE
    assert result.inconclusive is False
    assert result.contrast is None
    assert [arm.condition for arm in result.arms] == ["a", "b", "c"]
    assert [arm.enrolled for arm in result.arms] == [2, 2, 2]
    assert all(arm.mean is not None and arm.sd is not None for arm in result.arms)


def test_importing_a_csv_changes_no_summary_count_or_status():
    conn = connect()
    try:
        seed_complete(conn)
        reg = registration()
        before = er.run(conn, reg).as_json()
        importer.import_file(conn, FIXTURES / "lingo_export.csv", ingested_at=FETCHED_AT)
        after = er.run(conn, reg).as_json()
        imported_rows = conn.execute("SELECT count(*) FROM imports_raw").fetchone()[0]
    finally:
        conn.close()

    assert imported_rows == 288
    assert before == after, "imports_raw must never enter a live experiment result"


def test_run_accepts_a_precomputed_flag_set_and_gives_the_same_answer():
    conn = connect()
    try:
        seed_complete(conn)
        reg = registration()
        default = er.run(conn, reg).as_json()
        precomputed = er.run(conn, reg, flag_set=flags.compute(conn)).as_json()
    finally:
        conn.close()

    assert default == precomputed


# --- caveats, wording and determinism ------------------------------------------------


def test_caveats_are_versioned_and_rendered_from_the_result_fields():
    conn = connect()
    try:
        seed_complete(conn)
        complete = result_for(conn)
    finally:
        conn.close()

    assert er.CAVEAT_VERSION == "2026-12-25"
    caveats = complete.caveats()
    assert caveats[0] == (
        f"Caveat block version {er.CAVEAT_VERSION}; code version {store.CODE_VERSION}."
    )
    assert any("Sample: 4 of 4 registered sessions enrolled" in line for line in caveats)
    assert any("protein 2/2, carbs 2/2" in line for line in caveats)
    assert any("Result: complete" in line for line in caveats)
    assert any(complete.sample_size_note() == line for line in caveats)
    assert any("imports_raw" in line for line in caveats)
    assert wording.scan("\n".join(caveats)) == ()

    conn = connect()
    try:
        add_meal(conn, "p0", day_ms(0), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "c0", day_ms(4), notes=f"lunch {TAG_CARBS}")
        inconclusive = result_for(conn)
    finally:
        conn.close()

    inc_caveats = inconclusive.caveats()
    assert any("Sample: 2 of 4 registered sessions enrolled" in line for line in inc_caveats)
    assert "Result: inconclusive (sample_incomplete, arm_below_min_n)" in "\n".join(
        inc_caveats
    )
    assert wording.scan("\n".join(inc_caveats)) == ()


def test_text_and_json_for_both_branches_clear_the_wording_guard():
    conn = connect()
    try:
        seed_complete(conn)
        complete = result_for(conn)
        add_meal(conn, "x0", day_ms(9), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "c2", day_ms(7), notes=f"lunch {TAG_CARBS}")  # 24 h: washout
        partial = result_for(conn, n_per_arm=3)
    finally:
        conn.close()

    for result in (complete, partial):
        text = er.render_text(result)
        assert wording.scan(text) == ()
        assert wording.scan(json.dumps(result.as_json(), indent=2, sort_keys=True)) == ()
        assert result.sample_size_note() in text

    complete_text = er.render_text(complete)
    assert "result: complete" in complete_text
    assert "contrast: protein - carbs =" in complete_text
    assert "direction=a_higher" in complete_text
    assert "mg/dL*min" in complete_text

    partial_text = er.render_text(partial)
    assert "result: inconclusive — reasons:" in partial_text
    assert "contrast: not computed (result inconclusive)" in partial_text
    assert "excluded:" in partial_text


def test_single_session_text_names_inconclusive_and_has_no_contrast_line_value():
    conn = connect()
    try:
        add_meal(conn, "p0", day_ms(0), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "c0", day_ms(4), notes=f"lunch {TAG_CARBS}")
        text = er.render_text(result_for(conn, n_per_arm=1))
    finally:
        conn.close()

    assert "result: inconclusive — reasons: arm_below_min_n" in text
    assert "contrast: not computed (result inconclusive)" in text
    assert wording.scan(text) == ()


def test_three_arm_text_says_contrast_is_two_arm_only():
    conn = connect()
    try:
        tags = {"a": "exp:three:a", "b": "exp:three:b", "c": "exp:three:c"}
        for index, name in enumerate(["a", "b", "c", "a", "b", "c"]):
            add_meal(conn, f"s{index}", day_ms(index), notes=f"lunch {tags[name]}")
        reg = registration(
            experiment_id="three",
            conditions=[{"name": name} for name in ("a", "b", "c")],
            n_per_arm=2,
            washout_hours=24,
        )
        text = er.render_text(er.run(conn, reg))
    finally:
        conn.close()

    assert "result: complete" in text
    assert "contrast: not computed (contrast is defined for two-arm registrations only)" in text
    assert wording.scan(text) == ()


# --- CLI -----------------------------------------------------------------------------


def seed_cli_mirror(path: Path, *, complete: bool = True) -> None:
    conn = store.connect(path)
    try:
        store.apply_migrations(conn)
        add_meal(conn, "p0", day_ms(0), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "p1", day_ms(2), notes=f"lunch {TAG_PROTEIN}")
        add_meal(conn, "c0", day_ms(4), notes=f"lunch {TAG_CARBS}", window=SMALL_WINDOW)
        if complete:
            add_meal(conn, "c1", day_ms(6), notes=f"lunch {TAG_CARBS}", window=SMALL_WINDOW)
    finally:
        conn.close()


def test_cli_prints_byte_identical_json_twice_and_stamps_the_code_version(tmp_path, capsys):
    mirror = tmp_path / "mirror.sqlite"
    seed_cli_mirror(mirror)
    config = write_config(tmp_path, config_data(n_per_arm=2, washout_hours=48))

    assert er.main(["--config", str(config), "--db", str(mirror)]) == 0
    first = capsys.readouterr().out
    assert er.main(["--config", str(config), "--db", str(mirror)]) == 0
    second = capsys.readouterr().out
    assert first == second

    payload = json.loads(first)
    assert payload["action"] == "experiment_result"
    assert payload["database"] == str(mirror)
    assert payload["code_version"] == store.CODE_VERSION
    assert payload["min_arm_n"] == er.MIN_ARM_N
    assert payload["min_n"] == 12
    assert payload["min_coverage_pct"] == 70.0
    assert payload["registration"]["experiment_id"] == "protein-first"
    assert payload["enrolled_n"] == 4
    assert payload["fixed_n"] == 4
    assert payload["sample_complete"] is True
    assert payload["result_status"] == "complete"
    assert payload["inconclusive"] is False
    assert payload["inconclusive_reasons"] == []
    assert payload["caveat_version"] == er.CAVEAT_VERSION
    assert payload["sample_size_note"] in payload["caveats"]
    assert payload["contrast"]["a_condition"] == "protein"
    assert payload["contrast"]["b_condition"] == "carbs"
    assert payload["contrast"]["direction"] == "a_higher"
    assert set(payload["contrast"]) == {
        "a_condition", "b_condition", "a_mean", "b_mean", "mean_difference", "direction",
    }
    assert set(payload["arms"][0]) == {
        "condition", "tag", "n_per_arm", "enrolled", "session_ids", "values",
        "mean", "min", "max", "sd",
    }
    assert [s["treatment_id"] for s in payload["sessions"]] == ["p0m", "p1m", "c0m", "c1m"]
    assert {s["code_version"] for s in payload["sessions"]} == {store.CODE_VERSION}
    assert payload["code_version"] == store.CODE_VERSION


def test_cli_text_output_for_inconclusive_mirror(tmp_path, capsys):
    mirror = tmp_path / "mirror.sqlite"
    seed_cli_mirror(mirror, complete=False)
    config = write_config(tmp_path, config_data())

    assert er.main(
        ["--config", str(config), "--db", str(mirror), "--format", "text"]
    ) == 0
    text = capsys.readouterr().out

    assert "experiment protein-first — result" in text
    assert "sample: 3/4 enrolled" in text
    assert "result: inconclusive — reasons: sample_incomplete, arm_below_min_n" in text
    assert "contrast: not computed (result inconclusive)" in text
    assert "Sample size: small-sample N-of-1 design — 3 of 4 registered sessions enrolled" in text
    assert wording.scan(text) == ()


def test_cli_refuses_bad_config_or_missing_mirror_with_exit_2(tmp_path, capsys):
    mirror = tmp_path / "mirror.sqlite"
    seed_cli_mirror(mirror)
    good = write_config(tmp_path, config_data())

    assert er.main(["--config", str(tmp_path / "nope.json"), "--db", str(mirror)]) == 2
    assert "cannot read experiment config" in capsys.readouterr().err

    bad = write_config(tmp_path, config_data(metric="mean"), "bad.json")
    assert er.main(["--config", str(bad), "--db", str(mirror)]) == 2
    assert "metric must be one of" in capsys.readouterr().err

    assert er.main(
        ["--config", str(good), "--db", str(tmp_path / "absent.sqlite")]
    ) == 2
    assert "no database at" in capsys.readouterr().err


def test_the_example_registration_runs_through_the_result_cli(tmp_path, capsys):
    mirror = tmp_path / "mirror.sqlite"
    conn = store.connect(mirror)
    try:
        store.apply_migrations(conn)
        for index in range(12):
            tag = (
                "exp:protein-first-vs-carbs-first:protein_first"
                if index % 2 == 0
                else "exp:protein-first-vs-carbs-first:carbs_first"
            )
            add_meal(conn, f"m{index:02d}", day_ms(index * 2), notes=f"lunch {tag}")
    finally:
        conn.close()

    assert er.main(["--config", str(EXAMPLE_CONFIG), "--db", str(mirror)]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["registration"]["experiment_id"] == "protein-first-vs-carbs-first"
    assert payload["enrolled_n"] == 12
    assert payload["fixed_n"] == 12
    assert payload["sample_complete"] is True
    assert payload["result_status"] == "complete"
    assert payload["contrast"]["direction"] == "equal"


class _ClockTrap(RealDatetime):
    """A ``datetime`` whose clock reads fail; ``fromtimestamp`` still works."""

    @classmethod
    def now(cls, tz=None):
        raise AssertionError("experimentresult read the wall clock (datetime.now)")

    @classmethod
    def today(cls):
        raise AssertionError("experimentresult read the wall clock (datetime.today)")

    @classmethod
    def utcnow(cls):
        raise AssertionError("experimentresult read the wall clock (datetime.utcnow)")


def _refuse_clock(*args, **kwargs):
    raise AssertionError("experimentresult read the wall clock (time.time)")


def test_the_result_reads_no_clock(monkeypatch):
    conn = connect()
    try:
        seed_complete(conn)
        reg = registration()
        baseline = json.dumps(er.run(conn, reg).as_json(), sort_keys=True)

        monkeypatch.setattr(experiment, "datetime", _ClockTrap)
        monkeypatch.setattr(time, "time", _refuse_clock)
        monkeypatch.setattr(time, "time_ns", _refuse_clock)

        after = json.dumps(er.run(conn, reg).as_json(), sort_keys=True)
    finally:
        conn.close()

    assert after == baseline
