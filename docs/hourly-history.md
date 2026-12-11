# Hourly history, contract 4

Hourly history stores one Recorder long-term statistic row per complete hour.
The Recorder is the only store of record: the integration keeps no journal, plan,
proof or object store, and a consumer reads what is stored through
`get_hourly_coverage`. Contract 3 requests are rejected with an error naming
contract 4; consumers must be updated together with this release.

Turn it on with **Hourly history** in the entry's timing options. Quantities
whose hourly rows are written stop receiving daily values under their legacy
statistic IDs, which keep their existing history.

## Identities

`beestat_statistics.get_configuration` returns `hourly_statistics.history_v3` with
`contract_version`, `method_version`, `daily_policy`, `identity` and `quantities`.
The key name is kept from contract 3. `identity` holds the config-entry ID, the
normalized API origin and the hashed thermostat account anchors.

Each quantity entry is a descriptor.

### Descriptor

| Field | Meaning |
|---|---|
| `quantity_id` | `thermostat:<id>:<quantity>` or `sensor:<id>:<quantity>` within the entry |
| `thermostat_id` | Physical thermostat; for a room sensor, its owning thermostat |
| `sensor_id` | Room sensor ID, null for thermostat quantities |
| `quantity` | Semantic quantity, for example `fan_runtime_hours` or `temperature` |
| `kind` | `runtime` (`h`), `degree_days` (`°F·day`) or `measurement` |
| `logical_unit` | Unit of every bucket value |
| `method_version` | `five_minute_complete_hour_v3` |
| `statistic_id` | Native Recorder ID of the hourly rows; do not construct it from a slug |
| `legacy_statistic_ids` | Daily statistic IDs this quantity replaces |
| `representation` | How the stored mean maps to the logical value |

### Representation

| Field | Meaning |
|---|---|
| `kind` | `arithmetic_mean` |
| `native_field` | `mean` |
| `unit_of_measurement` | Native unit: `%` for runtime, `°F` for degree days and temperatures |
| `unit_class` | Native unit class |
| `logical_multiplier` | Native mean times this gives the hourly logical value: `0.01` for runtime, `1/24` for degree days |
| `v2_statistic_id` | Retired contract-2 statistic ID, kept for continuity |

Runtime is stored as a percentage rate, degree days as a mean temperature
departure and measurements as mean, minimum and maximum. Rows never carry a sum.

## Read history

`get_hourly_coverage` is read-only and answers from the Recorder after queued
writes have finished.

### Request

| Field | Meaning |
|---|---|
| `config_entry_id` | Entry to read |
| `contract_version` | Must be `4` |
| `quantity_ids` | 1 to 64 quantity IDs from `get_configuration` |
| `start` | Whole UTC hour, with an explicit offset |
| `end` | Whole UTC hour after `start`, at most 366 days later |
| `period` | `hour` or `day` |
| `daily_policy` | `complete_points_else_legacy_day` |

### Response

| Field | Meaning |
|---|---|
| `contract_version` | `4` |
| `identity` | As in configuration |
| `method_version` | `five_minute_complete_hour_v3` |
| `daily_policy` | `complete_points_else_legacy_day` |
| `start` | Requested start |
| `end` | Requested end |
| `period` | Requested period |
| `timezone` | Home Assistant time zone that bounds days |
| `series` | One entry per requested quantity, in request order |

### Series

| Field | Meaning |
|---|---|
| `descriptor` | The quantity's descriptor |
| `buckets` | One bucket per hour, or per local day for `period: day` |
| `summary` | Totals over the whole request |

### Hour bucket

| Field | Meaning |
|---|---|
| `start` | Bucket start (UTC) |
| `end` | Bucket end (UTC) |
| `value` | Logical amount, or the mean for a measurement; null unless the bucket has data |
| `min` | Measurement minimum, null for amounts |
| `max` | Measurement maximum, null for amounts |
| `reason` | Why the bucket is or is not usable; see below |
| `verified_hours` | Hours that are ready |
| `expected_hours` | Hours the bucket covers |
| `closed_hours` | Covered hours that have ended |
| `observed_amount` | Sum of ready amounts, null for measurements |
| `complete_total` | `observed_amount` when the bucket is complete |
| `source_basis` | `points`, `legacy_daily` or `unavailable` |
| `method_basis` | Method that produced the value |
| `eligible_intervals` | UTC intervals that make up the value of a complete bucket |

Hour reasons are `ready` (a valid stored row), `provisional` (the hour has not
ended, or the Recorder has no newer row yet, so it may still arrive) and
`missing` (the hour has passed and no valid row exists). A gap is never zero and
never an estimate.

### Day bucket additions

A `period: day` bucket uses local calendar days, so a day spans 23, 24 or 25
hours across a daylight-saving change. It carries every hour bucket field and:

| Field | Meaning |
|---|---|
| `calendar_start` | Start of the whole local day |
| `calendar_end` | End of the whole local day |
| `calendar_hours` | Hours in the whole local day |
| `point_observed_amount` | Amount from ready hours only |
| `observed_intervals` | UTC intervals of the ready hours |
| `coverage_reasons` | Count of hours per hour reason |

Day reasons add `partial` (some, not all, hours are ready) and `legacy_day`. A
whole closed day with at least one missing hour uses the legacy daily value when
the day is before the quantity's adoption and the saved time zone still matches;
complete hourly rows always win over a legacy value. Amount buckets use the
cumulative difference of the legacy statistic; measurements use the legacy mean.

### Summary

| Field | Meaning |
|---|---|
| `scope` | `query` |
| `start` | Requested start |
| `end` | Requested end |
| `verified_hours` | Ready hours |
| `expected_hours` | Hours requested |
| `closed_hours` | Requested hours that have ended |
| `eligible_hours` | Hours in complete buckets |
| `eligible_buckets` | Complete buckets |
| `legacy_days` | Days served from a legacy value |
| `coverage_reasons` | Count of hours per hour reason |

### Amount summary additions

| Field | Meaning |
|---|---|
| `observed_amount` | Sum of ready amounts |
| `complete_total` | `observed_amount` only when every bucket is complete, else null |
| `eligible_amount` | Sum over complete buckets |

### Measurement summary additions

| Field | Meaning |
|---|---|
| `observed_mean` | Mean of ready hour means |
| `observed_min` | Lowest ready minimum |
| `observed_max` | Highest ready maximum |
| `summary_basis` | `verified_point_hours` |

## Sync rule

Each scheduled or manual import, inside the existing import lock, runs one pass
for the enabled quantities:

1. Read the last 45 days of five-minute points and build hours. An hour is
   ready only with a valid sample in each of the twelve distinct five-minute
   slots and a source horizon that reaches the start of the last slot; nothing
   is invented.
2. Wait for queued Recorder writes, then read the stored rows.
3. Write a full row for every ready hour whose stored row is absent or differs
   from Beestat's value.

Both UTC hours of a local wall-clock hour that repeats when clocks fall back are
never ready from the runtime feed, which merges their slots: nothing is written
and a stored row is kept. The thermostat's time zone decides, else the
quantity's saved one; only `import_hourly_points` fills those hours.

A write is never null or clearing. An hour that was written and is no longer
ready keeps its row and logs a warning. A provider revision of a ready hour
overwrites the row. Rows edited by an administrator are authoritative: the pass
rewrites one only when Beestat's value differs from the stored row. A rerun with
nothing to change submits nothing, an interrupted pass resumes from the same
comparison, and a failed capture writes nothing and reports an error status.

The status sensor carries `hourly_history_status` (`idle`, `syncing`, `error`)
and `hourly_history_revision`, the time the last pass finished, including a pass
that changed nothing. The revision is not stored; it is empty after a restart until a pass ends.

## Import points from a file

`beestat_statistics.import_hourly_points` is an administrator action that fills
gaps from a file of raw five-minute points. Upload the file, then pass:

| Field | Meaning |
|---|---|
| `config_entry_id` | Entry to write |
| `file_id` | Uploaded file ID |
| `sha256` | Hex SHA-256 of the file content |
| `quantity_ids` | Quantities of a single thermostat or room sensor |
| `start` | Whole UTC hour |
| `end` | Whole UTC hour |

The file is a JSON array of up to 10,000 rows shaped like Beestat runtime rows,
each with a `timestamp` that carries an explicit UTC offset. The same hour rules
apply, with the latest timestamp in the file as the source horizon. The action
writes only ready hours that have no stored row and returns `written` and
`skipped`, a count per skip reason (`missing_slots`, `invalid_slots`,
`provisional` or `already_stored`). It requires hourly history to be enabled.

## Upgrading

Upgrading from v2026.12.x moves each adopted quantity's saved time zone and
adoption time into the entry options and turns hourly history on; no Recorder row
changes. The old journal file and `.objects` folder are no longer read and stay in
place and are now unused; delete them after taking a backup. An earlier release
cannot load a migrated entry, so a downgrade needs a backup taken before the
upgrade.
