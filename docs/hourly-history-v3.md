# Qualified hourly history, contract 3

Coverage reads require `contract_version: 3`. Use v2026.10.11 for older
cumulative-hourly journals and their selection, segment recovery and cached
coverage actions. V3 blocks those writers and retains their Recorder rows and
IDs.

## Discover identities

Call `beestat_statistics.get_configuration` with `config_entry_id`.
`hourly_statistics.history_v3` contains `contract_version`, `method_version`,
`daily_policy`, `services`, `limits`, `identity`, `root_revision`, `source_revision`,
`coverage_revision`, `operation`, and `quantities`.

| Field | Meaning |
|---|---|
| `quantity_id` | Physical quantity within the explicit entry/account scope, e.g. `thermostat:101:fan_runtime_hours` or `sensor:201:temperature` |
| `thermostat_id`, `sensor_id`, `quantity` | Explicit physical and semantic identity; thermostat-only quantities have null sensor ID |
| `kind`, `logical_unit` | `runtime` in `h`, `degree_days` in `°F·day`, or `measurement` in its authoritative unit |
| `method_version` | `five_minute_complete_hour_v3` |
| `statistic_id` | Saved native v3 destination; never construct this from a slug |
| `legacy_statistic_ids` | Exact retained aliases; resolve existing display/configuration selections through this mapping |
| `representation` | Native arithmetic mean, unit/unit class, logical multiplier and original v2 binding |
| `admission`, `writer_status` | Current eligibility/reservation state, independent of data availability |

Identity contains the config-entry ID, normalized API origin and existing hashed
thermostat account anchors. These are the producer's actual continuity evidence,
not a provider-issued account ID. Preserve and compare them with physical IDs.
Renames retain saved native ownership. An identity or method mismatch requires
explicit re-admission; a matching display name is insufficient.

An unselected sensor without a thermostat parent retains its daily imports and
is omitted from hourly inventory until its parent is known. Unbinding an adopted
sensor, changing its owning thermostat, or reusing a reserved legacy alias
blocks continuation.

Runtime stores a component-runtime rate in `%`; logical hourly amount is mean /
100. Aggregate heat can exceed 100% or one hour because compressor and auxiliary
components both contribute. Degree days store positive departures from 65°F in
`temperature_delta`, `°F`; logical amount is mean / 24, including DST days.
Measurement rows retain genuine sample mean/min/max. Rate rows have no invented
extrema. All v3 metadata uses arithmetic mean and `has_sum: false`. VOC is
eligible with multiplier 1 in the [historical source's ppb unit](usage.md#historical-statistics).
Both concentration paths reject negative values, preserve valid zeroes and
apply no upper cap.

## Read logical history

Call `beestat_statistics.get_hourly_coverage` with:

```yaml
config_entry_id: example_entry
contract_version: 3
quantity_ids:
  - thermostat:101:fan_runtime_hours
start: '2026-09-01T00:00:00+00:00'
end: '2026-09-02T00:00:00+00:00'
period: hour
daily_policy: complete_points_else_legacy_day
page_size: 4096
offset: 0
```

`start` is inclusive and `end` exclusive, both whole UTC hours. Select 1–64
distinct explicit quantity IDs and at most 366 elapsed days. `period` is `hour`
or `day`; day boundaries follow the response timezone and must not split stored
UTC hours. No prorating occurs. The response returns at most `page_size` buckets
across all quantities (1–4096), with no silent truncation.

[`history_response`](../custom_components/beestat_statistics/hourly_history_query.py)
returns `contract_version: 3`, `identity`, `method_version`,
`daily_policy`, `start`, `end`, `period`, `timezone`,
`evaluated_at`, `config_revision`, `root_revision`, `source_revision`, `coverage_revision`, `view_token`,
`native_verification: bounded_readback`, `pagination`, `operation`, and `series`. Each series contains `descriptor`,
`buckets`, and `summary`. `pagination` contains `offset`, `next_offset`,
`has_more`, and `total_buckets`. For later pages repeat the original request plus
the returned `view_token`, `evaluated_at`, and `next_offset` as `offset`.
The producer rejects changed views rather than combining revisions. Page size
can change; quantity order, bounds, method, policy and evaluation cannot.

For `period: day`, `complete_points_else_legacy_day` chooses exactly one basis:
a complete qualified point day; otherwise a valid closed legacy day with its
actual predecessor and compatible historical calendar; otherwise the partial
point subtotal; otherwise null. It never adds legacy and points or fills missing
hours. Current/adoption partial legacy days and unproven calendars cannot be
complete fallbacks. Local days may contain 23 or 25 hours.

The query reads retained evidence and bounded Recorder rows without mutation
or provider requests.

### Exact response types and eligibility

Optional keys are absent when inapplicable; nullable keys are present with
JSON null. Timestamps are offset-qualified ISO strings. Counters and revisions
are integers. Observations are finite JSON numbers.

```yaml
start: '2026-09-10T04:00:00+00:00'
end: '2026-09-10T05:00:00+00:00'
value: 0.5
min: null
max: null
reason: ready
failure_reason: null
valid_slots: 12
expected_slots: 12
verified_hours: 1
expected_hours: 1
closed_hours: 1
observed_amount: 0.5
complete_total: 0.5
source_basis: points
method_basis: five_minute_complete_hour_v3
confidence: [provider_ordered]
source_ids: ['<sealed-source-manifest-sha256>']
eligible_intervals:
  - ['2026-09-10T04:00:00+00:00', '2026-09-10T05:00:00+00:00']
```

`value`, `min`, `max`, `observed_amount` and `complete_total` are nullable.
`eligible_intervals` contains UTC pairs with inclusive starts and exclusive ends.
Every qualified point hour requires a valid sample in each of its twelve
distinct five-minute slots and a source horizon that covers the closed hour.
The horizon must reach the start of the last slot. An hourly zero requires those
samples to yield zero. Elapsed time alone cannot establish provider settlement.

`identity` contains exactly `entry_id: string`, `api_base: string` and
`account_anchors: string[]`. The representation contains exactly
`kind: arithmetic_mean`, `native_field: mean`, `unit_of_measurement: string`,
`unit_class: string|null`, `logical_multiplier: number`, and
`v2_statistic_id: string`. The latter records lineage, not automatic migration.

`admission` is `eligible` or `blocked`. Eligible means the method/unit/physical
contract can be selected; it says nothing about data completeness. Blocked
descriptors contain `blocked_reason`.
`writer_status` is `unselected`, `reserved`, or `adopted`. A reservation excludes
the legacy writer even while an operation is incomplete or blocked. Adopted
means a saved owner exists, not that every requested bucket is verified.

| `bucket.reason` | Value and eligibility |
|---|---|
| `ready` | Complete committed point evidence matches current native readback; value is usable and eligible intervals are explicit |
| `legacy_day` | One qualified complete closed legacy day was selected; usable only with its declared legacy method basis |
| `partial` | Day value is the observed point subtotal or observed point mean; `complete_total` is null and `eligible_intervals` is empty |
| `missing` | Required five-minute slots are missing; value null |
| `invalid` | Present source slots fail quantity validity; value null |
| `provisional` | Hour has not closed or source horizon does not cover it; value null |
| `pending` | A durable unfinished effect suppresses the affected hour/day; value null for the hour |
| `conflict` | Conflicting source evidence is quarantined; value null |
| `unassessed` | No committed assessment exists for the requested hour; value null |
| `unverified_native` | Native rows, metadata or proof do not establish the committed value; value null |
| `blocked` | Quantity/source contract cannot support a value; inspect `failure_reason` |

`failure_reason` is null or one of `resource_identity_mismatch`, `source_timestamp_unplaced`,
`source_horizon_unsettled`, `source_conflict`, `invalid_slots`, `missing_slots`,
or `source_evidence_invalid`. An unrecognized internal source failure is exposed
as `source_evidence_invalid`, never an arbitrary provider message.
Point `source_ids` are sealed source-manifest SHA-256 digests, recorded when
the hour was proved; a later pass may retire and collect an integration delta
they name. Legacy daily
`source_ids` are the explicit native statistic aliases read for that day; they
are locators, not source-byte hashes.
`source_basis` is `points`, `legacy_daily`, or `unavailable`;
`method_basis` is `five_minute_complete_hour_v3`, `legacy_daily_cumulative`, or
`legacy_sample_mean`. Provenance confidence labels describe qualifications,
including `provider_ordered`, `archive_qualified`, `legacy_native_daily_value`
and `historical_sample_completeness_unproven`; they never override eligibility.

Day buckets add `calendar_start`, `calendar_end`, `calendar_hours`,
`point_observed_amount`, `observed_intervals`, and `coverage_reasons` (hour-state
counts). `start/end` describe only the requested part of that day;
`calendar_start/end` describe the whole local day. `observed_intervals` identify
the verified point hours even on a partial day. A qualified legacy day's
`eligible_intervals` lists its actual UTC hours under the legacy method basis
for daily comparisons, without reconstructing hourly values. `verified_hours`
and slot counts always describe point proof. Rejected available
legacy evidence adds `legacy_reason: legacy_calendar_mismatch` or
`legacy_day_not_eligible`.

For amount days, `value` and `observed_amount` are the point sum when points are
chosen, or the single legacy daily amount when fallback is chosen.
`point_observed_amount` preserves the separate point subtotal for disclosure;
it must never be added to the chosen legacy value. `complete_total` is non-null
only for a complete eligible day. Measurement day `value` is the mean of verified
point-hour means, or the selected legacy daily sample mean; its amount fields
are null. Nullable genuine min/max are never synthesized for legacy mean-only
records.

Every series `summary` has **`scope: query`**, `start/end` equal to the complete
request, and `verified_hours`, `expected_hours`, `closed_hours`, `eligible_hours`,
`eligible_buckets`, `legacy_days` and point-hour `coverage_reasons`. Amount
summaries add `observed_amount`, `complete_total`, and `eligible_amount`:
observed amount sums the chosen bucket basis including partial subtotals;
eligible amount includes only complete eligible buckets; complete total is null
unless every requested bucket is eligible. Measurement summaries add
`observed_mean`, `observed_min`, `observed_max` and
`summary_basis: verified_point_hours`; they do not infer historical sample
weights for legacy daily means. **Summaries repeat unchanged when a quantity
spans pages. Keep one summary per quantity/view token; never add page summaries.**

`coverage_revision` is the committed proof generation and advances only after
native verification and durable proof publication. `root_revision` also tracks
admission, pending work and operation progress. `source_revision` is a digest
of admitted source/policy, or null before admission; it is not proof of complete
import. `config_revision` is the digest of the detached non-secret configuration
response; it only labels views and guards a single call against change.
`view_token` additionally binds pending suppression, native values/metadata,
identity, policy, timezone, query and fixed evaluation. Neither revision alone
is a paging token. The status entity's `hourly_history_revision` and
`hourly_history_status` attributes use the existing entity refresh lifecycle to
invalidate consumer views after closed-history corrections.

A sealed operation binds identity, timezone, method version and a
[`config_digest`](../custom_components/beestat_statistics/hourly_history_io.py)
derived from the effective statistic specifications and their owners. Unrelated
configuration changes leave that replay binding valid. Records sealed with
`config_revision` still compare the whole configuration response and retain
their original binding.

`operation` always contains `status`, `root_revision` and `has_pending`.
An unselected entry has `status: unselected` and no operation identity. Accepted
operations also contain `contract_version`, `operation_id`, `plan_digest`,
`cursor`, `batch_count`, `verified_batches`, `remaining_batches`, and nullable
`error`. Status is `accepted`, `in_progress`, `completed` or `blocked`.
An operation completes only when its status is `completed` and zero batches remain.

If native reads, source objects, ownership or view consistency cannot be proved,
the response-producing action fails with the sanitized Home Assistant
`hourly_statistics_failed` error. See
[consumer display semantics](#consumer-display-semantics) for retained views.

## Stage an immutable source chunk

Both staging actions require an active admin. Upload through Home Assistant's
authenticated `/api/file_upload` route, then supply the loaded `config_entry_id`,
opaque `file_id` (never a path or URL), and exact uploaded-byte `sha256`.
`beestat_statistics.stage_hourly_source` also requires `manifest`. The upload
handle alone establishes neither producer identity nor completeness.

`manifest` fields are: `contract_version: 3`, `config_entry_id`, `api_base`,
`account_anchors`, `resource` (`runtime_thermostat` or `runtime_sensor`), positive
`resource_id` and `thermostat_id`, `source_kind` (`provider` or `archive`),
`acquisition_id`, zero-based `chunk_index`, positive `chunk_count`, `format`
(`json` or `jsonl`), `start`, `end`, `acquired_at`, `source_end`, and
`unit_contract: beestat_points_v1`, plus `original_sha256`,
`original_byte_count`, and `chunk_byte_offset`. Timestamps include offsets; source acquisition
bounds retain the provider's inclusive-end convention. `source_end` is the last
observed interval start, not the download time.

Each original UTF-8 chunk is bounded to 8 MiB, 10,000 rows and JSON depth 16.
An assembled bundle is bounded to 2,048 chunks, 128 resources and 512 MiB;
the writer also preserves 256 MiB of free disk beyond an admitted object.
JSON supports point arrays/maps or a successful untruncated raw-point export,
including the exact native REST shape
`{"changed_states": [], "service_response": <raw-point export>}`. The changed-state
list must be empty, no additional outer fields are accepted, and the nested export
must pass the same status, completeness, identity and request-bound checks as a
root export. The original-byte hash and byte count bind the entire outer REST
response; the nested export is neither extracted nor reserialized for storage.
JSONL contains one original point object per nonempty line. JSON originals must
fit one chunk. JSONL originals of up to 128 MiB may be split only after existing
LF bytes, preserving whitespace, CRLF and every original byte. The final chunk
may end without a newline. Offsets are byte offsets into the original, not row
numbers. All chunks of an original bind its exact digest and byte count; complete
bundle admission verifies contiguous offsets, no overlaps/gaps, full length and
the hash of the byte-for-byte concatenation before using any rows. Acquisition
chunk order can cover multiple originals and is independent of each original's
byte offset. Arbitrary partial JSON/UTF-8 fragments and compressed archives are
unsupported. Original bytes are retained before the native upload context
closes, including its cleanup. Duplicate identical content is idempotent.

The response contains `contract_version: 3`, `source_id` (sealed manifest digest),
`sha256`, `manifest`, `byte_count`, `row_count` and `confidence`. Staging writes
only immutable original source and sealed manifest objects. It does not change
the active root journal, marker, writer reservations, selection or Recorder.

Provider chunk order within one acquisition preserves last-row-wins, including
invalid rows/tombstones. Equal cross-source points coalesce with provenance.
Separate acquisitions gain no precedence from the order of `source_ids`.
[Archive policy](#plan-and-apply-one-exact-operation) governs admission.
Conflicting evidence quarantines the affected hour. A shorter or empty successful
response does not delete previously admitted observations. Explicit ordered
corrections and tombstones do not resurrect older archive values.

## Stage a reviewed quantity correction

For `beestat_statistics.stage_hourly_correction`, [upload](#stage-an-immutable-source-chunk)
a JSON bundle of at most 8 MiB with exactly `document` and `originals`.
Each original contains `sha256` and `content_base64`.
The document has exactly `format: reviewed_quantity_correction_v1`, `binding`
(the writer's binding for the entry), a nonempty `converter_version`,
`originals` (each `sha256` and `locator`) and `entries`. Each entry contains
`descriptor`, `start`, `action` (`replace`, `hold`, or `withdraw`),
`dependency_start`, `dependency_end`, `raw_witness`, `resolution_witness`,
`qualification` (a list of `sha256` and `locator` pairs), `points` (twelve
timestamped row objects for replacement, otherwise empty), and `predecessor`
(null or a digest). `reason` is a required string for a hold and null otherwise.
Each entry also requires `interpretation`: `timezone` must match the binding,
`fold` identifies the actual repeated local occurrence (0 for the first, 1 for
the second; null only when the local hour is unambiguous), and `unit_conversion`
describes how the evidence's units become the normalized point fields. The UTC
`start` must agree with that timezone and fold. The ordinary sample builder
validates the twelve replacement points; aggregates are never supplied directly.
Staging retains the sealed document and its immutable originals in separate
object namespaces. It leaves the active root, raw delta evidence, and Recorder
unchanged. Pass the returned `correction_id` in `correction_ids` when
[planning](#plan-and-apply-one-exact-operation).

Staging and explicitly selecting a correction require the current entry binding.
After activation, the sealed configuration digest records admission. Routine
reuse keeps the original document and validates its entry identity, timezone,
method, and corrected quantity descriptors, so a configuration change outside
those quantities does not invalidate their reviewed evidence. An explicit hold
or a replacement whose raw or resolution witness no longer matches suppresses
the affected hour in coverage.

An active correction requires root version 4.

## Plan and apply one exact operation

Prepare compatible consumers and a [recovery set](#recovery-set). Call
`beestat_statistics.plan_hourly_history` as an active administrator.

```yaml
config_entry_id: example_entry
source_ids: [<sealed-source-manifest-sha256>]
correction_ids: [<staged-correction-document-sha256>]
quantity_ids: [thermostat:101:fan_runtime_hours]
start: '2026-09-01T00:00:00+00:00'
end: '2026-09-02T00:00:00+00:00'
archive_policy: reject
daily_policy: complete_points_else_legacy_day
operation_id: example-adoption-01
expected_revision: 0
consumer_contract:
  contract_version: 3
  consumers:
    - consumer_id: example-history-display
      version: example-candidate
      history_contract: 3
      daily_policy: complete_points_else_legacy_day
recovery_reference: example-consistent-recovery-set
detail_offset: 0
detail_limit: 100
```

Pass 1–2,048 distinct `source_id` values returned by `stage_hourly_source` in
`source_ids`. Optional `correction_ids` accepts up to 2,048 distinct IDs.
`archive_policy` is `reject`, `before_first_provider`, or `provider_gaps`.
`before_first_provider` allows qualified archive points before a known first
provider point. `provider_gaps` allows them wherever a provider point is absent.
Provider nulls and deletions are present points. Archive ordering, overwrites and
settlement remain unproven. The accepted policy applies to all retained archive
sources and persists into routine refreshes.
The plan retains the operator's consumer and recovery declarations without
validating consumers or creating backups. Planning reads immutable sources,
detached configuration and journal state, and fenced bounded native rows
without writing or reconciling. Pending or unsupported ownership blocks it.
The response includes the exact normalized `request` (with fixed `evaluated_at`),
`operation_id`, `plan_digest`, `expected_revision`, `status`, `blocking_reasons`,
counts and paged `batches`.
Each batch identifies a quantity/UTC month, bounds, before/intended digests and
counts. Page detail limits are 1–100; changing detail offset does not change the
plan's semantic digest.

Review the proposal, including any replacements and holds. Call
`beestat_statistics.apply_hourly_history` as an active administrator with the
explicit `config_entry_id`, returned `plan_digest`, and returned `request` as
`plan`. Apply regenerates the intent from sealed evidence and verifies the exact
digest and current revisions before durably accepting it. It returns the
[operation record](#exact-response-types-and-eligibility)
without waiting for the worker. Repeating the same ID and digest observes or
resumes the original intent. Conflicting reuse fails. Query and configuration
expose progress without effectful polling.

The entry worker journals at most one pending quantity/month write at a time,
covering up to 744 hour slots. Each sealed batch names an already saved
`proof_object` and the exact before/intended rows. The worker saves pending
intent, then fences and compares native state before submitting. It verifies
native readback and proof, then publishes the proof, advances the revision, and
clears pending in one root save. A third native state or metadata mismatch holds
the operation.
Reservations persist through failures, disablement, renames, removal and reload.

Recovery resumes the same intent after cancellation or upgrade. Verification
writes embedded proofs from v2026.10.10 and v2026.10.11 to the object store.
Replan an earlier release's unaccepted plan if apply rejects its digest.

### Recovery set

Older releases fail closed after v3 adoption. Recovery requires the root journal
`.storage/beestat_statistics.<entry_id>.hourly_import` and its complete object
namespace at the same path plus `.objects`, including correction documents and
their original evidence. The recovery set also includes the entry and marker,
Recorder rows and metadata, consumer configuration/assets, timezone/method and
exact component versions. Replacing code alone is not a rollback.
Restore the root and its objects from the same backup. Later generations collect
superseded proofs, operations and retired deltas the older root may require.

## Routine corrections after adoption

Routine imports refresh enabled adopted quantities under the accepted 45-day
policy. The entry worker resumes pending intent before another hourly
acquisition is admitted. The import pass advances any routine operation it
accepts to completion or a hold under its lock. Import partial reports pending,
held, or unverified hourly work. Enabled quantities outside hourly reservations
continue daily imports during a hold while saved ownership remains verifiable.
A source conflict or a timestamp the acquisition cannot place over an hour with
a committed value records a durable hold without a pending Recorder write.
Native charts can still show the retained rows.
Qualified coverage returns null for affected hours until a reviewed plan resolves
the hold. Historical rebuilds outside routine refresh also require an explicit
plan.

When a pass acquires hourly history, it
[resolves the acquisition's ordered rows](#stage-an-immutable-source-chunk) before
comparison with the committed revision and baseline digest, and validates owned
native rows in the policy window. A pass without a delta writes only if it
qualifies new hours or detects a source dispute.
A changed month's batch spans its first through last touched hour (changed
proof or row, hold or conflict), while its proof covers the whole month.
Unchanged quantity/month pairs keep byte-identical proofs and need no batch,
even when a source changes, because each hour binds its own lineage.
Native edits or deletions that disagree with committed proof remain in place,
are reported as unverified, and require a reviewed plan to reconcile.
Readers ignore the whole-window revision in older proofs. The first accepted
routine pass after an upgrade re-proves each window month once in the current
format.
Every unfinished accepted batch's window remains suppressed, including before its
pending intent is saved, between batches and while blocked. Completed batches
expose their newly verified proof.

Changed observations use `integration_delta_v1` with evaluation version
`beestat_points_delta_v1`. The sealed envelope binds acquisition identity and
actual source bounds, incoming integration-export byte hashes/counts, baseline
revision/digest and changed original row objects. These hashes commit to incoming
bytes; the delta does not retain or reconstruct the full incoming response.
The manager rechecks the baseline before acceptance; stale input requires a new
comparison, never substitution under an existing operation identity. Each
accepted acquisition supersedes the provider acquisitions in its baseline. The
root records only its nearest predecessors, since precedence uses the
transitive closure; lists saved in full by earlier releases are reduced on the
next accepted delta.

Routine planning includes every adopted quantity whose resource is still enabled
in one request. An adoption exceeding `MAX_QUANTITIES` produces the blocking reason
`history_routine_quantities_exceeded` in planning or the translated
`hourly_routine_quantities_exceeded` error on apply. Disabling quantities keeps
their selections but removes them from that count.

Selection stays bounded by the routine window: about one delta per resource and
window day plus the current day's passes, however long history runs. A
delta also re-carries every row of a closed UTC day in its window whose slots
two or more acquisitions win, when its capture covers every baseline stamp of
that day, so each closed day converges to one winning delta. A routine pass
then retires integration deltas in its window that win no slot, removing them
from the selection, monthly index and supersession relation while keeping the
precedence closure among the rest. The resolution digest must verify that the
remaining acquisitions preserve observations, conflicts, blocked windows and
the horizon. Otherwise nothing retires and a warning is logged. Each thermostat
retains a deterministic horizon witness, preferring an acquisition already
needed for its observations. Retirement protects reviewed orders and
out-of-window observations and conflicts. It also retains sources being
admitted, sources under a hold, and acquisitions that overlap an active
correction's dependency window for the same resource. Retired sources' hours
are re-proved in the same operation.

Collection retains admitted initial originals and externally staged sources. It
deletes a delta's manifest when the committed root no longer reaches it and its
baseline revision differs from the root's, so no later pass can admit it. It
deletes the original only when no retained manifest names it. The monthly
source index selects dependencies and preserves corrections, tombstones and
supersession outside the newest window.

After an operation completes and its root is durably verified, collection keeps
the current operation, batches and monthly index, current quantity/month
proofs and source holds, and every invalidation record. It deletes superseded
generations, including unreferenced leftovers from interrupted collection, so
storage is bounded by history length. Pending, blocked or failed operations
prevent collection. Home Assistant backups pause deletion to preserve the
root's dependencies. Unload stops collection and reloaded entries wait for
any running sweep before writing.
The [bundle limits](#stage-an-immutable-source-chunk) apply to the selected operation.
Internal catalog scans validate complete acquisition metadata, then select whole
overlapping originals. Only selected chunks count. Exceeding a limit blocks the
operation with its evidence intact.
Before replacing a conflicted root, the same immutable operation namespace
durably invalidates its predecessor token. A cold reader checks that record even
if Home Assistant has not yet saved the updated entry marker. The in-memory hold
starts before the write; cancellation and replacement workers wait for the same
write and readback. A hold survives a crash only after its invalidation record
is durably verified. Retain these records with the [recovery set](#recovery-set).
Changing the marker or restoring only an older root cannot remove a verified hold.

## Consumer display semantics

A consumer may show its last committed view with a stale label. Leave
unavailable qualified values as gaps, without guessed or Recorder-only values.
Consumers own display windows, ranking, averaging and legends. For comparisons
and averages, use only `eligible_intervals` under one `method_basis` and exclude
`provisional` and `partial` buckets. Equal counts do not establish equal
observations. A `legacy_day` carrying `historical_sample_completeness_unproven`
is ineligible for point-proven averages.
