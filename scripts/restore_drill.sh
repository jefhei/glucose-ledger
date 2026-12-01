#!/usr/bin/env bash
# restore_drill.sh — restore the newest dump into a scratch container and reconcile the
# entry count against the live store (BUILD_PLAN M2-T2).
#
#   scripts/restore_drill.sh                      drill the newest backup
#   scripts/restore_drill.sh --date 2026-11-30    drill a named night
#   scripts/restore_drill.sh --json               same, as a deterministic JSON payload
#
# Exit codes: 0 the restored counts reconcile, 1 the artifact or the reconciliation failed,
# 2 no stack / no backup to drill / no docker — so a wrapper can tell "backup is not
# restorable" from "host is down".
#
# The work is glucoseledger.drill; this file only fixes the interpreter and the import
# path, so the behaviour under cron is the behaviour under `make verify`.
set -euo pipefail

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$REPO_ROOT"
export PYTHONPATH="$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export PY=${PY:-python3}

exec "$PY" -m glucoseledger.drill "$@"
