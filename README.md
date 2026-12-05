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
| `quality_flags` | `entry_id`, `flag` (`warmup`, `gap`, `compression_suspect`, `sensor_change`), `detail` | rebuildable; flags annotate, never delete |
| `metrics_daily` | per local day: `n`, `coverage_pct`, `gap_count`, mean, TIR/TBR/TAR, CV%, GMI, `insufficient_data`, `code_version` | no number below the gate (below) |
| `metrics_windows` | the same columns over `window_start` + `window_days` | same gate |

What the DDL itself refuses:

- **UPDATE, DELETE and `INSERT OR REPLACE`** on the three raw tables — `BEFORE` triggers
  `RAISE(ABORT)`. The connection sets `recursive_triggers`, because without it REPLACE
  deletes the conflicting row *without* firing the trigger and would silently rewrite
  history. `INSERT OR IGNORE` is the only write path onto an existing `_id`.
- **A glucose value that is not a positive integer** (`sgv = 0`, negative, or text) — a
  zero-fill or a forward-fill cannot be stored even by hand.
- **A metric below the data threshold** — `insufficient_data = 0` requires
  `coverage_pct >= 70`, `n >= 1` and every metric column non-NULL; `insufficient_data = 1`
  requires every metric column NULL. `min_n` is a metric-layer constant and lands in M4.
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

## Not a medical device

Descriptive statistics only. No diagnosis, no dosing, no safety alerting. See the
anti-goals in `PRD.md`.
