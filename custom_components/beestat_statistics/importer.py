"""Fetch Beestat data and write it to Home Assistant external statistics."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Iterable
from datetime import UTC, datetime, timedelta
from datetime import date as dt_date
from functools import partial
from typing import Any, cast
from zoneinfo import ZoneInfo

from homeassistant.components.recorder.models.statistics import (
    StatisticData,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_metadata,
)
from homeassistant.components.recorder.tasks import SynchronizeTask
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.recorder import get_instance as get_recorder_instance

from .api import (
    BeestatApiError,
    BeestatAuthError,
    BeestatClient,
    BeestatPermanentError,
    BeestatResponseTooLargeError,
    exception_fingerprint,
)
from .config_model import (
    build_sensor_statistics as build_sensor_specs,
)
from .config_rows import isoformat_or_none, latest_iso_date
from .const import (
    CONF_HOURLY_HISTORY_ADOPTION,
    DEFAULT_SUMMARY_OVERLAP_DAYS,
    DOMAIN,
    STATISTIC_SOURCE,
    THERMOSTAT_POINT_STATISTICS,
)
from .coordinator import (
    BeestatRuntimeData,
    BeestatRuntimeDataCoordinator,
    TemporalContext,
)
from .hourly_history_contract import HourlyHistoryError
from .hourly_history_query import async_history_response
from .hourly_history_sync import (
    HourlyHistory,
    HourlyInventory,
    adoption,
    build_inventory,
    enabled,
    history_configuration,
)
from .hourly_recorder import HourlyRecorderError
from .import_evidence import (
    MAX_TRANSIENT_WINDOW_FAILURES,
    SkippedWindowEvidence,
    SkippedWindowResource,
)
from .import_support import (
    ImportResult,
    PreparedImport,
    SummaryImportPlan,
    _account_identity,
    _combined_import_result,
    _cumulative_seeds_during_period,
    _dedupe_rows,
    _filter_series_statistics,
    _filter_summary_rows_by_thermostat,
    _format_beestat_time,
    _hourly_resource_identities,
    _iter_windows,
    _latest_cumulative_starts,
    _point_window,
    _sensor_thermostat_map,
    _thermostat_data_end_map,
    _validate_thermostat_id,
)
from .raw_points import (
    RawPointIdentity,
    RawPointRequest,
    async_read_raw_points,
    validate_raw_point_identity,
)
from .runtime import BeestatStatisticsRuntime
from .statistics_builder import (
    CumulativeStatisticSeed,
    _local_midnight,
    apply_cumulative_seeds,
    build_statistics,
    cumulative_statistic_ids,
    detailed_runtime_statistic_ids,
)

_LOGGER = logging.getLogger(__name__)

_IMPORT_TEMPORAL_CONTEXT_ATTEMPTS = 3


class BeestatStatisticsImporter:
    """Fetch Beestat data and import derived daily statistics."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: BeestatClient,
        coordinator: BeestatRuntimeDataCoordinator,
        *,
        point_lookback_days: int,
    ) -> None:
        self._hass = hass
        self._client = client
        self._coordinator = coordinator
        self._point_lookback_days = point_lookback_days
        self._lock = asyncio.Lock()
        self._unloaded = False
        self._hourly = HourlyHistory(hass, client)
        coordinator.beestat_config_entry.async_on_unload(self._async_unload)

    @callback
    def _async_unload(self) -> None:
        """Prevent old service references from starting work after unload."""

        self._unloaded = True

    def _hourly_inventory(
        self, evaluated_at: datetime, existing: Collection[str] = ()
    ) -> HourlyInventory:
        entry = self._coordinator.beestat_config_entry
        data = self._coordinator.data
        return build_inventory(
            data.config,
            data.summary_rows,
            adoption(entry) if enabled(entry) else {},
            evaluated_at,
            existing,
        )

    def history_configuration(self) -> dict[str, Any]:
        """Project the hourly contract and quantities without a provider read."""
        entry = self._coordinator.beestat_config_entry
        data = self._coordinator.data
        temporal = self._coordinator.capture_temporal_context()
        return history_configuration(
            self._hourly_inventory(temporal.evaluated_at),
            _account_identity(entry, data),
        )

    def _history_entry_available(self) -> None:
        entry = self._coordinator.beestat_config_entry
        runtime = getattr(entry, "runtime_data", None)
        if (
            self._unloaded
            or self._coordinator.data is None
            or entry.state is not ConfigEntryState.LOADED
            or runtime is None
            or runtime.importer is not self
        ):
            raise HourlyHistoryError("history_entry_unavailable")

    async def async_get_hourly_history(self, request: dict[str, Any]) -> dict[str, Any]:
        """Answer a coverage request from Recorder rows."""
        self._history_entry_available()
        entry = self._coordinator.beestat_config_entry
        data = self._coordinator.data
        temporal = self._coordinator.capture_temporal_context()
        inventory = self._hourly_inventory(temporal.evaluated_at)
        return await async_history_response(
            self._hourly.recorder,
            request,
            inventory.descriptors,
            {
                "identity": _account_identity(entry, data),
                "timezone": temporal.local_tz.key,
                "evaluated_at": temporal.evaluated_at.isoformat(),
                "adoption": adoption(entry),
            },
        )

    async def async_import_hourly_points(
        self, request: dict[str, Any]
    ) -> dict[str, Any]:
        """Fill missing hours from an uploaded point file under the import lock."""
        async with self._lock:
            self._history_entry_available()
            entry = self._coordinator.beestat_config_entry
            if not enabled(entry):
                raise HourlyHistoryError("history_disabled")
            temporal = self._coordinator.capture_temporal_context()
            result = await self._hourly.async_import_points(
                self._hourly_inventory(temporal.evaluated_at),
                self._coordinator.data,
                request,
                evaluated_at=temporal.evaluated_at,
            )
            self._set_hourly_status("idle")
            return result

    def _set_hourly_status(self, status: str, *, finished: bool = True) -> None:
        """Publish status; the revision marks the end of every pass."""
        self._coordinator.hourly_history_status = status
        if finished:
            self._coordinator.hourly_history_revision = datetime.now(UTC).isoformat()
        self._coordinator.async_update_listeners()

    async def _async_sync_hourly(
        self, runtime_data: BeestatRuntimeData, *, lookback_days: int, rebuilding: bool
    ) -> tuple[str | None, frozenset[str]]:
        """Run one hourly pass; return its error code and the legacy ids it owns."""
        entry = self._coordinator.beestat_config_entry
        if not enabled(entry):
            return None, frozenset()
        temporal = self._coordinator.capture_temporal_context()
        known = frozenset(_hourly_resource_identities(runtime_data.config))
        existing = await self._async_existing_detailed_statistic_ids(
            runtime_data, allowed_legacy_ids=known
        )
        inventory = self._hourly_inventory(temporal.evaluated_at, existing)
        self._adopt(inventory, temporal)
        if rebuilding:
            return None, inventory.legacy_ids
        self._set_hourly_status("syncing", finished=False)
        error: str | None = None
        try:
            await self._hourly.async_sync(
                inventory,
                runtime_data,
                evaluated_at=temporal.evaluated_at,
                lookback_days=lookback_days,
            )
        except BeestatAuthError:
            error = "history_capture_failed"
            raise
        except (ValueError, BeestatApiError) as err:
            _LOGGER.warning("Hourly sync paused (%s)", exception_fingerprint(err))
            error = (
                str(err)
                if isinstance(err, (HourlyHistoryError, HourlyRecorderError))
                else "history_capture_failed"
            )
        finally:
            self._set_hourly_status("error" if error else "idle")
        return error, inventory.legacy_ids

    def _adopt(self, inventory: HourlyInventory, temporal: TemporalContext) -> None:
        """Record each quantity's timezone, adoption time and identities once."""
        entry = self._coordinator.beestat_config_entry
        saved = adoption(entry)
        added = {
            identifier: {
                "timezone": temporal.local_tz.key,
                "adopted_at": temporal.evaluated_at.isoformat(),
                "statistic_id": descriptor["statistic_id"],
                "legacy_statistic_ids": list(descriptor["legacy_statistic_ids"]),
            }
            for identifier, descriptor in inventory.descriptors.items()
            if identifier not in saved
        }
        if added:
            self._hass.config_entries.async_update_entry(
                entry,
                options={**entry.options, CONF_HOURLY_HISTORY_ADOPTION: saved | added},
            )

    async def async_get_raw_points(self, request: RawPointRequest) -> dict[str, Any]:
        """Run a bounded source read under the loaded entry's task lifecycle."""

        entry = self._coordinator.beestat_config_entry
        runtime = entry.runtime_data
        self._raw_point_identity(request, runtime)
        return await entry.async_create_background_task(
            self._hass,
            self._async_get_raw_points(request, runtime),
            f"{DOMAIN}_get_raw_points",
        )

    def _raw_point_identity(
        self, request: RawPointRequest, runtime: BeestatStatisticsRuntime
    ) -> RawPointIdentity:
        entry = self._coordinator.beestat_config_entry
        if (
            self._unloaded
            or entry.state is not ConfigEntryState.LOADED
            or entry.runtime_data is not runtime
            or runtime.importer is not self
            or runtime.client is not self._client
            or runtime.coordinator is not self._coordinator
        ):
            raise RuntimeError(
                "Beestat Statistics config entry is unloaded or replaced"
            )
        data = self._coordinator.data
        return validate_raw_point_identity(
            request,
            data.config,
            data.thermostat_rows,
            data.sensor_rows,
            config_entry_id=entry.entry_id,
            metadata_fetched_at=data.fetched_at,
        )

    async def _async_get_raw_points(
        self, request: RawPointRequest, runtime: BeestatStatisticsRuntime
    ) -> dict[str, Any]:
        async with self._lock:
            identity = self._raw_point_identity(request, runtime)
            response = await async_read_raw_points(runtime.client, request, identity)
            if self._raw_point_identity(request, runtime) != identity:
                raise ValueError("Cached resource identity changed during source read")
            return response

    async def async_import_statistics(
        self,
        *,
        point_lookback_days: int | None = None,
        skip_sync: bool = False,
        force_full_summary: bool = False,
        rebuild_start: dt_date | None = None,
        rebuild_end: dt_date | None = None,
        thermostat_id: int | None = None,
    ) -> ImportResult:
        """Sync Beestat and import external statistics."""

        if self._unloaded:
            raise RuntimeError("Beestat Statistics config entry is unloaded")
        return (
            await self._coordinator.beestat_config_entry.async_create_background_task(
                self._hass,
                self._async_import_statistics(
                    point_lookback_days=point_lookback_days,
                    skip_sync=skip_sync,
                    force_full_summary=force_full_summary,
                    rebuild_start=rebuild_start,
                    rebuild_end=rebuild_end,
                    thermostat_id=thermostat_id,
                ),
                f"{DOMAIN}_import_statistics",
            )
        )

    async def _async_import_statistics(
        self,
        *,
        point_lookback_days: int | None,
        skip_sync: bool,
        force_full_summary: bool,
        rebuild_start: dt_date | None,
        rebuild_end: dt_date | None,
        thermostat_id: int | None,
    ) -> ImportResult:
        """Run both disjoint writers under the existing config-entry lock."""

        async with self._lock:
            if self._unloaded:
                raise RuntimeError("Beestat Statistics config entry is unloaded")
            lookback_days = point_lookback_days or self._point_lookback_days
            runtime_data = await self._coordinator.async_refresh_runtime(
                skip_sync=skip_sync,
                summary_window=not force_full_summary,
            )
            _validate_thermostat_id(runtime_data, thermostat_id)
            blocked, excluded = await self._async_sync_hourly(
                runtime_data,
                lookback_days=lookback_days,
                rebuilding=rebuild_start is not None
                or rebuild_end is not None
                or thermostat_id is not None,
            )
            if self._unloaded:
                raise RuntimeError("Beestat Statistics config entry is unloaded")
            runtime_data = self._coordinator.data
            allowed = frozenset(_hourly_resource_identities(runtime_data.config))
            legacy_result: ImportResult | None = None
            if allowed - excluded:
                legacy_result = await self._async_import_legacy(
                    runtime_data,
                    lookback_days=lookback_days,
                    force_full_summary=force_full_summary,
                    rebuild_start=rebuild_start,
                    rebuild_end=rebuild_end,
                    thermostat_id=thermostat_id,
                    excluded_legacy_ids=excluded,
                )
            result = _combined_import_result(
                legacy_result,
                has_hourly=bool(excluded),
                hourly_blocked_reason=blocked,
            )
            self._record_import_result(result)
            return result

    def _record_import_result(self, result: ImportResult) -> None:
        self._coordinator.async_record_import_result(
            imported_series=result.imported_series,
            imported_rows=result.imported_rows,
            source_rows=result.source_rows,
            skipped_windows=result.skipped_windows,
            skipped_runtime_thermostat_windows=result.skipped_runtime_thermostat_windows,
            skipped_runtime_sensor_windows=result.skipped_runtime_sensor_windows,
            skipped_window_examples=result.skipped_window_examples,
            summary_mode=result.summary_mode,
            summary_window_start=result.summary_window_start,
            summary_window_end=result.summary_window_end,
            summary_overlap_days=result.summary_overlap_days,
            summary_fallback_reason=result.summary_fallback_reason,
            cumulative_seed_count=result.cumulative_seed_count,
            coverage_incomplete=result.coverage_incomplete,
            writer_result={
                "legacy_imported_series": result.imported_series,
                "legacy_imported_rows": result.imported_rows,
                "hourly_blocked_reason": result.hourly_blocked_reason,
            },
        )
        _LOGGER.info(
            "Imported %s Beestat rows across %s series; mode=%s hourly_blocked=%s",
            result.imported_rows,
            result.imported_series,
            result.summary_mode,
            result.hourly_blocked_reason,
        )

    async def _async_import_legacy(
        self,
        runtime_data: BeestatRuntimeData,
        *,
        lookback_days: int,
        force_full_summary: bool,
        rebuild_start: dt_date | None,
        rebuild_end: dt_date | None,
        thermostat_id: int | None,
        excluded_legacy_ids: frozenset[str],
    ) -> ImportResult:
        """Keep enabled unadmitted quantities on their existing daily writer."""

        prepared: PreparedImport | None = None
        for attempt in range(_IMPORT_TEMPORAL_CONTEXT_ATTEMPTS):
            temporal_context = self._coordinator.capture_temporal_context()
            allowed_legacy_ids = (
                frozenset(_hourly_resource_identities(runtime_data.config))
                - excluded_legacy_ids
            )
            prepared = await self._async_prepare_import(
                runtime_data,
                lookback_days=lookback_days,
                force_full_summary=force_full_summary,
                rebuild_start=rebuild_start,
                rebuild_end=rebuild_end,
                thermostat_id=thermostat_id,
                temporal_context=temporal_context,
                allowed_legacy_ids=allowed_legacy_ids,
            )
            if (
                self._coordinator.temporal_context_is_current(temporal_context)
                and runtime_data.config == self._coordinator.data.config
            ):
                break
            if attempt + 1 == _IMPORT_TEMPORAL_CONTEXT_ATTEMPTS:
                raise RuntimeError(
                    "Home Assistant timezone or writer configuration changed repeatedly during "
                    "Beestat statistics import"
                )
            _LOGGER.info(
                "Restarting Beestat statistics preparation after a Home "
                "Assistant timezone change"
            )
            runtime_data = self._coordinator.data

        assert prepared is not None

        imported_rows = 0
        for item in prepared.series:
            async_add_external_statistics(
                self._hass,
                cast(StatisticMetaData, item.metadata),
                cast(Iterable[StatisticData], item.statistics),
            )
            imported_rows += len(item.statistics)

        return ImportResult(
            imported_series=len(prepared.series),
            imported_rows=imported_rows,
            source_rows=prepared.source_rows,
            skipped_windows=prepared.skipped_windows.total_count,
            skipped_runtime_thermostat_windows=(
                prepared.skipped_windows.runtime_thermostat_count
            ),
            skipped_runtime_sensor_windows=(
                prepared.skipped_windows.runtime_sensor_count
            ),
            skipped_window_examples=prepared.skipped_windows.examples,
            summary_mode=prepared.summary_plan.mode,
            summary_window_start=isoformat_or_none(prepared.summary_plan.window_start),
            summary_window_end=isoformat_or_none(prepared.summary_plan.window_end),
            summary_overlap_days=prepared.summary_plan.overlap_days,
            summary_fallback_reason=prepared.summary_plan.fallback_reason,
            cumulative_seed_count=len(prepared.summary_plan.seeds),
        )

    async def _async_prepare_import(
        self,
        runtime_data: BeestatRuntimeData,
        *,
        lookback_days: int,
        force_full_summary: bool,
        rebuild_start: dt_date | None,
        rebuild_end: dt_date | None,
        thermostat_id: int | None,
        temporal_context: TemporalContext,
        allowed_legacy_ids: frozenset[str],
    ) -> PreparedImport:
        """Prepare one coherent local-time import before Recorder writes."""

        existing_statistic_ids = await self._async_existing_detailed_statistic_ids(
            runtime_data, allowed_legacy_ids=allowed_legacy_ids
        )
        summary_plan = await self._async_summary_import_plan(
            runtime_data,
            force_full_summary=force_full_summary,
            temporal_context=temporal_context,
            existing_statistic_ids=existing_statistic_ids,
            allowed_legacy_ids=allowed_legacy_ids,
        )
        summary_rows = _filter_summary_rows_by_thermostat(
            summary_plan.rows,
            thermostat_id,
        )
        skipped_windows = SkippedWindowEvidence()
        thermostat_rows_by_id = await self._async_fetch_point_rows(
            "runtime_thermostat",
            lookback_days,
            runtime_data,
            skipped_windows,
            start_day=rebuild_start,
            end_day=rebuild_end,
            thermostat_id=thermostat_id,
            temporal_context=temporal_context,
            allowed_statistic_ids=allowed_legacy_ids,
        )
        sensor_rows_by_id = await self._async_fetch_point_rows(
            "runtime_sensor",
            lookback_days,
            runtime_data,
            skipped_windows,
            start_day=rebuild_start,
            end_day=rebuild_end,
            thermostat_id=thermostat_id,
            temporal_context=temporal_context,
            allowed_statistic_ids=allowed_legacy_ids,
        )
        series = build_statistics(
            summary_rows,
            thermostat_rows_by_id,
            sensor_rows_by_id,
            temporal_context.local_tz,
            runtime_data.config,
            existing_statistic_ids=existing_statistic_ids,
        )
        known_ids = _hourly_resource_identities(runtime_data.config)
        if any(item.statistic_id not in known_ids for item in series):
            raise ValueError("Legacy output has no verified resource identity")
        series = [item for item in series if item.statistic_id in allowed_legacy_ids]
        if summary_plan.seeds:
            series = apply_cumulative_seeds(series, summary_plan.seeds)
        if rebuild_start is not None or rebuild_end is not None:
            series = _filter_series_statistics(
                series,
                start_day=rebuild_start,
                end_day=rebuild_end,
                local_tz=temporal_context.local_tz,
            )
        return PreparedImport(
            summary_plan=summary_plan,
            source_rows=len(summary_rows)
            + sum(len(rows) for rows in thermostat_rows_by_id.values())
            + sum(len(rows) for rows in sensor_rows_by_id.values()),
            skipped_windows=skipped_windows,
            series=[item for item in series if item.statistics],
        )

    async def _async_summary_import_plan(
        self,
        runtime_data: BeestatRuntimeData,
        *,
        force_full_summary: bool,
        temporal_context: TemporalContext,
        existing_statistic_ids: frozenset[str],
        allowed_legacy_ids: frozenset[str],
    ) -> SummaryImportPlan:
        if force_full_summary:
            return await self._async_full_summary_plan(
                runtime_data, fallback_reason="forced_full_baseline"
            )

        cached_rows = list(runtime_data.summary_rows)
        statistic_ids = cumulative_statistic_ids(
            runtime_data.config,
            cached_rows,
            existing_statistic_ids=existing_statistic_ids,
        )
        statistic_ids = tuple(
            value for value in statistic_ids if value in allowed_legacy_ids
        )
        if not statistic_ids:
            return SummaryImportPlan.full(
                cached_rows,
                fallback_reason="no_cumulative_statistics",
            )

        latest_by_id = await self._async_latest_cumulative_starts(statistic_ids)
        if len(latest_by_id) != len(statistic_ids):
            return await self._async_full_summary_plan(
                runtime_data, fallback_reason="missing_latest_recorder_statistics"
            )

        latest_day = min(
            value.astimezone(temporal_context.local_tz).date()
            for value in latest_by_id.values()
        )
        window_start = latest_day - timedelta(days=DEFAULT_SUMMARY_OVERLAP_DAYS)
        window_end = (
            latest_iso_date(cached_rows)
            or temporal_context.evaluated_at.astimezone(
                temporal_context.local_tz
            ).date()
        )
        if window_start > window_end:
            return await self._async_full_summary_plan(
                runtime_data, fallback_reason="empty_summary_window"
            )

        seeds = await self._async_cumulative_seeds(
            statistic_ids,
            seed_day=window_start - timedelta(days=1),
            window_start=window_start,
            local_tz=temporal_context.local_tz,
        )
        if len(seeds) != len(statistic_ids):
            return await self._async_full_summary_plan(
                runtime_data, fallback_reason="missing_prior_recorder_seed"
            )

        try:
            rows = await self._client.async_read_runtime_thermostat_summary(
                window_start.isoformat(),
                window_end.isoformat(),
            )
        except BeestatAuthError:
            raise
        except BeestatApiError:
            _LOGGER.warning(
                "Falling back to full Beestat summary baseline after windowed read failed"
            )
            return await self._async_full_summary_plan(
                runtime_data, fallback_reason="summary_window_read_failed"
            )

        # The Recorder window can include hardware absent from the recent cache,
        # or a correction can introduce another stage between the two reads.
        if (
            not {
                value
                for value in cumulative_statistic_ids(
                    runtime_data.config,
                    rows,
                    existing_statistic_ids=existing_statistic_ids,
                )
                if value in allowed_legacy_ids
            }
            <= seeds.keys()
        ):
            return await self._async_full_summary_plan(
                runtime_data, fallback_reason="missing_prior_recorder_seed"
            )

        return SummaryImportPlan(
            rows=rows,
            seeds=seeds,
            mode="windowed",
            window_start=window_start,
            window_end=window_end,
            overlap_days=DEFAULT_SUMMARY_OVERLAP_DAYS,
            fallback_reason=None,
        )

    async def _async_full_summary_plan(
        self,
        runtime_data: BeestatRuntimeData,
        *,
        fallback_reason: str,
    ) -> SummaryImportPlan:
        rows = (
            list(runtime_data.summary_rows)
            if runtime_data.summary_rows_full
            else await self._client.async_read_id("runtime_thermostat_summary")
        )
        return SummaryImportPlan.full(rows, fallback_reason=fallback_reason)

    async def _async_existing_detailed_statistic_ids(
        self,
        runtime_data: BeestatRuntimeData,
        *,
        allowed_legacy_ids: frozenset[str],
    ) -> frozenset[str]:
        """Retain imported hardware even when its source runtime becomes all zero."""

        statistic_ids = set(detailed_runtime_statistic_ids(runtime_data.config))
        statistic_ids.intersection_update(allowed_legacy_ids)
        recorder = get_recorder_instance(self._hass)
        # Reads use a different executor from imports. Queue an unconditional
        # marker so even the last running import, including an old entry's
        # queued work, is processed before inventory and cumulative seed reads.
        # Aggregate-only daily partitions still need that cumulative seed fence.
        synchronized: asyncio.Future[None] = self._hass.loop.create_future()
        recorder.queue_task(SynchronizeTask(synchronized))
        await asyncio.shield(synchronized)
        if not statistic_ids:
            return frozenset()
        metadata = await recorder.async_add_executor_job(
            partial(get_metadata, self._hass, statistic_ids=statistic_ids)
        )
        return frozenset(metadata)

    async def _async_latest_cumulative_starts(
        self,
        statistic_ids: Iterable[str],
    ) -> dict[str, datetime]:
        return await get_recorder_instance(self._hass).async_add_executor_job(
            partial(_latest_cumulative_starts, self._hass, tuple(statistic_ids))
        )

    async def _async_cumulative_seeds(
        self,
        statistic_ids: Iterable[str],
        *,
        seed_day: dt_date,
        window_start: dt_date,
        local_tz: ZoneInfo,
    ) -> dict[str, CumulativeStatisticSeed]:
        return await get_recorder_instance(self._hass).async_add_executor_job(
            partial(
                _cumulative_seeds_during_period,
                self._hass,
                tuple(statistic_ids),
                _local_midnight(seed_day, local_tz).astimezone(UTC),
                _local_midnight(window_start, local_tz).astimezone(UTC),
            )
        )

    async def _async_fetch_point_rows(
        self,
        resource: SkippedWindowResource,
        lookback_days: int,
        runtime_data: BeestatRuntimeData,
        skipped_windows: SkippedWindowEvidence,
        *,
        start_day: dt_date | None = None,
        end_day: dt_date | None = None,
        thermostat_id: int | None = None,
        temporal_context: TemporalContext,
        allowed_statistic_ids: frozenset[str],
    ) -> dict[int, list[dict[str, Any]]]:
        start, end = _point_window(
            lookback_days,
            temporal_context.local_tz,
            start_day,
            end_day,
            evaluated_at=temporal_context.evaluated_at,
        )
        thermostat_data_end = _thermostat_data_end_map(runtime_data.thermostat_rows)

        if resource == "runtime_thermostat":
            id_field = "thermostat_id"
            thermostat_ids = sorted(
                thermostat.thermostat_id
                for thermostat in runtime_data.config.thermostats
                if thermostat_id is None or thermostat.thermostat_id == thermostat_id
                if any(
                    f"{STATISTIC_SOURCE}:{thermostat.slug}_{spec.statistic_suffix}"
                    in allowed_statistic_ids
                    for spec in THERMOSTAT_POINT_STATISTICS
                )
            )
            resources: Iterable[tuple[int, int | None]] = (
                (item_id, item_id) for item_id in thermostat_ids
            )
        else:
            id_field = "sensor_id"
            sensor_to_thermostat = _sensor_thermostat_map(runtime_data.sensor_rows)
            configured_sensor_ids = {
                sensor.sensor_id
                for sensor in runtime_data.config.sensors
                if thermostat_id is None or sensor.thermostat_id == thermostat_id
            }
            sensor_ids = sorted(
                {
                    spec.sensor_id
                    for spec in build_sensor_specs(runtime_data.config)
                    if spec.sensor_id in configured_sensor_ids
                    if f"{STATISTIC_SOURCE}:{spec.statistic_suffix}"
                    in allowed_statistic_ids
                }
            )
            resources = (
                (sensor_id, sensor_to_thermostat.get(sensor_id))
                for sensor_id in sensor_ids
            )

        rows_by_id: dict[int, list[dict[str, Any]]] = {}
        for resource_id, parent_id in resources:
            rows: list[dict[str, Any]] = []
            cap_end = min(
                end,
                thermostat_data_end.get(parent_id, end)
                if parent_id is not None
                else end,
            )
            for window_start, window_end in _iter_windows(start, cap_end):
                rows.extend(
                    await self._async_read_runtime_window(
                        resource,
                        resource_id,
                        window_start,
                        window_end,
                        skipped_windows,
                    )
                )
            rows_by_id[resource_id] = _dedupe_rows(rows, id_field=id_field)
        return rows_by_id

    async def _async_read_runtime_window(
        self,
        resource: SkippedWindowResource,
        resource_id: int,
        start: datetime,
        end: datetime,
        skipped_windows: SkippedWindowEvidence,
    ) -> list[dict[str, Any]]:
        """Recover oversized source windows with one bounded bisection policy."""

        read = (
            self._client.async_read_runtime_thermostat
            if resource == "runtime_thermostat"
            else self._client.async_read_runtime_sensor
        )
        formatted_start = _format_beestat_time(start)
        formatted_end = _format_beestat_time(end)
        try:
            window_rows = await read(resource_id, formatted_start, formatted_end)
            skipped_windows.transient_failure_count = 0
            return window_rows
        except BeestatAuthError, BeestatPermanentError:
            raise
        except BeestatApiError as err:
            if not isinstance(err, BeestatResponseTooLargeError):
                # Timeouts and server errors already used the client's retries;
                # a budget of consecutive failures keeps an outage from fanning
                # out into one retried request per bisected window, while a
                # successful read shows the source is up and resets it.
                skipped_windows.transient_failure_count += 1
                if skipped_windows.transient_failure_count > (
                    MAX_TRANSIENT_WINDOW_FAILURES
                ):
                    raise
            if end - start > timedelta(days=1):
                midpoint = start + ((end - start) / 2)
                rows: list[dict[str, Any]] = []
                rows.extend(
                    await self._async_read_runtime_window(
                        resource,
                        resource_id,
                        start,
                        midpoint,
                        skipped_windows,
                    )
                )
                rows.extend(
                    await self._async_read_runtime_window(
                        resource,
                        resource_id,
                        midpoint,
                        end,
                        skipped_windows,
                    )
                )
                return rows

            skipped_windows.record(
                resource,
                start=formatted_start,
                end=formatted_end,
            )
            _LOGGER.warning(
                "Skipping Beestat %s window start=%s end=%s: %s",
                resource,
                formatted_start,
                formatted_end,
                exception_fingerprint(err),
            )
            return []
