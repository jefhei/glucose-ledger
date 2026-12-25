# N-of-1 experiment registrations (M7-T1)

One JSON file per experiment, written **before the first session** and not edited afterwards.
`glucoseledger.experiment` validates the file strictly and resolves it against the mirror;
`glucoseledger.experimentresult` (M7-T2) renders the result — per-arm summaries, the
sample-size note and the inconclusive branch.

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

## Result output (M7-T2)

`make experiment-result EXPERIMENT_CONFIG=experiments/<id>.json` (add
`EXPERIMENT_RESULT_ARGS=--format text` for readable lines). Reads only; same JSON keys and
sorted output every run, stamped with the code version.

- **Per-arm summary** — built from `enrolled` sessions only: `enrolled`/`n_per_arm`,
  `session_ids` and `values` in chronological order, `mean`, `min`, `max` (one decimal) and
  sample `sd` when there are at least two values (`null` otherwise — never zero-filled).
  `values` are the pre-declared metric's postprandial numbers (`iauc_mgdl_min` in
  mg/dL*min, `peak_delta` in mg/dL).
- **Sample-size note** — always printed, complete or inconclusive: enrolled of registered
  sessions, the registered N per arm, and that no statistical test is computed. A fixed-N
  N-of-1 design is small by construction; the note is a statement about the sample.
- **Result status** — `complete` only when every arm reached its registered `n_per_arm`
  *and* every arm has at least 2 enrolled sessions. Otherwise `inconclusive: true` with
  `inconclusive_reasons` in fixed order: `no_enrolled_sessions` (the only reason when
  nothing enrolled), `sample_incomplete` (an arm is short of its N),
  `arm_below_min_n` (an arm has fewer than 2 enrolled sessions — a registered 1-vs-1
  design lands here).
- **Contrast** — complete two-arm designs only: the first declared arm's mean minus the
  second's (`mean_difference`, rounded like the printed means) and a descriptive
  `direction` (`a_higher` / `b_higher` / `equal`). An inconclusive result computes no
  contrast; a complete design with three or more arms reports each arm and a null contrast.
  There is no p-value, no significance claim and no rating — a difference of two
  descriptive means.
- **Caveats** — a versioned block (`CAVEAT_VERSION`) rendered from the result's own
  fields, carried in the JSON as `caveats`. Bump the version if the wording changes.

`imports_raw` is never joined; an excluded session stays in the `sessions` list with its
reasons and never enters a value or a count.
