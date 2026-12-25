# Using Beestat Statistics

This guide assumes the integration is already set up; see
[Installation and connection](../README.md#get-connected) if it is not.

## Choose what to include

Open the Beestat Statistics entry under **Settings → Devices & services**, then
open its options.

- **Choose Beestat sources** selects thermostats and room sensors for entities
  and future imports. Newly discovered active sources are included unless
  explicitly excluded. Excluding a source requires confirmation; its existing
  Recorder statistics remain. Inactive sources can be included deliberately.
  Hourly history follows the same selection.
- **Confirm automatic mappings** previews available HomeKit matches and saves
  them as explicit entity-registry references. Review again if the preview
  changes before save.
- **Map a thermostat** selects its climate, temperature, occupancy, and motion
  entities and configures its filter policy.
- **Map a room sensor** selects its local entities, optional owning-thermostat
  override, and temperature, air-quality, CO2, and TVOC imports.

Map entities representing the same physical device. A device cannot supply two
mappings of the same type; a thermostat probe from another integration needs a
matching hardware serial. Saved registry references follow entity renames.
Clearing an entity override permits automatic matching again. Conflicts disable
affected device linking and temperature projections and create a Repair.
Beestat entities appear on matched devices or integration-owned fallback devices.
An explicitly selected Ecobee built-in probe remains distinct from the displayed
thermostat temperature, which may combine rooms. If the selected probe becomes
unavailable, the displayed temperature does not replace it.

**Import timing** controls scheduled syncs and Recorder imports:

| Option | Default | Allowed range |
| --- | --- | --- |
| Point-history lookback | 45 days | 1–366 days |
| Import interval | 21,600 seconds (6 hours) | 300–31,536,000 seconds |

A shorter import interval cannot make Beestat publish sooner; a larger lookback
increases import work. Legacy point imports use local-day windows; hourly
imports use bounded UTC-hour windows with at most 366 elapsed days.

**Filter limits** belong to each thermostat and are set under **Map a
thermostat**. They are starting values for your maintenance policy, not
manufacturer recommendations:

| Option | Default | Allowed range |
| --- | --- | --- |
| Filter lifetime | 250 blower-runtime hours | 1–10,000 hours |
| Filter maximum age | 90 days | 1–730 days |
| Filter notice | 7 days | 0–365 days |
| Furnace power sensor | none | a `sensor` with the `power` device class |
| Blower-only power | 82 W | 20–399 W |

With a furnace power sensor, each day counts the larger of Beestat fan time and
blower time derived from the sensor's hourly Home Assistant statistics, so a
blower started by a humidifier or other equipment counts while the thermostat
reports idle. Each hour contributes its mean's fraction of the span between that
day's lowest hourly reading (idle) and the blower-only power; hours that reach
400 W contribute nothing and Beestat fan time covers them. Hours with a heat
call below 400 W count as blower time, so the estimate errs on the high side.
A day with no statistics uses Beestat fan time alone. The sensor is stored by
entity ID; select it again after renaming it.

## Connection and configuration

Only one Beestat Statistics entry is supported. **Reconfigure** validates a
replacement API key or endpoint; a blank key keeps the saved key.
**Reauthenticate** requires a valid replacement key. The integration sends the
key to the configured endpoint after verifying it uses HTTPS and contains no
embedded credentials, query string, or fragment. Change the endpoint only for an
intended compatible service.

Setup, reauthentication, and reconfiguration require an identifiable thermostat.
A validated account that cannot be matched to the saved account requires
confirmation before replacement. An unchanged legacy connection can save its
first account identity directly. Confirming a replacement clears source
selections and per-source overrides, including mappings, filter policy, and
saved filter changes. Recorder history remains. Sources missing
from the new account stop updating; a new source with the same stable slug may
continue an existing legacy statistics series. Hourly history keeps its saved
per-quantity timezone and adoption time; a replaced account starts new native
series.

Configuration is managed in the UI; YAML configuration is not supported, so
remove any `beestat_statistics` entry from `configuration.yaml`. Use
[`get_configuration`](#call-actions-and-handle-their-results) to distinguish
saved overrides from effective configuration.

For a saved configuration older than 1.7, install
[v2026.12.5](https://github.com/ItsColby/beestat-statistics/releases/tag/v2026.12.5)
before moving to the current release. If the configuration is older than 1.6,
start with
[v2026.10.7](https://github.com/ItsColby/beestat-statistics/releases/tag/v2026.10.7).
At each step, restart Home Assistant and confirm Beestat Statistics loads before
installing the next release.

## Read the data at the right level

### Historical statistics

Recorder imports use external statistic IDs beginning `beestat:`. Daily
cumulative series include combined cooling, heating, and fan runtime, individual
compressor and auxiliary stages, available humidifier, dehumidifier, ventilator
and economizer runtime, and heating/cooling degree days. Runtime uses hours.
Stage/accessory series appear after nonzero runtime is observed. Once imported,
they remain eligible for corrections to zero; never-observed hardware stays
omitted.

Daily measurement series include indoor/outdoor humidity, outdoor temperature,
heat/cool setpoints, and selected room-sensor temperature, air quality, CO2, and
TVOC. Occupancy history is included for a room sensor with an occupancy mapping.
Temperature statistics use °F; humidity, air quality, and occupancy use percent;
CO2 uses ppm; TVOC uses ppb with the source value unchanged.
[Beestat's runtime export](https://github.com/beestat/app/blob/2460cf2dc63fdbb247325f60c2b213c240dabb2d/api/runtime.php#L1087-L1093)
defines that historical unit. Home Assistant's native Ecobee `actualVOC` path
declares µg/m³; it is a separate source contract, not a conversion for this history.
Negative concentrations and nonnumeric or nonfinite values are omitted.
Five-minute point fields supply daily mean/min/max values when available.
Home Assistant can convert temperatures to its preferred display unit.

For a thermostat slug `main`, examples include
`beestat:main_fan_runtime_hours` and `beestat:main_cool_setpoint`; a room-sensor
slug `study` produces `beestat:study_temperature`. Keep slugs stable to preserve
daily statistics continuity. Entity identity uses numeric source IDs. Excluding
or removing a source leaves its history intact.

Daily imports are the default. Recorder stores each daily aggregate as one
hourly row. Turn on **Hourly history** in the timing options for
[individual-hour statistics](#hourly-history) and point charts at the hourly IDs.
Daily imports then stop for every quantity hourly history covers, even while its
hours are not ready or an hourly sync fails. Room sensors without a parent
thermostat keep their daily imports.

### Context and health entities

| Surface | Interpretation |
| --- | --- |
| Current comfort profile | Beestat's reported current profile context. |
| Scheduled comfort profile / next scheduled time | Schedule projected from cached program data in the thermostat's timezone when supplied, with Home Assistant's timezone as fallback. |
| Beestat-reported sensor in use / in-use sensor count | Cloud-reported participation; not a fresh local occupancy reading. |
| Configured profile room temperature spread | Spread of mapped local temperatures for configured profile membership, updated as local readings change. Inspect coverage attributes before use. |
| Active alert / count / category | Upstream alerts. The category is the highest-ranked of `equipment`, `unknown` (an unrecognized alert), `sensor` (a remote sensor not communicating), `maintenance` and `info` (a remote sensor detected or re-established), or `none`. |
| Equipment alert | On for an `equipment` or `unknown` category; a remote-sensor, maintenance or informational alert alone leaves it off. |
| Runtime summary latest date / lag / stale | Age of daily summary coverage. |
| Cloud data end / lag / stale | Age of the source's data horizon, independent of a successful request. |
| Status / sync timestamps | Acquisition and import health. |
| Import partial / skipped windows | Whether source windows were omitted or selected hourly coverage is incomplete; skipped-window counts describe acquisition gaps. Import partial's `last_import_hourly_coverage_incomplete` and `last_import_hourly_blocked_reason` attributes identify an hourly cause when no window was skipped. The status sensor's `hourly_history_status` (`idle`, `syncing`, `error`) and `hourly_history_revision` (end of the last pass) describe the hourly sync. |

Profiles do not establish live hold state. Reported sensor use is separate from
configured membership and Follow Me weighting; missing metadata is unknown.
Spread needs at least two valid local readings and can understate the full range
when rooms are missing. Its attributes identify the profile and coverage used.

Detail telemetry is disabled by default for new entities: current comfort
profile, next scheduled time, reported sensor use and in-use count, room
temperature spread, active alert count, and cloud data end and lag. Duplicate
health details are also disabled by default: Active alert (count and category
carry the same signal), Metadata sync last success (always equal to Runtime
sync last success), and Skipped windows (also in Import partial and Status
attributes). Enable any of them from the entity's settings; they then behave as
described above. Runtime summary lag days stays enabled because the bundled
stale-runtime blueprint selects it. Equipment alert and the other health problem
sensors, Runtime sync last success, Last import success, active alert category,
scheduled comfort profile, and runtime summary latest date remain enabled.
Existing entities keep their current enabled or disabled setting when the
integration is updated.

Selected cached Ecobee settings are also exposed as diagnostic entities,
including differentials, compressor protection, dissipation times, hold behavior,
alert thresholds, service reminders, comfort features, and available audio
settings. These details are disabled by default and are read-only. Unsupported
settings can be unavailable; they are not inferred.

At startup the integration refreshes runtime data, then imports statistics in the
background. Imports repeat on the configured interval, and values that depend on
the clock are re-evaluated locally between polls. This does not make cached cloud
values live: they are only as current as the last successful Beestat read. See
[Startup and updates between polls](architecture.md#clocks-and-source-quality)
for the details.

## Maintain a filter record

Press **Mark filter changed** after replacing a filter today. The button saves
today in Home Assistant's time zone and attempts to acknowledge matching active
filter alerts in Beestat. Edit **Filter changed date** to enter an earlier
replacement or correct a date. Editing refreshes Beestat history and leaves
alerts alone. The saved date takes precedence over Beestat's reported date.
Keep maintenance history in your own workflow.

### Interpret the estimate

Fan runtime includes each summary after the replacement date, including
today's partial total when available. The recent rate averages complete
local days in the previous 30 days. If observed blower runtime reaches the
configured lifetime, the runtime due date is the day that happened.
Otherwise the runtime projection starts at the latest available summary day.

**Filter due date** uses the earlier of the runtime projection and the
maximum-age date. **Filter days remaining** counts local calendar days to the
due date and goes negative after it passes.

The **Filter due date** attributes provide one snapshot for automations.

| Attributes | Meaning |
| --- | --- |
| `changed_date`, `changed_source` | Effective replacement date and its source (`home_assistant` or `beestat`). |
| `runtime_hours`, `runtime_missing_days` | Observed blower hours (Beestat fan time, or furnace-power blower time when higher) and the number of past days after the replacement with no summary. Short days contribute their observed hours. |
| `runtime_source` | `beestat_fan`, or `beestat_fan_or_blower_power` when at least one day since the replacement has furnace-power statistics. |
| `recent_runtime_hours_per_day`, `lifetime_runtime_hours`, `remaining_runtime_hours` | Recent daily average, configured lifetime and hours remaining. |
| `runtime_due_date`, `max_age_days`, `max_age_due_date` | Runtime projection, configured calendar limit and the date it expires. |
| `due_date`, `due_by`, `days_remaining` | Earlier due date, governing limit (`runtime` or `max_age`, including ties) and signed days remaining. |
| `notice_days`, `due`, `due_soon` | Configured notice window and whether the due date or notice window has arrived. |

Forecast attributes are excluded from Recorder history.

## Call actions and handle their results

Use **Developer tools → Actions** or an automation. Field descriptions appear in
the Actions UI and live in
[translations/en.json](../custom_components/beestat_statistics/translations/en.json);
selectors, ranges and defaults are in
[services.yaml](../custom_components/beestat_statistics/services.yaml).
Replace illustrative IDs and dates before running examples.

To inspect local configuration without network access or mutation:

```yaml
action: beestat_statistics.get_configuration
data:
  config_entry_id: YOUR_CONFIG_ENTRY_ID
response_variable: beestat_configuration
```

The response includes timing, saved overrides, effective mappings and filter
policy, comfort profiles, allowed cached hardware/Ecobee settings, and
`hourly_statistics` identities, daily policy and quantities.
It does not include the API key, but contains private local names and IDs; do not attach
this response to public issues.

A Home Assistant user calling `import_statistics` or `rebuild_statistics`
must be an administrator. Automations and scripts without a user
context are allowed. The read actions `get_configuration` and
`get_hourly_coverage` stay open to any authenticated caller.

To refresh entities and import recent point history:

```yaml
action: beestat_statistics.import_statistics
data:
  point_lookback_days: 45
  skip_sync: false
```

On the Beestat service device, **Refresh runtime** updates current data and
**Import statistics** also writes Recorder statistics. `skip_sync: true` skips
Beestat sync requests only. Imports and rebuilds still read the network and use
the entry's hourly history option. See the [sync rule](hourly-history.md#sync-rule).

To rewrite statistics after an older source correction:

```yaml
action: beestat_statistics.rebuild_statistics
data:
  thermostat_id: 12345
  start_date: "2026-08-01"
  end_date: "2026-08-31"
```

Omit `thermostat_id` to rebuild all configured sources. Daily mode reads the full
available summary baseline, including history before the write start, to seed
cumulative totals. Hourly history uses actual point observations within its
366-elapsed-day bound.
Measurement writes obey the selected local dates; cumulative writes continue from
the start through the latest available source interval so later totals remain
consistent. `end_date` is therefore not a hard write boundary for cumulative
series. The start cannot follow the end. A rebuild does not write hourly rows.

### Hourly history

With **Hourly history** on, each import also writes a statistics row for every
hour whose twelve five-minute slots are all present. Use `get_configuration`
for identities and `get_hourly_coverage` (contract 4) to read logical history; see
[hourly history](hourly-history.md). `import_hourly_points` fills hours that
have no row from an uploaded point file.

### Read source points without importing

An active Home Assistant administrator can call `get_raw_points` for one
configured thermostat or room sensor. It uses the loaded entry's existing client
and cached resource identity. It reads Beestat history without requesting sync,
refreshing metadata, admitting or repairing hourly history, importing statistics,
reconciling pending effects, or saving configuration.

```yaml
action: beestat_statistics.get_raw_points
data:
  config_entry_id: YOUR_CONFIG_ENTRY_ID
  resource: runtime_thermostat
  resource_id: 12345
  start: "2026-09-10T04:00:00+00:00"
  end: "2026-09-11T04:00:00+00:00"
response_variable: raw_points
```

Use `runtime_sensor` with a configured sensor ID for room-sensor points. Both
timestamps require an explicit UTC offset and whole seconds. The provider's
`between` bounds are inclusive, the end must follow the start, and the window
cannot exceed 30 elapsed days. Adjacent requests can therefore repeat their shared
boundary point; retain that provenance when reconciling responses.

Check `status` before consuming `data`. A success retains the source's order,
deletions and object keys and includes resource identity, request bounds, attempt
receipts, byte/row counts and completeness fields. A failure is not empty history.
The response is limited to 10,000 rows and 8 MiB; request smaller windows when a
limit is exceeded. No truncated result is reported as successful. Even a complete
transport response leaves provider history completeness, sample completeness and
settlement unknown. Empty results do not establish the first or last available
observation. The response contains private raw history; review it before sharing.

## Resolve a problem

- **Connection/authentication:** follow Reauthenticate for rejected keys or
  Reconfigure for endpoint repairs. See [connection validation](#connection-and-configuration)
  if Beestat returns no usable thermostat identity.
- **Missing or conflicting mappings:** inspect the Repair and effective
  configuration, select registered entities for the correct physical device,
  and reload when instructed. Run Refresh runtime if options have no discovered
  sources. The mapping form marks a saved registry reference whose entity was
  removed from Home Assistant; clear or replace it, or leave it unchanged to
  retain the reference for recovery. Excluding a source keeps its mappings, which stay editable.
- **Old data:** compare source horizons with sync times. Runtime summary stale
  means more than one local day behind; cloud stale uses the larger of 120
  minutes or the configured interval plus 60 minutes. Repeated sync success
  does not prove the cloud source advanced.
- **Import gaps:** inspect Import partial's skipped-window and hourly-coverage
  attributes and Status, or enable Skipped windows. Last import success can coexist with
  skipped windows. A supported window returning
  no rows is distinct from an unsupported skipped window. Increase lookback only
  when the desired point history is available; use rebuild for older summary
  corrections.
- **Missing hourly rows:** inspect `hourly_history_status` and
  `get_hourly_coverage`. An hour with a missing slot or a short horizon stays
  empty until Beestat supplies it; `import_hourly_points` can fill older gaps.
  See the [sync rule](hourly-history.md#sync-rule).
- **Unexpected filter estimate:** inspect the effective changed date, recent runtime rate and missing-day count.

For an issue, download [integration diagnostics](architecture.md#transport-privacy-and-verification-boundaries)
and retain relevant sanitized log messages. Review files before sharing them.

For optional stale-runtime notifications, use the
[raw blueprint URL](https://raw.githubusercontent.com/ItsColby/beestat-statistics/main/blueprints/automation/beestat_statistics/stale_runtime_notification.yaml)
to import the [blueprint](../blueprints/automation/beestat_statistics/stale_runtime_notification.yaml).
Normal operation needs no automation; there are no custom device triggers or
conditions.

To uninstall, remove the integration entry, remove its Marketplace download if
present, and restart Home Assistant after removing the integration files.
Native integration entities are removed and future imports stop; imported
external statistics may remain. Shared HomeKit/Ecobee devices are preserved.
A pre-upgrade hourly journal and object store stay after removal; see
[upgrading](hourly-history.md#upgrading).
