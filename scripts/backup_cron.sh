#!/usr/bin/env bash
# backup_cron.sh — the cron entry point for the nightly backup (BUILD_PLAN M2-T3).
#
#   scripts/backup_cron.sh                  run the backup; silent on success, alert on failure
#   scripts/backup_cron.sh --dry-run        print the alert instead of sending it
#   scripts/backup_cron.sh --json           deterministic result payload
#   scripts/backup_cron.sh -- --retention 7 extra flags for scripts/backup.sh
#
# Exit codes: 0 pass (or another run already holds the lock), 1 the backup or its
# verification failed and the alert went out, 2 no stack / no config, 3 the backup failed
# AND the alert could not be delivered.
#
# The work is glucoseledger.backupcron; this file only fixes the interpreter and the import
# path, so the behaviour under cron is the behaviour under `make verify`. Alerting goes
# through the existing Hermes gateway (`hermes send`), never a token kept in this repo.
set -euo pipefail

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$REPO_ROOT"
export PYTHONPATH="$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export PY=${PY:-python3}

exec "$PY" -m glucoseledger.backupcron "$@"
