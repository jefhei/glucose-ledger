# Fixtures — the specification for everything downstream

These payloads are **synthetic**. They are not Jeff's readings, not a clinical reference,
and not a claim about any device: they exist so the ETL, the flag rules and the metrics
have shapes to be written against — a complete day, a hole, a warmup, an artefactual dip,
and an offline CSV that overlaps live data.

Nothing in this directory is hand-edited. Every file is written by
`scripts/make_fixtures.py`, which reads no clock, no environment and no random source: the
values come from a fixed formula over minutes-since-local-midnight, so two runs produce
byte-identical files. `tests/test_fixtures.py` regenerates the set into a temporary
directory and fails the build if a single byte differs — if a fixture needs to change, the
generator changes (and this README with it), never the JSON.

Regenerate:

```bash
python3 scripts/make_fixtures.py            # rewrite fixtures/
python3 scripts/make_fixtures.py --out /tmp/fx   # write elsewhere (what the test does)
```

## Files

| File | Local day (America/Chicago) | Rows | Coverage | What it is for |
|---|---|---|---|---|
| `entries_clean_day.json` | 2026-11-10 | 288 | 100.0% | 5-min cadence, no missing samples. The reference day |
| `entries_gap_day.json` | 2026-11-11 | 216 | 75.0% | One 6-hour hole, 02:00–08:00 local |
| `entries_warmup_day.json` | 2026-11-12 | 263 | 91.3% | Sensor inserted at 00:00; nothing reported for the 2-hour warmup |
| `entries_compression_day.json` | 2026-11-13 | 288 | 100.0% | Overnight 92 → 48 → 95 dip with no missing samples |
| `entries_sparse_day.json` | 2026-11-14 | 192 | 66.7% | 8-hour daytime hole (08:00–15:55); below the 70% gate, so the report refuses |
| `treatments_sensor_start.json` | 2026-11-12 00:00 | 1 | — | The `Sensor Start` event that dates the warmup window |
| `treatments_meals.json` | 2026-11-10..12 | 6 | — | Meal treatments for the postprandial helper (M4-T6), plus one `Note` that is not a meal |
| `lingo_export.csv` | 2026-11-11 | 288 | 100.0% | Lingo-style offline export of the **same day** as the gap |

Coverage is `rows / 288`, 288 being a 5-minute day.

Measured from the committed files at generation time (2026-12-04):

| File | min | max | mean | sd | > 180 | < 70 |
|---|---|---|---|---|---|---|
| clean day | 89 | 192 | 124.6 | 25.2 | 6 | 0 |
| gap day | 89 | 192 | 132.4 | 24.2 | 6 | 0 |
| warmup day | 101 | 192 | 132.1 | 20.6 | 7 | 0 |
| compression day | 48 | 192 | 123.8 | 26.5 | 6 | 4 |
| sparse day | 89 | 192 | 117.7 | 27.0 | 6 | 0 |

The clean day carries a short dinner excursion above 180 so time-above-range is not
structurally zero, and no reading below 70, so it is not a low day. The compression day is
the only fixture with readings below 70.

## Nightscout payload contract

Each `entries_*.json` is an array shaped like a `/api/v1/entries.json` response, using only
the fields the PRD names as used:

```
_id        24-char lowercase hex (Mongo ObjectId shape); unique within a payload
sgv        int, mg/dL, never converted in place
date       int, epoch milliseconds, UTC
dateString ISO 8601 local rendering with an explicit offset, e.g. 2026-11-10T00:00:00.000-06:00
type       "sgv"
direction  Nightscout trend vocabulary, incl. "NOT COMPUTED"
device     "xDrip-LimiTTer"
delta      int mg/dL per 5 min, or null when there is no adjacent sample to compare with
```

- `dateString` is display text. `date` is the sort key, and the two are asserted to describe
  the same instant.
- `delta` is `null` (and `direction` is `"NOT COMPUTED"`) on the first row of a payload and
  on the first row after a hole. A delta computed across six missing hours would be a
  fabricated slope, so the fixture does not contain one.
- `direction` follows Nightscout's published thresholds on `delta` (mg/dL per 5 min):
  `≤ -3.5 DoubleDown`, `≤ -2 SingleDown`, `≤ -1 FortyFiveDown`, `< 1 Flat`, `< 2 FortyFiveUp`,
  `< 3 SingleUp`, else `DoubleUp`.

## The gap day: a hole is a hole

Last reading before the hole is **01:55**, next is **08:00** — 72 expected samples
(6 h × 12/h) are absent, and there are no rows inside 02:00–07:55. Nothing is written in
their place: no interpolation, no forward-fill, no zero-fill, not even a placeholder row.
Coverage is 216/288 = 75.0%, which is above the 70% min-data gate, so this day still
produces a metric — with its hole visible in the gap count. The neighbouring values
(91 at 01:55, 105 at 08:00) are unrelated points, not the ends of a drawn line.

## The warmup day: dated by a treatment, not by a guess

The entries alone cannot say when a sensor started, so the warmup window is dated by
`treatments_sensor_start.json` (`eventType: "Sensor Start"`, 2026-11-12T00:00:00-06:00).
The sensor reports nothing for 120 minutes, so the first row is 02:05 — 25 samples absent.

After warmup the curve carries a decaying artefact on top of the base day model. Measured
against the clean day, same clock windows: **+23.8 mg/dL** (02:05–04:00), **+11.7**
(04:00–06:00), **+6.4** (06:00–08:00). The fixture claims only that the early readings sit
away from the settled curve and converge back to it; it makes no claim about the direction
or size of a real Stelo warmup error.

The 2-hour length is a fixture parameter, not a vendor constant — the flag rule needs a
window, and M4-T2 can be written against this one.

## The sparse day: under the gate, refused in text (M5-T5)

The day the reader was off for the daytime: rows from **00:00 to 07:55** and again from
**16:00 to 23:55**, nothing in between. One 8-hour hole (07:55 → 16:00), 96 samples absent,
**192 of 288 = 66.7% coverage** — just under the 70% floor of the data gate — while `n` is
192, far above the 12-reading floor. So the refusal on this day is the *coverage* half
alone.

That is the shape a refused window has to look like downstream: coverage is reported, the
hole is a hole (no rows were written inside 08:00–15:55, and `delta` is `null` on both
sides of it), every metric field is `null`, and the report still renders — as text, to the
vault note and to Telegram — instead of being skipped. `tests/test_insufficient_e2e.py`
drives this fixture from the SQLite mirror through the report and cron CLIs to both
destinations.

## The compression day: the signature the flag rule is defined against

Overnight, on a 5-minute grid, no data missing:

```
02:45  92      02:50  71      02:55  56      03:00  48 (nadir)
03:05  52      03:10  66      03:15  78      03:20  86
03:25  92      03:30  95      03:35  95
```

Night-time, sharp fall, four consecutive readings below 70, recovered to the pre-dip level
within 30 minutes. That is the shape `compression_suspect` (M4-T2) looks for: a single
plausible sensor artefact, not a trend. The rows are all present — a compression dip is a
value problem, not a coverage problem, and deleting it would be exactly what the
"never delete a flagged reading" invariant forbids.

## The meal treatments: a meal is a logged event, not a guess

`treatments_meals.json` is the `treatments_raw` companion for the postprandial helper
(M4-T6). It holds three `Meal Bolus` events on the clean day at the fixture's excursion
starts (08:05 breakfast 45 g, 12:20 lunch 60 g, 18:30 dinner 90 g), one `Carb Correction`
(gap day 12:20, 40 g), one `Meal Bolus` (warmup day 08:05, 45 g), and one `Note` at
10:00 on the clean day that carries no carbs and is **not** a meal. Every meal's 15-minute
pre-meal baseline and 2-hour response window are inside live data: the gap-day lunch is
after the six-hour hole ends (08:00), and the warmup-day breakfast is after the 2-hour
warmup ends (02:00). The `Note` is deliberate: an event type outside `Meal Bolus` /
`Carb Correction` must not produce a postprandial row.

## The CSV: deliberately dangerous

`lingo_export.csv` is a Lingo-style daily export of **the same day as the gap fixture**,
with all 288 samples present. That overlap is the point: any code that unions
`imports_raw` into the live series would silently close the six-hour hole and inflate the
day to 100% coverage. The invariant "`imports_raw` is never joined into a live metric" has
a fixture that will actually catch it.

Three properties the importer (M3-T5, and the M6-T1 normaliser downstream of it) handles,
all present on purpose:

- **Header** is exactly `Timestamp,Glucose (mg/dL)` and timestamps are **local wall clock
  without an offset** (`2026-11-11 14:35`). The importer must attach `America/Chicago`
  explicitly — never the system default.
- **Two blank glucose fields** at 14:35 and 14:40 (the vendor device recorded a sample it
  could not value). They must be skipped, never read as 0.
- **No units column, no metadata row.** Units are mg/dL by convention and by the header.

The values are the same day model offset by +1/+2 mg/dL — a second device, so the export is
a different series rather than a copy of the live rows. Over the 214 rows that overlap live
data, not one value equals the live reading at the same minute, which is what lets the
M3-T5 test tell a union from a mirror.

The column set is a stand-in shape, not a verified vendor schema. The M6-T1 normaliser is
source-agnostic — it already projects stored `source='clarity'` rows, tagged `import:clarity`
— but `importer.SUPPORTED_HEADERS` still recognises only this Lingo header and refuses
anything else rather than guessing at a Clarity file nobody has seen. Re-check the Lingo
column set against one real export, and add Clarity's once one exists. The trap (a full day
overlapping a live hole) survives any column rename.

## What is not here

- No real readings, and none of Jeff's history.
- No treatments beyond the two fixture files: one `Sensor Start` (warmup) and the meal
  events for M4-T6. A real meal log arrives with the phone in M0; the postprandial helper
  is written against these synthetic events.
- No calibration rows (`type: "cal"`) or meter readings (`type: "mbg"`); the mirror schema
  accepts them, but no consumer exercises them yet.
