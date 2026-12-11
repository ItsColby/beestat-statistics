# Architecture

Beestat Statistics owns acquisition, external Recorder statistics, its entities, and locally recorded filter boundaries. Beestat supplies source history. HomeKit/Ecobee owns local devices and live control. Users and their automations own maintenance policy, reminders, tasks, and maintenance history.

See [usage](usage.md) for configuration and actions and [development](development.md) for validation.

## Runtime ownership and data flow

[`BeestatStatisticsRuntime`](../custom_components/beestat_statistics/runtime.py) holds the entry's client, coordinator, and importer. [`__init__.py`](../custom_components/beestat_statistics/__init__.py) owns setup and unload, [`services.py`](../custom_components/beestat_statistics/services.py) action dispatch, [`importer.py`](../custom_components/beestat_statistics/importer.py) Recorder writes, and [`tracking.py`](../custom_components/beestat_statistics/tracking.py) registry and state listeners. The cloud-polling [manifest](../custom_components/beestat_statistics/manifest.json) requires Recorder and File upload (for hourly staging), with optional HomeKit ordering.

The client requests Beestat synchronization before reading thermostat, sensor,
and summary resources. A failed optional `ecobee_thermostat` read leaves the
allowed settings unavailable while primary data remains usable. The coordinator
normalizes identities into one `BeestatRuntimeData` snapshot. Entities project
that snapshot without network I/O, including after registry and mapped-state events.

Runtime refreshes and imports have separate locks. [Scheduled requests coalesce](../custom_components/beestat_statistics/task_coalescer.py) to one running pass plus one pending reconciliation of current state. Entry-owned tasks, listeners, and timers stop on unload. Retained coordinator and importer references reject new work.

## Identity and configuration

[`config_payload.py`](../custom_components/beestat_statistics/config_payload.py) owns the stored configuration. [`config_model.py`](../custom_components/beestat_statistics/config_model.py) resolves it into effective thermostat and sensor models.

Entry data stores connection/account continuity information and may contain imported mappings. Options own timing and UI-edited mapping collections. When an options collection exists, it replaces that collection from data; it is not a field-by-field overlay. Mutation helpers preserve unrelated and unrecognized fields. [`config_rows.py`](../custom_components/beestat_statistics/config_rows.py) gives every consumer the same last-valid-row-per-positive-ID interpretation of duplicate overrides. Malformed identity rows cannot silently claim a valid resource.

An authenticated thermostat read supplies hashed thermostat identities for
account continuity. Overlapping anchors allow equipment inventory to change.
Migrations do not invent authenticated identity. See
[connection and configuration](usage.md#connection-and-configuration) for the
confirmation gate and what account replacement clears.

Connection flows recheck saved data after awaited validation. Account replacement rechecks options too, while same-account edits preserve intervening options updates. Mapping and source-scope flows recheck discovery and configuration before saving, aborting or regenerating stale previews. [`test_config_flow_ha.py`](../tests/test_config_flow_ha.py) covers these races.

Native entity unique IDs use numeric Beestat resource IDs plus a semantic suffix,
independent of display names and entity IDs. Legacy Recorder IDs use the
effective slug. Adopted hourly IDs follow the saved resource and quantity
binding across renames. Neither path automatically migrates legacy history.

### Mapping and physical proof

Automatic mapping is a convenience candidate process using recognized HomeKit/Ecobee registrations, names, and uniqueness. Explicit selections take priority. Ambiguous candidates or duplicate claims do not share a foreign device. An explicit mapping that is temporarily missing remains an explicit unresolved selection; automatic discovery cannot quietly replace it.

UI selections retain a stable registry reference: registry-entry UUID plus domain, platform, and unique ID. [`entity_reference.py`](../custom_components/beestat_statistics/entity_reference.py) checks the UUID against that identity, then can recover the same source by identity after registry recreation. Once a stable reference exists, reusing its old entity ID for a different source is not recovery.

An Ecobee climate entity and temperature probe on the same Ecobee device can be
mapped together.

[`source_identity.py`](../custom_components/beestat_statistics/source_identity.py) recognizes Ecobee's built-in `ei:0` temperature probe for mixed HomeKit/Ecobee mappings only when its unique ID agrees with its Ecobee device identifier and that identifier matches one unambiguous Ecobee HomeKit thermostat serial. Names, areas, aliases, and equal readings are not physical proof. Identity drift invalidates the mixed claim, and registry recovery reevaluates it. See [probe availability](usage.md#choose-what-to-include) and [`test_source_identity_ha.py`](../tests/test_source_identity_ha.py).

Built-in Beestat sensor rows inherit their thermostat's physical identity constraints. A child override must belong to that same device or satisfy the same mixed-source proof; options validation, runtime resolution, and Repairs evaluate the effective inherited claims together.

[`entity.py`](../custom_components/beestat_statistics/entity.py) links derived entities to mapped devices through Home Assistant's helper integration API without making this config entry a co-owner of those source devices. Unmapped resources use integration-owned fallback devices. Cleanup admits only ordinary device entries exclusively owned by this config entry, with Beestat-only identifiers and no connections; child devices cannot satisfy that ownership check. Discovery adds newly available entity identities once; relinking follows registry changes. Repairs identify missing references, invalid domains, and conflicting device claims.

## Clocks and source quality

Startup refreshes runtime before importing statistics in the background without
another sync request. If Beestat reports that sync did not run after the initial
refresh retries, setup requires successful reads of the available data and leaves
sync timestamps unset. The background import still checks coverage.

The coordinator records fetch, projection, runtime-sync, and metadata-sync timestamps separately. A successful request says when data was acquired; the thermostat's `data_end` and latest summary date say how far its source history extends.

One [coordinator timer](../custom_components/beestat_statistics/coordinator.py) selects the next schedule transition, cloud-staleness threshold, filter uncertainty boundary, or local midnight. It rebuilds from cached rows and notifies listeners when projected values change. The filter boundary reevaluates a not-due result when elapsed unreported exposure can make it unknown. A Home Assistant timezone change reloads the config entry, so every projection is rebuilt under one timezone. See [entity interpretation and defaults](usage.md#context-and-health-entities) and [freshness thresholds](usage.md#resolve-a-problem).

Imports capture one evaluation time before preparing daily rows and repeat preparation, up to a bounded number of attempts, when the local date or writer configuration changes before any Recorder submission. A timezone change reloads the entry. Home Assistant unloads the entry before it cancels background tasks, so an import already past preparation can finish its write under the old zone; that write is self-consistent, and the reloaded entry's overlap window rewrites the recent days under the new zone. Local days use actual UTC elapsed time across daylight-saving transitions. [`test_runtime_ha.py`](../tests/test_runtime_ha.py) exercises real timer transitions without a new source event, the timezone reload, bounded import restarts, and unload cancellation.

Current comfort profile mirrors cached `currentClimateRef`; scheduled profiles project the cached program. Both normalize profiles by climate reference, with the last row winning. Membership uses sensor identities and profile attributes publish names. [`alerts.py`](../custom_components/beestat_statistics/alerts.py) checks explicit Ecobee maintenance and remote-sensor codes before text. Other numeric codes may qualify as equipment from text and cannot be downgraded to maintenance by a keyword. Legacy alerts without a numeric code use text classification. The [entity guide](usage.md#context-and-health-entities) lists the reported fields and alert ranking.

Room-temperature spread uses mapped, identity-qualified members of the configured profile. Inputs need supported units and either the `temperature` device class or no device class. The absolute-zero check allows `1e-9` degrees of roundoff without clipping. Invalid or unavailable readings reduce coverage and retain mappings, so valid readings recover through local events. Observation age alone does not disqualify a reading. The result is a temperature difference.

## Recorder integrity

[`statistics_builder.py`](../custom_components/beestat_statistics/statistics_builder.py) builds daily series from summary rows and five-minute thermostat and sensor points. Runtime and counters come from summaries and publish cumulative `state` and `sum` fields. See [daily series and units](usage.md#historical-statistics) and Core's [`async_add_external_statistics` contract](https://github.com/home-assistant/core/blob/2026.12.2/homeassistant/components/recorder/statistics.py).

Known-unit absolute temperatures share the lower-bound check in [`temperature.py`](../custom_components/beestat_statistics/temperature.py). Historical outdoor, setpoint and room-sensor values are checked after source scaling and before aggregation; summary means and each supplied extremum are checked independently. Their qualified upstream tenths-Fahrenheit representation permits a `0.05 °F` half-step allowance in addition to floating-point roundoff, preserving the rounded absolute-zero value `−459.7 °F` while rejecting `−460 °F`. This source allowance does not apply to precise local HA readings. The pinned Beestat [runtime scaling](https://github.com/beestat/app/blob/42c3b775cbb2e8a6893ac1346a8b42e3c0bd17e1/api/runtime_sensor.php#L113) and [summary rounding](https://github.com/beestat/app/blob/42c3b775cbb2e8a6893ac1346a8b42e3c0bd17e1/api/runtime_thermostat_summary.php#L345) show this representation; the [API inventory](beestat-api-surface.json) records their source identities. Invalid means omit that day's measurement, while an invalid extremum omits only that extremum. Valid negative Celsius/Fahrenheit readings and finite high temperatures remain supported.

Routine cumulative imports read an overlapping summary window and seed it from Recorder immediately before that window. Missing latest rows, missing seeds, or a failed window read cause a full-summary fallback. Seed coverage is checked against the fetched window as well as the cached inventory, so a newly discovered stage cannot restart an existing total from zero. See the [rebuild procedure](usage.md#call-actions-and-handle-their-results) for its baseline and write bounds.

The importer waits for queued Recorder work before reading metadata and seeds, including writes from a previous entry runtime. Construction and seed selection include existing detailed IDs to preserve [stage and accessory series through zero corrections](usage.md#historical-statistics). The metadata query checks only possible detailed IDs for configured thermostats.

Recoverable point reads split bounded windows down to at most one day, then skip unsatisfied windows with evidence. The [consecutive-failure budget](../custom_components/beestat_statistics/import_evidence.py) limits outage fanout and resets after each successful read. A 30-day window takes at most 63 reads across the bisection tree. Authentication failures, permanent client errors and redirects abort without splitting. Import evidence records skipped-window totals by resource, up to three identifier-free examples, submitted row and source counts, summary mode, fallback reason and seed count.

Identity normalization removes duplicate source rows before aggregation; the last metadata/summary row wins, including deletion. An omitted optional counter contributes zero. An invalid counter or unrepresentable total stops its cumulative series. Parsing and accumulation reject negative counters and non-finite or unrepresentable values, including overflow after conversion or seeding. See [`test_statistics_builder.py`](../tests/test_statistics_builder.py), [`test_import_evidence.py`](../tests/test_import_evidence.py), and the real Recorder rebuild/seed coverage in [`test_filter_actions_ha.py`](../tests/test_filter_actions_ha.py).

### Qualified hourly history

Recorder long-term statistics are the only store of record; the integration
keeps no journal, plan or proof state. Inside the importer lock,
[`HourlyHistory`](../custom_components/beestat_statistics/hourly_history_sync.py)
reads five-minute points, builds hours with
[`hourly_statistics.py`](../custom_components/beestat_statistics/hourly_statistics.py),
waits for the [Recorder adapter](../custom_components/beestat_statistics/hourly_recorder.py),
and writes full rows for ready hours that are absent or differ. It never writes a
null or clearing row. The entry option `hourly_history` enables it; the saved time
zone and adoption time per quantity live in entry options. Daily summaries remain
available to the filter engine.

[`hourly_history_query.py`](../custom_components/beestat_statistics/hourly_history_query.py)
answers `get_hourly_coverage` from stored rows and, for days before adoption, from
the legacy daily statistics. Migration from the retired journal reads its saved
selections once ([`migrations.py`](../custom_components/beestat_statistics/migrations.py)).
See the [contract and sync rule](hourly-history.md#sync-rule).

[`get_raw_points`](usage.md#read-source-points-without-importing) holds the
importer lock and checks the cached resource identity before and after the read.

## Filter observation and action contracts

[`filter_runtime.py`](../custom_components/beestat_statistics/filter_runtime.py) combines one bounded raw replacement day with later daily summaries. See [boundary precision](usage.md#choose-the-operation-by-what-happened). A summary's count cannot place its samples before a partial-day cutoff, so the source horizon must cover the whole local day. Invalid counts or fan totals cannot establish exposure. An absent count permits a runtime lower bound with unknown coverage.

[`filter_forecast.py`](../custom_components/beestat_statistics/filter_forecast.py) rounds observed runtime down and shares one forecast across native surfaces. A false due state requires observed runtime plus bounded unknown exposure to remain below the threshold. Unknown exposure is a valid projection distinct from an unavailable coordinator or missing forecast. See the [filter guide](usage.md#maintain-a-filter-record) for forecast fields and revision behavior.

[`entry_options.py`](../custom_components/beestat_statistics/entry_options.py) checks the prior boundary and request ID and saves the new boundary and latest [`FilterChangeEvent`](../custom_components/beestat_statistics/filter_action.py) in entry options before its first await. A later correction changes the guard even if the date stays the same. See [filter action effects and retry rules](usage.md#record-filter-actions).

The click boundary is derived on every refresh, never stored: the coordinator retains and rereads only the affected raw local day to catch source corrections, and a failed read keeps the last good rows. A separate timer, armed only while the live status is `pending_data`, [retries pending boundaries](usage.md#interpret-the-estimate-and-its-uncertainty).

## Transport, privacy, and verification boundaries

Response JSON decoding, raw receipt validation, and routine history serialization
run outside the event loop. Workers own detached inputs and cannot submit Recorder
effects. Routine history capture rechecks its context after serialization before
continuing. Exhausted retry diagnostics distinguish an unsuccessful API envelope
from a false synchronization result, include attempt count and final HTTP status,
and expose only recognized integer provider error codes (1000, 1003, 1005, 1505).
They exclude provider messages and response bodies.

[`api.py`](../custom_components/beestat_statistics/api.py) is the only cloud transport. It uses the Home Assistant client session, an HTTPS endpoint validated by [`url_validation.py`](../custom_components/beestat_statistics/url_validation.py), disabled redirects, bounded responses, per-attempt timeouts, and bounded retries. Authentication failures and permanent client errors stop promptly. Supported resource/method wrappers and the [reviewed API inventory](beestat-api-surface.json) define the API surface; the upstream checker is a drift signal, not authenticated runtime verification.

Local filter records and Recorder imports are separate effects from Beestat sync and matching-filter-alert dismissal. The integration does not write Ecobee thermostat settings. [`thermostat_settings.py`](../custom_components/beestat_statistics/thermostat_settings.py) projects explicit allowed fields from potentially sensitive source objects; missing optional settings remain unavailable. Typed absolute-temperature setting sensors use the same source-qualified lower bound after tenths-Fahrenheit scaling and retain one-decimal presentation rounding; signed corrections and differences retain their separate semantics. Raw settings context and profile `heatTemp`/`coolTemp` fields remain source context, without assuming an unqualified profile unit.

[`configuration.py`](../custom_components/beestat_statistics/configuration.py) detaches saved/effective configuration and allowed cached source details without I/O. [`diagnostics.py`](../custom_components/beestat_statistics/diagnostics.py) builds allowlisted aggregates without raw source/config dictionaries and redacts identifiers, connection details, account anchors, filter dates, and schedule details. Errors use redacted text or bounded fingerprints to keep credentials out of tracebacks. See [configuration action privacy](usage.md#call-actions-and-handle-their-results).
