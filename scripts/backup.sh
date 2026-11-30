#!/usr/bin/env bash
# backup.sh — nightly Mongo dump into ~/backups/glucose/<YYYY-MM-DD>/ (BUILD_PLAN M2-T1).
#
#   scripts/backup.sh                      dump today, verify the artifact, keep the newest 14
#   scripts/backup.sh --json               same, as a deterministic JSON payload
#   scripts/backup.sh --retention 7        keep fewer dated directories
#   scripts/backup.sh --date 2026-11-30    write a named directory (drills, re-runs)
#
# Exit codes: 0 pass, 1 the dump or its verification failed, 2 no stack / no secrets file /
# no usable backup root — so a cron wrapper can tell "backup broken" from "host down".
#
# The work is glucoseledger.backup; this file only fixes the interpreter and the import
# path, so the behaviour under cron is the behaviour under `make verify`. The backup root
# defaults to $GLUCOSE_BACKUP_ROOT, then ~/backups/glucose, and is refused if it resolves
# inside this repository.
set -euo pipefail

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$REPO_ROOT"
export PYTHONPATH="$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export PY=${PY:-python3}

exec "$PY" -m glucoseledger.backup "$@"
