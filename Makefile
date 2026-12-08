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

.PHONY: verify lint test secretcheck authcheck stack-up stack-down stack-status stack-cycle backup backup-cron drill db-init db-info import-csv sync status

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

sync:
	@$(PY) -m glucoseledger sync

status:
	@$(PY) -m glucoseledger status
