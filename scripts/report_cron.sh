#!/usr/bin/env bash
# report_cron.sh — the cron entry point for the nightly sync and the weekly report (M5-T3).
#
#   scripts/report_cron.sh sync                  pull new entries/treatments; silent on success
#   scripts/report_cron.sh sync --dry-run        print the alert instead of sending it
#   scripts/report_cron.sh report                render the weekly report -> vault note + Telegram
#   scripts/report_cron.sh report --dry-run      print what Telegram would get; write/send nothing
#   scripts/report_cron.sh report --json         deterministic result payload
#
# Exit codes: 0 pass, skipped (another tick holds the lock) or a dry run; 1 the run failed
# and the alert went out (sync also returns the CLI's 2 for a config/schema problem); 3 not
# delivered — the message could not be pushed or the vault note could not be written.
#
# The work is glucoseledger.reportcron; this file only fixes the interpreter and the import
# path, so the behaviour under cron is the behaviour under `make verify`. Delivery goes
# through the existing Hermes gateway (`hermes send`), never a token kept in this repo.
set -euo pipefail

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$REPO_ROOT"
export PYTHONPATH="$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export PY=${PY:-python3}

exec "$PY" -m glucoseledger.reportcron "$@"
