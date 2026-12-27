# Deploying the Nightscout stack

Two containers on debian2 (`hostname: hermes`): `nightscout/cgm-remote-monitor:15.0.9`
and `mongo:4.4`. The compose file holds **no secret**; every value that could leak is a
required variable supplied at run time from `~/glucose/secret.env` (mode `0600`).

This file documents the **exposure model** (M1-T3, PRD F2). If a step below would publish
the stack anywhere but the LAN, the step is wrong.

## Exposure model

| Listener | Address | Reachable from |
|---|---|---|
| Nightscout UI + API | `${GLUCOSE_BIND_IP}:${GLUCOSE_PORT}` (one LAN IPv4, default port 1337) | the LAN only |
| MongoDB | compose network only — no `ports:` entry | the Nightscout container only |

What is deliberately absent, on this and every MVP deployment:

- **No port forward.** Never add one to the router for this stack. The compose file takes
  a required host address for exactly this reason: `${GLUCOSE_BIND_IP}` cannot be
  `0.0.0.0`, and the loader refuses that value outright.
- **No UPnP / NAT-PMP.** Docker does not create mappings by itself, and nothing here asks
  it to. Do not install a helper that does.
- **No reverse proxy and no public DNS name.** There is no TLS terminator in front of the
  stack, so `INSECURE_USE_HTTP=true` is honest rather than a downgrade being hidden.
- **No vendor cloud.** The data path is sensor → phone → this server. Nightscout is not
  configured to forward anywhere.

Why the strictness: a CGM series is a continuous health signal that also reveals meal
times, sleep and travel. It cannot be rotated like a password. LAN-only is the default and
the fallback, not a stepping stone.

Remote access is a separate task (M7-T3, Tailscale) with its own runbook:
`deploy/tailscale.md`. It does **not** change this file's rule: the phone joins an overlay
network, the server advertises only its one host address (`<bind_ip>/32`) and an ACL allow-list
of one destination (`<bind_ip>:<port>`) admits it; the router still forwards nothing and the
stack still listens only on the LAN address.

The optional Grafana dashboard (M7-T4) is a **second LAN-only listener** on
`${GLUCOSE_BIND_IP}:3000`, with its own runbook: `deploy/grafana.md`. It is not in the
compose file, not in the tailnet ACL, and not on the report's path; it reads the SQLite
mirror read-only (`queryMode: readonly`, SELECT-only queries, never `imports_raw`).

## Required configuration

`~/glucose/secret.env`, owned by the deploying user, mode `0600`:

```
API_SECRET=<32+ random bytes, hex — never printed, never committed>
GLUCOSE_READ_TOKEN=<subject access token from the Nightscout admin UI, e.g.
                     drillreade-3f9a1c2d4b5e6f70; a legacy 16 hex token is also accepted>
GLUCOSE_BIND_IP=<this host's LAN IPv4 address>
# optional, with the defaults shown:
GLUCOSE_HOST=<address the API client dials; defaults to GLUCOSE_BIND_IP>
GLUCOSE_PORT=1337
DISPLAY_UNITS=mg/dl
```

`glucoseledger.config.load_config()` is the only reader: it refuses a missing file, a
group/world-readable mode, a short secret, an all-interfaces bind address, or a
`DISPLAY_UNITS` outside `mg/dl | mmol`, and its error text names the key and the fix
without echoing a value. It has no default secret — generate one before the first start.

## Nothing secret in a commit (M1-T6)

```sh
make secretcheck     # exit 0 clean, 1 a credential is tracked, 2 the scan could not run
```

`glucoseledger.leakguard` scans the files `git ls-files` reports — untracked paths are
correctly out of scope, since only a tracked file can be committed — for credential
shapes (`API_SECRET` with a real value, JWT, `user:password` or a token in a URL, a bare
subject token, a bearer credential) and, when `~/glucose/secret.env` exists, compares its
`API_SECRET` and read token verbatim against every one of those files. The verbatim tier
has no allowlist; the shape tier allows exactly four documented dummies by exact value.
Findings name the path, the line and the rule, and never the value.

A `FAIL` is not a lint error: the value is in the history now. Rotate it — regenerate
`API_SECRET`, which re-derives every subject token (see above) — rather than deleting the
line and pretending it did not happen.

## Hardening environment

Set in the compose file, not overridable by accident:

- `AUTH_DEFAULT_ROLES=denied` — an unauthenticated caller gets no role, so `/api/v1/entries`
  answers 401 rather than a glucose series. `readable`, `careportal` and `admin` are all
  wrong here.
- `TIME_FORMAT=24` — quoted, because compose needs a string and `24` would parse as an int.
- `DISPLAY_UNITS=${DISPLAY_UNITS:-mg/dl}` — rendering only. Stored `sgv` stays mg/dL as
  delivered and every metric is computed in mg/dL; switching the display unit must never
  convert a stored value.

## Validate without starting anything

```sh
docker compose --env-file ~/glucose/secret.env -f deploy/docker-compose.yml config
```

A missing `API_SECRET` or `GLUCOSE_BIND_IP` fails this render loudly. It is a static
check — it does not prove the running bind.

## Operate the stack (M1-T5)

```sh
make stack-up        # compose up -d, then wait until the access contract answers
make stack-status    # container state, volume presence, current 401/200 contract
make stack-down      # compose down — containers only, the data volume stays
make stack-cycle     # survivability proof: count, down, up, count again, re-probe
```

All four drive `src/glucoseledger/stackctl.py` and pass `--env-file
~/glucose/secret.env` explicitly; `STACK_ENV`, `STACK_COMPOSE` and `STACK_PROJECT`
override that (that is how the drill below ran against a throwaway project). Exit codes
follow `make authcheck`: `0` pass, `1` the check failed, `2` no stack.

`make stack-cycle` is the M1 exit criterion ("restart survives `docker compose
down`/`up`"). It reads the entry count from inside the compose network, runs `compose
down` — **never `-v`**, because a volume that survives `down` is the whole point —
confirms the volume still exists, brings the stack back with `compose up -d`, waits for
the token read to answer, counts again, and re-runs the 401/200 proof. It fails if the
count falls, the volume is gone, the stack does not come back, or the store comes back
readable without a token. It restarts the service briefly; it does not touch the data.

Measured 2026-11-28 against this compose file, throwaway project on `127.0.0.1:1338`
with 3 seeded entries:

```
stack cycle: http://127.0.0.1:1338 (project glucose-ledger-drill)
  volume glucose-ledger-drill_mongo_data: present
  reachable: yes
  auth before -> PASS; after -> PASS
  entries before -> 3; after -> 3
  result: PASS
```

13.9 s wall clock for the stop/start. The drill project was then removed with
`docker compose -p glucose-ledger-drill down -v`; the production project was never
started. `make verify` runs the non-disruptive half (status + volume present) against a
deployed stack and skips visibly when there is none.

## Back up the store (M2-T1)

```sh
make backup                      # dump, verify, record counts, keep the newest 14 days
make backup BACKUP_ROOT=/tmp/bk  # a scratch root, for a drill
```

`make backup` runs `scripts/backup.sh` → `glucoseledger.backup`. Each run:

1. **dumps inside the container** — `mongodump --db nightscout --gzip --archive` via
   `compose exec` on the `mongo` service. No published port, no `mongodump` on the host,
   no connection string with a credential in it.
2. **writes** `~/backups/glucose/<YYYY-MM-DD>/nightscout.archive.gz`, mode `0600`, with
   the dated directory and the root at `0700`. The dump streams to a `.partial-` name and
   is only renamed into place after it passes inspection, so a half-written archive never
   sits where the restore drill would look.
3. **verifies the artifact** — a zero-byte file, or one that is not gzip, fails the run
   (exit `1`). A failed night leaves the previous dumps alone and **does not rotate**:
   losing history to a bad night is the worst possible order of operations.
4. **records what it holds** — `manifest.json` beside the archive with `entries`,
   `treatments`, `bytes`, `sha256` and `created_utc`, taken after the dump finished. Those
   counts are what the M2-T2 restore drill reconciles; a backup nobody counted is a hope.
5. **rotates by count, not by age** — the newest 14 dated directories are kept
   (`BACKUP_RETENTION`, default `14`). A week of missed runs must not age the only good
   dump out, which is exactly what an age-based prune does once the runs stop. Only real
   directories named `YYYY-MM-DD` are candidates; a `manual-keep/`, a file named like a
   date, or a symlink is never touched.

The backup root defaults to `$GLUCOSE_BACKUP_ROOT`, then `~/backups/glucose`, and is
refused if it resolves inside this repository — the checkout holds no health data. Exit
codes: `0` pass, `1` the dump or its verification failed, `2` no stack / no `secret.env`
/ no usable root, so a cron wrapper can tell "backup broken" from "host down" without
parsing prose. `make verify` runs the offline half of this; the live dump test skips
visibly when no stack is deployed.

## Drill the restore (M2-T2)

```sh
make drill                        # restore the newest dump into a scratch container
make drill BACKUP_ROOT=/tmp/bk    # a named root
bash scripts/restore_drill.sh --date 2026-11-30   # a named night
```

An unverified backup is a hope, so the drill restores one and compares three counts:
the **manifest** written after the dump (M2-T1), the **restored** count read back out of
the scratch container, and the **live** count of the production collection. All three are
printed, and every failure names both numbers involved:

- `restored > 0` — a restore of nothing proves nothing;
- `restored <= manifest` — the manifest is written after the dump, so it is an upper
  bound; a shortfall beyond the documented 1% tolerance (never less than one row) means
  the archive does not hold what the dump recorded;
- `restored <= manifest <= live` — live is append-only; a live count below the dump is
  data loss and is named as such.

The newest dated directory is always the one drilled, and a newest directory with no
`nightscout.archive.gz` fails the drill rather than falling back to an older night: the
PRD's invariant is about *yesterday's* artifact. Before any container starts, the
archive's size and SHA-256 are checked against `manifest.json`, so a truncated, swapped or
rotted file is reported as such.

The scratch container is isolated structurally:

- `--network none` — no route to the LAN or to the production Mongo;
- `--tmpfs /data/db` — the restored copy lives in RAM and dies with the container, so the
  health data is never written to a second place on this host;
- no `-p`, no `-v`: the archive is **streamed** into `mongorestore` over `docker exec -i`,
  so no port is published and nothing from `~/backups/` is bind-mounted;
- the image is read from the running mongo container, so the drill restores with the same
  Mongo major the store actually uses.

Cleanup (`docker rm -f glucose-ledger-drill-<YYYYMMDD>`) runs on every path, including a
failed restore; a container that survives it turns the drill red. The drill never writes to
the production store: the only two commands aimed at the production project are the
read-only ones the backup job already uses (`compose ps` and an in-container
`countDocuments`).

Exit codes: `0` the counts reconcile, `1` the artifact or the reconciliation failed, `2` no
stack / no dump to restore / no docker. Elapsed time is printed by every run and must stay
under the PRD's 15-minute budget; the measured figure for this host is recorded in M2-T4.
`make verify` runs the offline half of this; the live drill skips visibly when no stack or
no backup is present.

## Drill runtime (M2-T4)

Measured on debian2, 2026-12-03, against a throwaway compose project (`gl-m2t4`: one
`mongo:4.4` service, no published port, its own named volume) seeded with a year of
readings. The production project was never started; the artifact was a real `make backup`
output, so the SHA/size check ran too:

```
restore drill 2026-12-03 <- /home/jeff/.hermes/cache/scratch/m2t4.Q4QB7N/backups
  archive: nightscout.archive.gz — 1144142 bytes
  entries: manifest 105120, restored 105120, live 105120 (0 new since the dump)
  treatments: manifest 1460, restored 1460, live 1460 (0 new since the dump)
  scratch container: glucose-ledger-drill-20261203 (mongo:4.4), removed
  elapsed: 3.4 s
  result: PASS
```

**3.4 s**, then 3.3 s on the immediate repeat; 2–3 s of wall clock including the wrapper.
The artifact behind that figure: 105,120 entries and 1,460 treatments in a 1.14 MB gzip
archive. Against the 15-minute budget that is ~99.6 % headroom, and the restore step's own
ceiling (`RESTORE_TIMEOUT`, 900 s) is never approached.

The cost is fixed overhead, not rows: start the scratch container, wait for `ping`, stream
the archive, count two collections, remove. The same host drilled 30 days of readings
(8,640 entries, 120 treatments, 95 KB archive) in 2.4 s / 2.3 s — twelve times the rows for
about one extra second. The budget therefore protects against a stuck daemon (cold page
cache, a `mongod` that never answers), and a run that exceeds `RESTORE_TIMEOUT` fails the
drill instead of hanging the job.

Re-measure rather than trust this: `make drill` prints its own `elapsed:` line beside the
three counts, and both measured runs ended with the scratch container removed
(`docker ps -a --filter name=glucose-ledger-drill` empty).

## Cron the backup (M2-T3)

```sh
make backup-cron                                    # the nightly entry point
bash scripts/backup_cron.sh --dry-run               # print the alert, send nothing
make backup-cron BACKUP_CRON_ARGS=--dry-run         # the same, through make
GLUCOSE_ALERT_TARGET=telegram:123456789 make backup-cron   # a different destination
```

`scripts/backup_cron.sh` → `glucoseledger.backupcron` runs `scripts/backup.sh` (the same
entry point a human runs), and then:

- **passes silently** — exit `0`, nothing on stdout, one line in the log. A channel that
  beeps every night is a channel nobody reads.
- **alerts on failure** through the existing gateway: `hermes send --to telegram` with the
  message on stdin. No bot token is read, stored or printed by this repo, and the backup's
  own output is redacted for token/password assignments and for credentials embedded in a
  MongoDB connection URI before it can be forwarded off the host.
- **names the exit code, the backup root, the newest good backup on disk** and the last
  eight lines of the backup's output. A stack that is down (exit `2`) is worded as *not
  run*, not as a corrupt artifact: the two need different fixes.
- **never prints a delivered alert again.** If the runner is itself a Hermes cron job, its
  stdout is republished to the same chat; the push already carried the message. Only
  `--dry-run`, `--json`, and the undelivered fallback write to stdout.

Exit codes: `0` pass **or another tick holds the lock**, `1` the backup failed and the
alert went out, `2` no stack / no config (alert went out), `3` the backup failed **and**
the alert could not be delivered — that one is the loud state, because it means nobody
will hear about tomorrow's failure either; the full message is then printed to stdout so
the runner's own report carries it.

Two ticks cannot overlap: a `flock` on `~/glucose/logs/backup.lock` makes the second run a
logged no-op that exits `0`. The append-only log at `~/glucose/logs/backup.log` (mode
`0600`, directory `0700`) holds one line per run — status, exit code, whether the alert was
sent — and never the backup's output.

Measured on debian2, 2026-12-02 (no stack deployed, so the intended path is the exit-2
alert; `--dry-run` printed it and sent nothing):

```
GlucoseLedger backup NOT RUN (exit 2) — 2026-12-02
the store was not backed up: no stack, no secrets file, or no usable backup root. ...
backup root: /home/jeff/backups/glucose
last good backup: none on record
output (last 2 lines):
  backup: NO STACK — /home/jeff/glucose/secret.env: no secrets file. ...
log: /home/jeff/glucose/logs/backup.log
next: make stack-status on debian2; see deploy/README.md § Back up the store
```

With `hermes` made unreachable the same run exited `3` and printed the message as the
fallback; holding the lock in a second process made the run exit `0` with
`status=skipped` in the log.

**Installing the schedule is a hand-off, not part of this repo's build.** The nightly
Hermes cron job (or a systemd timer) that calls `bash scripts/backup_cron.sh` from
`~/code/github/glucose-ledger` is created once, deliberately, by the operator — scheduled
jobs are never created from an unattended build run.

## Cron the sync and the weekly report (M5-T3)

```sh
make sync-cron                                  # nightly: one ETL run, silent on success
bash scripts/report_cron.sh sync --dry-run      # print the failure alert, send nothing
make report-cron VAULT_DIR=/path/to/vault       # weekly: report -> vault note + Telegram
make report-cron REPORT_CRON_ARGS=--dry-run     # print what Telegram would get, write nothing
```

`scripts/report_cron.sh` → `glucoseledger.reportcron` has two jobs sharing one log, one
no-overlap lock pattern and one alert path (`hermes send --to telegram` on stdin, no token
in this repo):

**`sync` (nightly).** Runs `python -m glucoseledger sync` — the same entry point as
`make sync` — in its own process, and:

- **passes silently** — exit `0`, empty stdout, one log line with the inserted counts when
  the CLI's JSON report can be read (`job=sync status=pass exit=0 inserted_entries=4 …`);
- **alerts on failure**: exit `1` is an unreadable page or a refused row (nothing from that
  page was written); exit `2` is a config, secrets-file or schema problem and is worded as
  *did not start*, because a retry will not change it. The alert names the exit code, the
  mirror path and the tail of the sync's redacted output;
- exits `3` when the alert itself could not be delivered, with the alert printed to stdout
  as the fallback.

**`report` (weekly).** Computes the M5-T1 report contract, renders the markdown (M5-T1) and
the caveat block (M5-T2) with it, then delivers to **both** destinations:

1. a vault note at `<vault>/GlucoseLedger/<window_end>-weekly.md`, mode `0600` in a `0700`
   folder, byte-identical to the rendered markdown, written by an atomic rename and
   overwritten in place — re-running the same week leaves one note, not two;
2. the same markdown to Telegram via `hermes send --to telegram`.

The vault root comes from `--vault-dir` (make: `VAULT_DIR=`), else `$GLUCOSE_VAULT_DIR`,
else the path printed by `rpi4-vault` (the gvfs SFTP mount of the rpi4 vault). A missing or
unreadable vault directory is never created: the run sends an explicit `NOT DELIVERED`
alert to Telegram and exits `3`, because a local folder silently standing in for the mount
would hide every note on the wrong host. If the note landed but the Telegram push failed,
the report markdown is printed to stdout (the runner's own output carries it) and the run
exits `3`.

Under the data gate (`insufficient_data`) the report is still rendered and delivered as
text to both destinations, exit `0` — a refused window is a delivered answer, not a
delivery failure.

Telegram caps a message at 4096 characters, so above ~3500 characters the flags list is
shortened from the end with a line naming how many flags were left in the vault note. The
caveat block is never cut (the PRD `[review]` invariant asks for it verbatim) and the vault
note always carries the full markdown.

Exit codes (both jobs): `0` pass, skipped (another tick holds the lock) or dry run; `1` the
report could not be computed / the sync failed and the alert went out (sync also returns
the CLI's `2`); `3` not delivered. Lock and log live at `~/glucose/logs/report.log` (`0600`)
with `report.sync.lock` / `report.report.lock`; an append-only one line per run. A delivered
alert is not printed again — a Hermes cron job's stdout is republished to the same chat.

Measured on debian2, 2026-12-18 against a seeded fixture mirror (the four fixture days) and
a missing secrets file — both `--dry-run`, nothing sent, no note written:

```
$ PYTHONPATH=src python3 -m glucoseledger.reportcron report --db /tmp/mirror.sqlite \
    --window-days 4 --dry-run --today 2026-12-18
# GlucoseLedger report

Window: 2026-11-10 to 2026-11-13 (4 day(s), America/Chicago)

## Coverage
- Coverage: 91.6% (1055 of 1152 expected 5-minute readings present)
- Readings present: 1055 (analysed: 1047, excluded by flags: 8)
...
```

```
$ PYTHONPATH=src python3 -m glucoseledger.reportcron sync --db /tmp/mirror.sqlite \
    --secret-env /tmp/missing.env --dry-run --today 2026-12-18
GlucoseLedger sync FAILED (exit 2) — 2026-12-18
the sync did not start: a config, secrets-file or mirror-schema problem (fix the setup; a retry will not change the answer).
mirror: /tmp/mirror.sqlite
output (last 2 lines):
  error: /tmp/missing.env: no secrets file. Create it with the required keys and mode 0600:
    install -m 600 /dev/null /tmp/missing.env
log: /home/jeff/glucose/logs/report.log
next: make sync on debian2; see deploy/README.md § Cron the sync and weekly report
```

**Installing the two schedules is a hand-off, not part of this repo's build** — the M2-T3
rule applies here too. Created once by the operator on debian2. Each wrapper under
`~/.hermes/scripts/` is two lines, e.g. `cd ~/code/github/glucose-ledger && bash
scripts/report_cron.sh sync` (or `report`); with `--no-agent` the script is the job and its
stdout is delivered verbatim (the wrapper is silent on success; the report is pushed by
its own `hermes send`):

```sh
hermes cron create "0 22 * * *" --name glucose-nightly-sync \
  --no-agent --script ~/.hermes/scripts/glucose-sync-cron.sh
hermes cron create "0 9 * * 1" --name glucose-weekly-report \
  --no-agent --script ~/.hermes/scripts/glucose-report-cron.sh
```

Before arming them, read one report yourself: `bash scripts/report_cron.sh report
--dry-run` prints exactly what the chat would get and writes nothing; the real wording
sign-off is H4.

## Prove the bind is LAN-only

```sh
docker compose --env-file ~/glucose/secret.env -f deploy/docker-compose.yml ps
ss -ltnp 'sport = :1337'   # host address must be the LAN IPv4, never 0.0.0.0 or [::]
```

Then from a second device on the LAN:

```sh
curl -s -o /dev/null -w '%{http_code}\n' http://${GLUCOSE_BIND_IP}:${GLUCOSE_PORT}/api/v1/entries
```

`401` is the expected and passing answer; a JSON array means `AUTH_DEFAULT_ROLES` is
wrong and the stack comes down before anything else is investigated (M1-T4 automates
this check — see the next section). From outside the LAN the same request must not
resolve or connect at all.

The authorised form is `http://<token>@${GLUCOSE_BIND_IP}:${GLUCOSE_PORT}/api/v1`, which
is what xDrip+ is pointed at. Nightscout 15 access tokens are per-subject strings of the
form `<name-abbrev>-<16 hex>` (measured on 15.0.9, 2026-11-28: a subject named
`drill-reader` gets `drillreade-<16 hex>`); the admin UI shows the token, and
`GET /api/v2/authorization/subjects` returns it. That API's admin credential is
`sha1(API_SECRET)`, sent as the `api-secret` header — the raw secret is not accepted.
Rotating `API_SECRET` re-derives every subject's token, which is the intended revocation
path and the reason the secret never leaves the `0600` file. Nightscout 14 and older used
a 16 hex `sha1` prefix; the config loader still accepts that form.

## Prove the access contract (M1-T4)

`make authcheck` sends the two requests the build test asserts, against the stack that
`~/glucose/secret.env` points at:

```sh
make authcheck            # or: PYTHONPATH=src python3 -m glucoseledger.authprobe
PYTHONPATH=src python3 -m glucoseledger.authprobe --json     # deterministic payload
```

- unauthenticated `GET /api/v1/entries.json?count=1` must answer **401**. A `200` is
  reported as `EXPOSED` and fails, whatever else is true of the stack;
- the same path with the read token must answer **200** and return an entries array. A
  `200` whose body is a login page is not an accepted read.

Both authorised URL forms Nightscout accepts are tried, in this order, and the output
names the one that answered:

```
http://<token>@<host>:<port>/api/v1                        # userinfo form, used by xDrip+
http://<host>:<port>/api/v1/entries.json?token=<token>     # query form
```

Exit codes: `0` pass, `1` the contract is broken (open read, rejected token, or a `200`
that is not an entries array), `2` no stack or no config — so a cron wrapper can tell
"exposed" from "down" without parsing prose. Redirects are never followed: a `3xx` is
recorded as a failure, because a redirect that lands on a `200` proves nothing about
the anonymous answer.

Inside `make verify` the same proof runs as `tests/test_auth_probe.py`. With no stack
deployed it **skips visibly** (`skipped: no deployed stack ...`) instead of passing: a
green auth test with nothing to prove against would be a false green. Bring the stack
up and re-run `make verify` before treating M1 as done.

## Mongo is pinned, on purpose

`mongo:4.4` is the newest major that runs on this host: the debian2 CPU has no AVX and
MongoDB 5.0+ dies with SIGILL (`exit=132`), measured 2026-11-24 (see `../spike/README.md`).
Two consequences to keep in mind:

- Never point a newer Mongo major at the existing data directory. Take a dump first
  (M2-T1), restore into a fresh volume, then upgrade.
- Never replace the tag with `latest`. Both images are pinned by tag and a test fails the
  build if that stops being true.

## Off-LAN uploads over an overlay network (M7-T3)

```sh
make overlay-policy          # host route, join command and tailnet ACL fragment
make overlay-status          # probe the host: 0 pass, 1 contract broken, 2 not joined
```

The full runbook — what changes, what does not, the operator hand-off for installing
Tailscale and approving the route, and the probe contract — is `deploy/tailscale.md`.
In one paragraph: debian2 advertises exactly `<bind_ip>/32` (one host, not the LAN prefix),
the tailnet ACL allows `tag:glucose-phone` to reach `<bind_ip>:<port>` and nothing else, and
xDrip+ keeps its LAN URL. Funnel, exit-node advertisement and tailnet SSH are refused by the
policy self-check and by the probe.

## Operating notes

- `restart: unless-stopped` on both services; a host reboot brings the stack back.
- The Mongo data lives in the named volume `glucose-ledger_mongo_data`; the fixed project
  name keeps that identity regardless of the directory the file is run from.
- Plain HTTP on the LAN is the MVP's only transport. Do not put this stack on a public
  host, a shared VLAN, or a coffee-shop network.
