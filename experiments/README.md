# N-of-1 experiment registrations (M7-T1)

One JSON file per experiment, written **before the first session** and not edited afterwards.
`glucoseledger.experiment` validates the file strictly and resolves it against the mirror;
the result output (per-arm summary, sample-size note, inconclusive branch) is M7-T2.

## Fields

Required — none are defaulted, because a plan that leaves one out is not a pre-registration:

- `experiment_id` — `[a-z0-9][a-z0-9_-]*`; the default note tag of an arm is
  `exp:<experiment_id>:<arm>`.
- `metric` — the pre-declared number, fixed at registration. One of `iauc_mgdl_min`,
  `peak_delta` (the two M4-T6 postprandial outputs). It is not chosen at analysis time.
- `conditions` — at least two arms, each `{"name": ..., "tag": ...}`; `name` is
  `[a-z0-9][a-z0-9_-]*`, `tag` is one token (`[A-Za-z0-9][A-Za-z0-9_:/+=@-]*`) and defaults to
  `exp:<experiment_id>:<name>`. Names and tags must be unique (tags case-insensitively).
- `n_per_arm` — positive integer. Fixed N: total = `n_per_arm × arms`.
- `washout_hours` — number ≥ 0; minimum gap between two enrolled sessions.

Optional: `title`, `preregistered_on` (`YYYY-MM-DD`), `notes`.

Unknown keys are refused — a typo that silently drops an arm would change the test.

## How a session is tagged

Add the arm's tag to a meal treatment's `notes`, e.g. `lunch exp:protein-first-vs-carbs-first:protein_first`.
Matching is case-insensitive on whole whitespace/punctuation-delimited tokens: the tag must sit
alone, not inside another word. A `Note` treatment (not a `Meal Bolus` / `Carb Correction`) is
listed with `not_meal_event` and never counted; a treatment carrying two condition tags is
`ambiguous_condition`.

## Enrollment rules (fixed order; first that applies wins)

1. `ambiguous_condition` — the treatment carries more than one condition tag; no arm is
   assigned and it is never counted.
2. `not_meal_event` — a tagged treatment that is not a meal event.
3. `insufficient_data` — the M4-T6 postprandial row under the data gate, a gap in the 2-h
   window, or no baseline. The postprandial reasons ride along; no number is emitted, the
   session never counts toward N.
4. `beyond_fixed_n` — this arm already has its `n_per_arm` enrolled sessions. The row's
   postprandial numbers are still shown, but `metric_value` is null and it is outside the sample.
5. `washout_violation` — closer than `washout_hours` to the previous **enrolled** session,
   whichever arm it was. Excluded sessions never advance the washout clock.
6. Otherwise: `enrolled`, `metric_value` = the pre-declared metric from the live series
   (`v_live_entries` only; `imports_raw` is never joined).

`sample_complete` is true only when every arm reached its `n_per_arm`.
Run it with `make experiment EXPERIMENT_CONFIG=experiments/<id>.json` (add
`EXPERIMENT_ARGS=--format text` for readable lines).
