PY ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
STACK_DIR ?= deploy
STACK_ENV ?= $(HOME)/glucose/secret.env
STACK_COMPOSE ?= deploy/docker-compose.yml
STACK_PROJECT ?= glucose-ledger
STACK_ARGS = --secret-env $(STACK_ENV) --compose-file $(STACK_COMPOSE) --project $(STACK_PROJECT)
BACKUP_ROOT ?= $(HOME)/backups/glucose
BACKUP_RETENTION ?= 14
BACKUP_ARGS = --backup-root $(BACKUP_ROOT) --retention $(BACKUP_RETENTION)
BACKUP_CRON_ARGS ?=
DB ?= $(HOME)/glucose/data/glucose.sqlite

.PHONY: verify lint test secretcheck authcheck stack-up stack-down stack-status stack-cycle backup backup-cron drill db-init db-info import-csv normalise-import import-metrics import-report experiment experiment-result overlay-policy overlay-status dashboard dashboard-check dashboard-queries sync status metrics flags gate golden postprandial report sync-cron report-cron

verify: lint secretcheck test

lint:
	@(command -v ruff >/dev/null 2>&1 && ruff check . || $(PY) -m ruff check .) && echo "lint: clean"

# M1-T6: no credential-shaped string, and no value read from the deployed secret.env, may
# appear in any tracked file. A FAIL means a secret is committed — rotate it, never just
# delete the line (the commit is forever).
secretcheck:
	@PYTHONPATH=src $(PY) -m glucoseledger.leakguard --secret-env $(STACK_ENV)

test:
	@$(PY) -m pytest

authcheck:
	@PYTHONPATH=src $(PY) -m glucoseledger.authprobe

stack-up:
	@PYTHONPATH=src $(PY) -m glucoseledger.stackctl up $(STACK_ARGS)

stack-down:
	@PYTHONPATH=src $(PY) -m glucoseledger.stackctl down $(STACK_ARGS)

stack-status:
	@PYTHONPATH=src $(PY) -m glucoseledger.stackctl status $(STACK_ARGS)

# Destroys uptime, never data: stops the containers, starts them again, and asserts the
# entry count and the auth contract are unchanged. Never passes `-v` to down.
stack-cycle:
	@PYTHONPATH=src $(PY) -m glucoseledger.stackctl cycle $(STACK_ARGS)

# M2-T1: dump the store into <BACKUP_ROOT>/<YYYY-MM-DD>/, verify it is a real gzip, record
# its counts, keep the newest BACKUP_RETENTION dated directories. Exit 1 = the backup is
# broken, 2 = nothing to dump. Never prunes when the night's dump failed.
backup:
	@bash scripts/backup.sh $(BACKUP_ARGS)

# M2-T3: the cron entry point — run the backup, stay silent when it passes, and post to
# the Hermes gateway when it fails. `BACKUP_CRON_ARGS=--dry-run` prints the alert instead
# of sending it (the local harness; never ping the phone to test the path).
backup-cron:
	@bash scripts/backup_cron.sh $(BACKUP_CRON_ARGS)

# M2-T2: restore the newest dump into a scratch container (no network, in-RAM data dir),
# reconcile the entry and treatment counts against the manifest and the live store, then
# remove the container. Exit 1 = the backup is not restorable, 2 = no stack / no dump.
drill:
	@bash scripts/restore_drill.sh --backup-root $(BACKUP_ROOT)

# M3-T2: create or migrate the SQLite mirror (`~/glucose/data/glucose.sqlite` by default).
# Idempotent — running it twice applies nothing the second time, so it is safe on a cron.
db-init:
	@PYTHONPATH=src $(PY) -m glucoseledger.store init --db $(DB)

# Rows per table, schema version and migration list as JSON. Exit 2 = no database there.
db-info:
	@PYTHONPATH=src $(PY) -m glucoseledger.store info --db $(DB)

# M3-T5: import an offline CSV export (Lingo) into imports_raw — never into the live series.
# The importer reads no clock, so the caller stamps the run: `make import-csv INGESTED_AT=...`
# or `CSV=other.csv make import-csv`. Parse without writing: `make import-csv DRY_RUN=--dry-run`.
CSV ?= fixtures/lingo_export.csv
INGESTED_AT ?= $(shell date +%s%3N)
DRY_RUN ?=
import-csv:
	@PYTHONPATH=src $(PY) -m glucoseledger.importer $(CSV) --db $(DB) \
		$(if $(INGESTED_AT),--ingested-at $(INGESTED_AT)) $(DRY_RUN)

# M6-T1: project imports_raw into the entries_raw-compatible shape, tagged source=import.
# Read-only: writes nothing and touches no live table. `NORMALISE_ARGS="--source-file
# lingo_export.csv"` narrows to one file, `NORMALISE_ARGS=--format text` is the terminal view.
NORMALISE_ARGS ?=
normalise-import:
	@PYTHONPATH=src $(PY) -m glucoseledger.normalise --db $(DB) $(NORMALISE_ARGS)

# M6-T2: import-scoped metrics — the live metric definitions over imports_raw alone, one
# series per imported file, never joined with live data. Read-only: writes nothing and reads
# no live table. `IMPORT_METRICS_ARGS="--source-file lingo_export.csv"` narrows to one file,
# `IMPORT_METRICS_ARGS=--format text` is the terminal view.
IMPORT_METRICS_ARGS ?=
import-metrics:
	@PYTHONPATH=src $(PY) -m glucoseledger.importmetrics --db $(DB) $(IMPORT_METRICS_ARGS)

# M6-T3: the daily-cadence import report — per-file, per-day rows over imports_raw alone.
# No pooled window mean/TIR/CV/GMI: a 5-minute export supports a per-day statistic only for
# a day that passes the gate. Read-only, never joined with live data. The window is the last
# IMPORT_REPORT_WINDOW_DAYS local days ending at the last imported reading (or
# IMPORT_REPORT_END_DATE); `IMPORT_REPORT_ARGS="--format json"` prints the contract.
IMPORT_REPORT_WINDOW_DAYS ?= 7
IMPORT_REPORT_END_DATE ?=
IMPORT_REPORT_ARGS ?= --window-days $(IMPORT_REPORT_WINDOW_DAYS) \
	$(if $(IMPORT_REPORT_END_DATE),--end-date $(IMPORT_REPORT_END_DATE))
import-report:
	@PYTHONPATH=src $(PY) -m glucoseledger.importreport --db $(DB) $(IMPORT_REPORT_ARGS)

# M3-T6: one ETL run. Exits 0 with a JSON run report even when nothing was new; 1 when the
# store could not be read (nothing was written); 2 for a config/schema problem. `NOW_MS=...`
# pins the run's stamp instead of reading the clock.
NOW_MS ?=
sync:
	@PYTHONPATH=src $(PY) -m glucoseledger sync --db $(DB) --secret-env $(STACK_ENV) \
		$(if $(NOW_MS),--now-ms $(NOW_MS))

# M3-T6: what is in the mirror — counts, last watermark, imported files and gaps > 30 min.
# No network and no secrets file, so it also works against a copy of the database.
# `STATUS_FORMAT=text` prints the same numbers for a terminal instead of JSON.
STATUS_FORMAT ?= json
status:
	@PYTHONPATH=src $(PY) -m glucoseledger status --db $(DB) --format $(STATUS_FORMAT)

# M4-T1: rebuild metrics_daily from the live series — per local day: n, coverage %, gap
# count, mean, TIR/TBR/TAR, CV%, GMI. A day under the gate (coverage < 70 % or n < 12) gets
# `insufficient_data` and no number. Reads no clock, so a rebuild is reproducible.
# `make metrics METRICS_ARGS=` prints the rows without writing them.
METRICS_ARGS ?= --write
metrics:
	@PYTHONPATH=src $(PY) -m glucoseledger.metrics --db $(DB) $(METRICS_ARGS)

# M4-T2: rebuild quality_flags from the live series and the sensor treatments — warmup window,
# sensor-change seam, gaps > 30 min, night-time compression-suspect episodes. The same rules
# run inside `make metrics`, which leaves warmup and compression readings out of the numbers
# while keeping every row in the raw tables. `make flags FLAGS_ARGS=` previews as JSON/text.
FLAGS_ARGS ?= --write
flags:
	@PYTHONPATH=src $(PY) -m glucoseledger.flags --db $(DB) $(FLAGS_ARGS)

# M4-T3: ask the data gate about one day or window without touching the mirror. Exit 0 = a
# metric may be emitted, 1 = insufficient_data (no number), 2 = the request violates the
# PRD floor or its own inputs. The gate checks both halves: coverage < 70 % and n < 12.
N ?= 288
COVERAGE ?= 100.0
gate:
	@PYTHONPATH=src $(PY) -m glucoseledger.gate --n $(N) --coverage $(COVERAGE)

# M4-T4: regenerate tests/golden/metrics_daily.json — the pinned metrics_daily and
# quality_flags for all four fixture days, mirrored together. Generated, never hand-edited:
# a diff here means a number moved, so it needs a reason in the commit, not a silent edit.
# `make verify` fails when the committed file is not what this target produces.
golden:
	@$(PY) scripts/make_golden.py

# M4-T6: postprandial helper — 2-h iAUC and peak delta around each meal treatment
# (Meal Bolus / Carb Correction), baseline = mean of live sgv over the 15 min before the
# meal, flagged readings excluded and imports_raw never joined. Under-gate meals emit
# insufficient_data and no number. `POSTPRANDIAL_ARGS=--format text` prints readable lines.
POSTPRANDIAL_ARGS ?=
postprandial:
	@PYTHONPATH=src $(PY) -m glucoseledger.postprandial --db $(DB) $(POSTPRANDIAL_ARGS)

# M7-T1: N-of-1 experiment runner — resolve a pre-registered config (fixed N per arm,
# washout, pre-declared metric: iauc_mgdl_min or peak_delta) against the mirror. Each tagged
# meal session is enrolled or excluded with machine-readable reasons; imports_raw is never
# joined and an under-gate session never counts. Read-only. `make experiment
# EXPERIMENT_CONFIG=experiments/<id>.json EXPERIMENT_ARGS=--format text` prints readable lines.
EXPERIMENT_CONFIG ?= experiments/example.json
EXPERIMENT_ARGS ?= --config $(EXPERIMENT_CONFIG)
experiment:
	@PYTHONPATH=src $(PY) -m glucoseledger.experiment --db $(DB) $(EXPERIMENT_ARGS)

# M7-T2: the experiment result — per-arm summaries from enrolled sessions only (mean/min/
# max, sd with n >= 2), the always-present sample-size note, and the inconclusive branch
# (no_enrolled_sessions / sample_incomplete / arm_below_min_n) with no contrast when the
# sample is incomplete or under-sized. A complete two-arm design reports the difference of
# its two descriptive means (arm a minus arm b) and a direction; no inference. Read-only.
# `make experiment-result EXPERIMENT_CONFIG=experiments/<id>.json
# EXPERIMENT_RESULT_ARGS=--format text` prints readable lines.
EXPERIMENT_RESULT_ARGS ?= --config $(EXPERIMENT_CONFIG)
experiment-result:
	@PYTHONPATH=src $(PY) -m glucoseledger.experimentresult --db $(DB) $(EXPERIMENT_RESULT_ARGS)

# M7-T3: overlay access for off-LAN uploads — one host route (<bind_ip>/32, never the LAN
# prefix), an explicit join command (--ssh=false, --accept-dns=false,
# --advertise-exit-node=false) and the tailnet ACL fragment allowing tag:glucose-phone to
# reach <bind_ip>:<port> and nothing else. No secret in the output, so it renders without a
# secrets file when OVERLAY_ARGS="--bind-ip <lan-ip> --port <port>". Installing Tailscale and
# running the join command are operator hand-offs: deploy/tailscale.md.
OVERLAY_ARGS ?= --secret-env $(STACK_ENV)
overlay-policy:
	@PYTHONPATH=src $(PY) -m glucoseledger.overlay policy $(OVERLAY_ARGS)

# M7-T3: read-only host probe over `tailscale status --json` + `tailscale serve status
# --json`: route advertised AND approved, no exit node, no funnel. Exit 0 pass, 1 contract
# broken, 2 overlay not installed / not joined on this host.
overlay-status:
	@PYTHONPATH=src $(PY) -m glucoseledger.overlay status $(OVERLAY_ARGS)

# M7-T4: Grafana artifacts over the SQLite mirror — a read-only dashboard (SQLite datasource
# plugin, SELECT-only queries over v_live_entries / metrics_daily / metrics_windows /
# quality_flags, never imports_raw, no line across a gap) plus the two provisioning files.
# Generated, never hand-edited; the committed copy lives in $(DASHBOARD_DIR).
DASHBOARD_DIR ?= deploy/grafana
dashboard:
	@PYTHONPATH=src $(PY) -m glucoseledger.dashboard render --db $(DB) --out $(DASHBOARD_DIR)

# M7-T4: static contract check (SELECT-only, allowed tables, no imports_raw, no
# interpolation across gaps, no alerting, wording guard) plus a byte comparison against
# $(DASHBOARD_DIR). Exit 0 pass, 1 contract broken or artifacts drifted.
dashboard-check:
	@PYTHONPATH=src $(PY) -m glucoseledger.dashboard check --db $(DB) --dir $(DASHBOARD_DIR)

# M7-T4: execute every panel query read-only against the mirror — no Grafana needed. Exit 0
# all queries ran, 1 a query failed, 2 no usable mirror on this host.
dashboard-queries:
	@PYTHONPATH=src $(PY) -m glucoseledger.dashboard queries --db $(DB)

# M5-T1: the report contract and its markdown — coverage first, then metrics, then flags.
# M5-T2: the versioned caveat block closes the report and rides in the JSON as `caveats`;
# its text lives in report.py (CAVEAT_VERSION), rendered from the contract's own fields.
# The window is the last REPORT_WINDOW_DAYS local days (America/Chicago) of the mirror,
# ending at the last live reading's day unless REPORT_END_DATE=YYYY-MM-DD is given. Under the
# gate (coverage < 70 % or n < 12) the report still renders: coverage, the refusal, flags.
# `REPORT_ARGS="--format json"` prints the contract instead of markdown.
REPORT_WINDOW_DAYS ?= 7
REPORT_END_DATE ?=
REPORT_ARGS ?= --window-days $(REPORT_WINDOW_DAYS) \
	$(if $(REPORT_END_DATE),--end-date $(REPORT_END_DATE))
report:
	@PYTHONPATH=src $(PY) -m glucoseledger.report --db $(DB) $(REPORT_ARGS)

# M5-T3: the nightly sync cron entry point — runs `glucoseledger sync` in its own process,
# silent on success, alert through the Hermes gateway on failure (exit 3 if the alert
# could not be sent). `SYNC_CRON_ARGS=--dry-run` prints the alert instead of sending it.
SYNC_CRON_ARGS ?=
sync-cron:
	@bash scripts/report_cron.sh sync --db $(DB) --secret-env $(STACK_ENV) $(SYNC_CRON_ARGS)

# M5-T3: the weekly report cron entry point — renders the report (M5-T1/T2), writes the
# vault note (VAULT_DIR, else $GLUCOSE_VAULT_DIR, else the path `rpi4-vault` prints), then
# pushes the same markdown to Telegram. `REPORT_CRON_ARGS=--dry-run` prints what Telegram
# would get and writes/sends nothing (the local harness — never ping the chat to test).
VAULT_DIR ?=
REPORT_CRON_ARGS ?=
report-cron:
	@bash scripts/report_cron.sh report --db $(DB) --window-days $(REPORT_WINDOW_DAYS) \
		$(if $(REPORT_END_DATE),--end-date $(REPORT_END_DATE)) \
		$(if $(VAULT_DIR),--vault-dir $(VAULT_DIR)) $(REPORT_CRON_ARGS)
