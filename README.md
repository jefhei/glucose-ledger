# GlucoseLedger

Self-hosted continuous-glucose pipeline: Nightscout as the store on hardware we own,
xDrip+ on the phone as the sensor reader and uploader, a nightly SQLite mirror, and a
weekly markdown report delivered to Telegram and the Obsidian vault.

**No vendor cloud is in the data path.** The sensor vendor cannot see the readings after
they leave the app, because the app in use is not the vendor's (see `PRD.md` §CGM Data
Path Decision Record).

## Read order

1. `PRD.md` — requirements, data contracts, invariants, risks
2. `BUILD_PLAN.md` — the executable order of work, with `[HUMAN]` gates marked
3. `.task-progress.json` — the live tracker (the only tracker; `.hermes/` is deliberately
   unused because Hermes blocks unattended writes there)

## Status

Seeded 2026-11-24. **M0-T1 done:** the throwaway Nightscout staging stack renders,
verifies (authorised write + read-back) and tears itself down — see `spike/README.md`,
which also records that MongoDB 5.0+ cannot run on this host (no AVX). Still blocked on
H1 (buy one Stelo sensor pack) for the read-path gate; M1–M5 are machine-buildable
without hardware.

## Layout

```
deploy/     docker-compose stack for Nightscout + MongoDB (no secrets)
src/        the glucoseledger package (ETL, metrics, report)
tests/      pytest suite + invariant tests
fixtures/   checked-in API payloads and CSV samples
scripts/    backup / restore-drill / cron wrappers
spike/      the M0 read-path verdict, its evidence, and the throwaway staging stack
```

Deployment (not in this repo): `~/glucose/` for stack + data + secrets, `~/backups/glucose/`
for dumps.

## Deployment secrets

`~/glucose/secret.env` (mode `0600`, never in the repo) is read by
`glucoseledger.config.load_config()`. Keys: `API_SECRET` (32+ characters, no whitespace),
`GLUCOSE_READ_TOKEN` (the subject access token from the Nightscout admin UI, e.g.
`drillreade-3f9a1c2d4b5e6f70`; a legacy 16 hex token is also accepted),
`GLUCOSE_BIND_IP` (LAN IPv4 — `0.0.0.0` is refused), plus optional `GLUCOSE_HOST`
(defaults to the bind address), `GLUCOSE_PORT` (`1337`) and `DISPLAY_UNITS` (`mg/dl`).
A missing file, a group/world-readable mode, or a malformed value fails with an actionable
message; errors and `repr()` never contain a credential. The exposure model — one LAN
address, no port forward, no TLS terminator in the MVP, remote access only through an
overlay network later — is written down in `deploy/README.md`.

### Secret hygiene (M1-T6)

A secret that reaches a commit cannot be un-leaked, so `make secretcheck` (also part of
`make verify`) scans every **tracked** file — the same set `git ls-files` reports — with
`glucoseledger.leakguard`:

- **shape rules** — `API_SECRET` assigned a real-looking value, a quoted credential
  assignment, a JWT, `user:password` or a Nightscout token in a URL, a bare
  `<name>-<16 hex>` subject token, a 16-hex token assignment, a bearer credential;
- **verbatim rule** — when `~/glucose/secret.env` exists, its `API_SECRET` and read token
  are compared against every tracked file byte-for-byte, with no allowlist. With no
  deployed file the check says so in its output instead of passing quietly.

Four documented dummies are allowlisted **by exact value** (the token examples in
`README.md`/`deploy/README.md` and the fixtures in `tests/test_config.py`); a test fails if
an entry stops matching anything, so the list cannot rot into a blanket exemption. A
finding prints the path, line, rule and the value's length — never the value.

## The SQLite mirror (M3-T2)

`~/glucose/data/glucose.sqlite` (outside the repo) is a projection of the Nightscout store.
`glucoseledger.store` owns its schema, its migrations and the rules the mirror cannot break —
the prohibitions from PRD §Closed-World Invariants that SQLite can express are CHECK
constraints and triggers, not conventions:

```bash
make db-init          # create or migrate; a second run applies nothing
make db-info          # JSON: schema version, migrations, row counts
make db-init DB=/tmp/x.sqlite   # or set GLUCOSE_DB
```

| Table | Contents | Rule |
|---|---|---|
| `entries_raw` | `/api/v1/entries` rows verbatim (`_id`, `sgv`, `date` ms UTC, `dateString`, `type`, `direction`, `device`, `delta`) + `fetched_at` | append-only, `INSERT OR IGNORE` on `_id` |
| `treatments_raw` | `/api/v1/treatments` rows (`eventType`, `created_at`, `date`, `carbs`, `notes`, `enteredBy`) | append-only, same dedupe |
| `imports_raw` | Lingo/Clarity CSV rows: `source_file`, `source`, `row_no`, `ts_local`, `tz`, `ts_utc_ms`, `glucose_mgdl` | append-only, keyed `(source_file, row_no)`; **never** unioned into a live metric |
| `quality_flags` | `entry_id`, `flag` (`warmup`, `gap`, `compression_suspect`, `sensor_change`), `detail` | rebuildable; flags annotate, never delete; warmup and compression-suspect readings leave the statistics |
| `metrics_daily` | per local day: `n`, `n_excluded`, `coverage_pct`, `gap_count`, mean, TIR/TBR/TAR, CV%, GMI, `insufficient_data`, `code_version` | no number below the gate (below) |
| `metrics_windows` | the same columns over `window_start` + `window_days` | same gate |

What the DDL itself refuses:

- **UPDATE, DELETE and `INSERT OR REPLACE`** on the three raw tables — `BEFORE` triggers
  `RAISE(ABORT)`. The connection sets `recursive_triggers`, because without it REPLACE
  deletes the conflicting row *without* firing the trigger and would silently rewrite
  history. `INSERT OR IGNORE` is the only write path onto an existing `_id`.
- **A glucose value that is not a positive integer** (`sgv = 0`, negative, or text) — a
  zero-fill or a forward-fill cannot be stored even by hand.
- **A metric below the data threshold** — `insufficient_data = 0` requires
  `coverage_pct >= 70`, `n >= 12` and every metric column non-NULL; `insufficient_data = 1`
  requires every metric column NULL. Both halves of the gate are DDL since migration v3; a
  table rebuild it could not avoid (SQLite has no `ALTER ... CHECK`) copies every row it can
  still represent and rewrites a legacy row that claimed a number on too few readings into
  the refusal row the gate writes.
- **Imports that look live** — `imports_raw.source` is constrained to the exporters, it has
  no foreign key into `entries_raw`, and `v_live_entries` (the metrics read path) selects
  from `entries_raw` alone; a test asserts no view mentions `imports_raw`.
- **Local time as a sort key** — raw times are epoch ms UTC. The only local date is the
  `YYYY-MM-DD` key of the derived tables, which the metrics code renders in
  `America/Chicago` explicitly.

Migrations are an ordered tuple applied one transaction each and stamped in
`PRAGMA user_version` plus `schema_migrations`. Applying twice is a no-op; a database newer
than the code is refused instead of downgraded; a model change is a new migration appended
to `MIGRATIONS`, never an edit to the applied one. Nothing in the module reads a clock, the
environment or the network, so the same code produces the same schema bytes.

## The daily metrics (M4-T1)

`glucoseledger.metrics` fills `metrics_daily`: one row per `America/Chicago` local day, from
the first reading in the mirror to the last. It reads only `v_live_entries` — the live
series of `type = 'sgv'` readings — so `imports_raw` cannot reach a number, and meter or
calibration rows never enter the denominator.

```bash
make metrics                    # rebuild metrics_daily (writes)
make metrics METRICS_ARGS=      # print the rows as JSON, write nothing
make metrics METRICS_ARGS="--format text"   # the same rows for a terminal
```

Definitions, fixed in the module and in `tests/test_metrics.py`:

| Column | Definition |
|---|---|
| `n` | live `sgv` readings in the local day whose values enter the statistics — every reading present, less the exclusion set below |
| `n_excluded` | readings present on the day that the flag rules kept out of `n` (warmup window, compression-suspect episode) |
| `coverage_pct` | `100 * present / 288` (a 5-minute day) where *present* = `n + n_excluded`, capped at 100. Presence, not analysis: a reading that exists is coverage whatever its value |
| `gap_count` | pauses > 30 min in the whole series that **begin** on that day — the day of the last reading before the hole |
| `mean` | arithmetic mean, mg/dL, one decimal |
| `tir_pct` / `below_pct` / `above_pct` | percentages of `n`; in range is 70–180 mg/dL inclusive. Each rounded independently, so the three may sum to 99.9–100.1 |
| `cv_pct` | `100 * sd / mean`, sample standard deviation (`n-1`), so a spreadsheet's `STDEV` agrees |
| `gmi_pct` | `3.31 + 0.02392 * mean` (GMI, Bergenstal et al. 2018) — a transform of this day's mean, not a lab value |

**The gate.** `glucoseledger.gate` (M4-T3) is the one function that answers whether a number
may be emitted, and it checks both halves: `coverage_pct < 70` (presence) or `n < 12` (one
hour of readings that survived the flag rules). The row then carries `insufficient_data = 1`,
the `n` and coverage it did have, NULL in every metric column, and the failed half named in
the output as `coverage_below_min` / `n_below_min`. The schema's CHECK refuses the
alternative, so this is not a convention a later caller can opt out of, and `evaluate()`
raises rather than accept a threshold below the PRD floor — the gate may be tightened, never
relaxed.

```bash
make gate N=144 COVERAGE=50.0    # the decision as JSON; a refusal fails the make target
python -m glucoseledger.gate --n 144 --coverage 50.0
                                 # exit 0 = a metric may be emitted, 1 = insufficient_data,
                                 # 2 = bad input or a threshold under the PRD floor
make metrics METRICS_ARGS="--format text"   # the same decision inside the rows
```

Measured this run on a mirror holding only the first half of the clean-day fixture:

```
metrics_daily — 1 day(s), coverage of 288 readings/day, gaps > 30 min
2026-11-10  n=144  coverage= 50.0%  gaps=0  insufficient_data: no metric emitted (coverage 50.0% < 70.0%)
```

Coverage and `n` fail independently. A day of 288 readings that all arrived inside a warmup
window is 100 % coverage with nothing analysable, and the gate refuses it on `n` alone —
`tests/test_gate.py` builds exactly that day.

A day with no readings at all between two live ones still gets a row with `n = 0` — a dark
day is the most important thing the coverage column can say. Nothing is interpolated,
forward-filled or zero-filled: the missing readings are simply absent, and their hole shows
up in `n`, `coverage_pct` and `gap_count`.

Measured this run over the four fixture days with the fixture's `Sensor Start` mirrored
(`--format text`):

```
metrics_daily — 4 day(s), coverage of 288 readings/day, gaps > 30 min
2026-11-10  n=288  coverage=100.0%  gaps=0  mean=124.6 mg/dL  TIR=97.9%  below=0.0%  above=2.1%  CV=20.3%  GMI=6.3%
2026-11-11  n=216  coverage= 75.0%  gaps=2  mean=132.4 mg/dL  TIR=97.2%  below=0.0%  above=2.8%  CV=18.3%  GMI=6.5%
2026-11-12  n=263  coverage= 91.3%  gaps=0  mean=132.1 mg/dL  TIR=97.3%  below=0.0%  above=2.7%  CV=15.6%  GMI=6.5%
2026-11-13  n=280  coverage=100.0%  gaps=0  excluded=8  mean=125.4 mg/dL  TIR=97.9%  below=0.0%  above=2.1%  CV=20.0%  GMI=6.3%
```

The 11th holds the fixture's 6-hour hole and, because the 12th starts after a warmup, a
second hole beginning at 23:55; the 12th's 25 missing readings are its own warmup. Both are
visible in coverage, neither is filled. The 13th keeps `coverage=100.0%` while `n=280`:
eight readings are present and excluded, which is why coverage and `n` are separate columns.

## Quality flags (M4-T2)

`glucoseledger.flags` fills `quality_flags` from the live series and the sensor treatments.
The rules are stated in the module, pinned in `tests/test_flags.py`, and applied by
`make metrics` as well — a flagged reading is left out of `n` but never deleted.

```bash
make flags                    # rebuild quality_flags (writes)
make flags FLAGS_ARGS=        # print the flags as JSON, write nothing
make flags FLAGS_ARGS="--format text"   # the same flags for a terminal
```

| Flag | Rule | Detail | Effect on the statistics |
|---|---|---|---|
| `gap` | two consecutive readings > 30 min apart | the window, on the reading **before** the hole | none — the missing readings are already absent |
| `warmup` | readings inside the 2 h after a `Sensor Start` / `Sensor Change`; the flag sits on the session's first reading | the declared window | readings inside the window are excluded; the boundary reading itself is not |
| `compression_suspect` | night-time (22:00–06:00 local), a fall ≥ 30 mg/dL inside 20 min, one nadir, recovery to within 10 mg/dL of the pre-dip level inside 30 min, and a stable half hour before it | the episode, `02:45/03:20` | every reading in the episode is excluded |
| `sensor_change` | a session boundary with readings on both sides | the change instant, on the last reading of the previous session | none — both sides are honest readings of different sensors |

Measured this run over the four fixtures plus the `Sensor Start` treatment (`--format text`):

```
quality_flags — 12 flag(s) over 8 excluded reading(s)
gap                 6af41f54cc11c652db000017  2026-11-11T01:55/08:00
gap                 6af554b4cc11c652db0000d7  2026-11-11T23:55/2026-11-12T02:05
sensor_change       6af554b4cc11c652db0000d7  2026-11-12T00:00
warmup              6af5732c74c3056f7f000000  2026-11-12T00:00/02:00
compression_suspect 6af6ce0cfba70fbaf8000021  2026-11-13T02:45/03:20
… (8 lines, one per reading in the episode)
```

The fixture's warmup day has no reading inside its 2 h window — Stelo reports nothing then —
so its flag marks where the session's data begins and nothing is excluded from that day. The
warmup artefact that decays over the following hours is **not** invented into an exclusion:
only the declared window is a rule, the rest would be a guess.

A caution the rules cannot remove: `compression_suspect` is a shape heuristic, not a sensor
read-out. It flags the pattern; it does not decide that a low "did not happen", and the
readings stay in the raw layer for anyone who wants to look at them.

## The import-only path (M6-T1)

An offline export is a different series and stays one. `glucoseledger.normalise` projects
`imports_raw` into the mirror's `entries_raw` shape — `_id`, `sgv`, `date`, `dateString`,
`type`, `direction`, `device`, `delta` — with every row tagged `source=import`, so an
import-scoped metric (M6-T2) and the daily-cadence report (M6-T3) can read it without ever
touching the live series.

```bash
make normalise-import                                   # every imported file, as JSON
make normalise-import NORMALISE_ARGS="--format text"    # the terminal view
make normalise-import NORMALISE_ARGS="--source-file lingo_export.csv"
```

- **It is a projection, not a writer.** No SQL write verb and no live table name appears in
  the module's code (a test parses its literals); a mirror with a live gap day is identical
  before and after normalising, and its `metrics_daily` rebuild does not move. The trap
  fixture — a full CSV day over the live 6-hour hole — still normalises to 286 entries while
  the live day stays at 216 rows and 75 % coverage.
- **The tag is `import`, never the vendor.** The exporter stays visible in
  `device` (`import:lingo` / `import:clarity`) and `source_file`; `_id` is synthetic and
  deterministic — `import:<source_file>:<row_no>` — so it cannot collide with a live 24-hex
  Mongo ObjectId, and normalising twice gives the same ids.
- **Nothing the export did not say is invented.** `direction` is `NOT COMPUTED` and `delta`
  is `null` on every row; the two blank glucose cells of the fixture are counted as
  `unvalued` and produce no entries (they stay `NULL` in `imports_raw`), never `0` and never
  filled. `dateString` is rendered in `America/Chicago` with an explicit offset.
- **Clarity's CSV header is still unverified.** `importer.SUPPORTED_HEADERS` recognises only
  the Lingo shape and refuses anything else rather than guessing; the normaliser itself is
  source-agnostic and already projects stored `source='clarity'` rows.

Measured this run over `fixtures/lingo_export.csv` in a fresh mirror (`--format text`):

```
normalised imports — source=import (the mirror's entry shape)
lingo_export.csv (lingo): 286 of 288 rows as entries, 2 unvalued, 2026-11-11 00:00 -> 2026-11-11 23:55
```

## Import-scoped metrics (M6-T2)

`glucoseledger.importmetrics` computes the daily numbers over `imports_raw` alone — one
series per imported file, never pooled with another file and never joined with the live
series. The formulas and the data gate are the live ones: `metrics.summarise` is shared, so
mean, TIR/TBR/TAR, CV%, GMI, coverage and the `coverage_pct < 70` / `n < 12` refusal are
defined once. Every row is tagged `source=import`; the exporter stays visible in `exporter`
and `device` (`import:lingo` / `import:clarity`).

```bash
make import-metrics                                     # every imported file, as JSON
make import-metrics IMPORT_METRICS_ARGS="--format text" # the terminal view
make import-metrics IMPORT_METRICS_ARGS="--source-file lingo_export.csv"
```

- **Read-only and separate.** The module issues no SQL of its own — its rows come from the
  M6-T1 normaliser — names no live table (a test parses its literals), writes nothing, and
  its output is byte-identical whatever the live series contains. A mirror with live data
  only yields no import series. The schema has no SQL view over `imports_raw` (the store test
  asserts no view can name it), so "view" here is a computed projection.
- **Blanks stay blanks; gaps stay gaps; a dark day is emitted.** The fixture's two blank
  cells are counted `unvalued` and give `n=286` at 99.3 % coverage, not 288 at 100 %. A hole
  longer than 30 min inside a file is one `gap_count` on the day before it; a day between two
  covered days is emitted with `n=0` and `insufficient_data`.
- **No live flag rule is applied.** The flag layer is dated by the live treatment log; an
  import has no treatments, so every present reading enters `n` (`n_excluded = 0`).
- **Two files are two series.** Overlapping exports are reported side by side and never
  summed, so a second file cannot raise a first file's coverage.

Measured this run over `fixtures/lingo_export.csv` in a fresh mirror (`--format text`):

```
import-scoped metrics — source=import, one series per imported file, never joined with live data
lingo_export.csv (import:lingo): 286 readings, 2 unvalued, 2026-11-11 00:00 -> 2026-11-11 23:55
  2026-11-11  n=286  coverage= 99.3%  gaps=0  mean=126.0 mg/dL  TIR=97.2%  below=0.0%  above=2.8%  CV=20.1%  GMI=6.3%
```

## Daily-cadence import report (M6-T3)

`glucoseledger.importreport` is the report variant for the import-only path: Lingo/Clarity
exports arrive one CSV per day with 5-minute values, so the report's unit of claim is the
**local day inside the file that carried it** — per file, per day, never pooled.

```bash
make import-report                                              # markdown, last 7 local days
make import-report IMPORT_REPORT_ARGS="--format json"           # the contract
make import-report IMPORT_REPORT_WINDOW_DAYS=1                  # a single-day view
make import-report IMPORT_REPORT_END_DATE=2026-11-12
make import-report IMPORT_REPORT_ARGS="--source-file lingo_export.csv"
```

- **No TIR claim the export cannot support.** The contract has no top-level mean, TIR, TBR,
  TAR, CV% or GMI: only per-day rows, each computed by the M6-T2 view (the live definitions
  and the same `coverage_pct < 70` / `n < 12` gate). A day under the gate is described
  (counts, coverage, gaps, reasons) and carries no number; a day no export covers is listed
  under `days_without_readings` and no row is invented. Two files stay two blocks and two
  day rows — even on the same day — so a second export cannot raise the first's coverage.
- **Coverage first, then days, then flags, then caveats.** The M5 section order is kept.
  The caveat block is its own versioned text (`IMPORT_CAVEAT_VERSION` in
  `importreport.py`), rendered from the contract's own window, gate counts and version.
- **Reads `imports_raw` alone, read-only.** Every row comes from
  `importmetrics.compute`; this module issues no SQL and names no live table (AST literal
  scan in `tests/test_import_report.py`), writes nothing, and produces byte-identical
  output whatever the live series contains — a live day later than the import does not move
  the window, and a live-only mirror yields no import report rows.
- **No live flag rule.** The flag layer is dated by the live treatment log, which imports do
  not carry; the Flags section says so and points at the gaps and blanks under Coverage.

Measured this run over `fixtures/lingo_export.csv` in a fresh mirror (`make import-report`):

```
# GlucoseLedger import report (daily-cadence)

Window: 2026-11-05 to 2026-11-11 (7 day(s), America/Chicago)
Source: imports_raw only; one series per imported file; never joined with live data; files are never pooled.

## Coverage
- Imported files in window: 1
- Days with imported readings: 1 of 7
- Days with no imported readings: 2026-11-05, 2026-11-06, 2026-11-07, 2026-11-08, 2026-11-09, 2026-11-10
- Days passing the data gate: 1; days refused (insufficient_data): 0

### lingo_export.csv (import:lingo)
- File: 286 readings, 2 unvalued (rows read: 288)
- 2026-11-11: n=286, coverage=99.3%, gaps=0 — mean=126.0 mg/dL
  - Time in range (70-180 mg/dL): 97.2% of readings; below 70: 0.0%; above 180: 2.8%; CV: 20.1%; GMI: 6.3%
```

## Cron delivery (M5-T3)

`glucoseledger.reportcron` is the scheduled entry point: nightly `sync` (silent on success,
alert through the Hermes gateway on failure) and the weekly `report` (rendered markdown to a
vault note and to Telegram).

```bash
make sync-cron                                    # nightly sync; silent on success
bash scripts/report_cron.sh sync --dry-run        # print the failure alert, send nothing
make report-cron VAULT_DIR=/path/to/vault         # weekly report -> vault note + Telegram
make report-cron REPORT_CRON_ARGS=--dry-run       # print what Telegram would get; write nothing
```

The vault note lands at `<vault>/GlucoseLedger/<window_end>-weekly.md` (mode `0600`),
byte-identical to the rendered markdown and overwritten in place, so re-running a week
never leaves a second note. The vault root is `--vault-dir` (make: `VAULT_DIR=`), else
`$GLUCOSE_VAULT_DIR`, else the path printed by `rpi4-vault`; a missing vault is never
created — the run sends an explicit `NOT DELIVERED` alert and exits `3`. Above the Telegram
message cap the flags list is shortened from the end with a line saying how many were left
in the note; the caveat block is never cut, and the note always keeps the full markdown.
Under the data gate (`insufficient_data`) the refusal still ships as text to both
destinations, exit `0`. Exit codes: `0` pass / skipped / dry run, `1` failed with the alert
sent, `3` not delivered. **Installing the two schedules is the operator's hand-off** — see
`deploy/README.md` § Cron the sync and the weekly report.

## Not a medical device

Descriptive statistics only. No diagnosis, no dosing, no safety alerting. See the
anti-goals in `PRD.md`.

Every rendered report closes with a versioned caveat block (`CAVEAT_VERSION` in
`src/glucoseledger/report.py`), carried in the JSON output as `caveats` and rendered from the
report contract's own fields — window, coverage, gate state, exclusion count, code version —
rather than copied into this README, so the text cannot drift from the numbers it describes.
The version identifies the exact wording a human signs off; changing the text means bumping
the version.
