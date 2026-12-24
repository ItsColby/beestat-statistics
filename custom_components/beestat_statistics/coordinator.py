"""Runtime-summary coordinator for Beestat native Home Assistant entities."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, date, datetime, time, timedelta
from math import isfinite
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.unit_conversion import TemperatureConverter

from .alerts import is_filter_alert, normalize_alert
from .api import (
    BeestatApiError,
    BeestatAuthError,
    BeestatClient,
    BeestatSyncRejectedError,
    exception_fingerprint,
)
from .blower_power import PowerStatisticsCache
from .config_model import (
    BeestatConfig,
    ConfiguredSensor,
    ConfiguredThermostat,
    build_beestat_config,
)
from .config_payload import entry_runtime_config_data
from .config_rows import (
    as_bool,
    finite_float_or_none,
    latest_iso_date,
    optional_bool,
    parse_iso_date_prefix,
    parse_source_datetime,
    row_resource_id,
    rows_by_thermostat_id,
    string_or_none,
)
from .const import (
    CLOUD_DATA_STALE_GRACE_MINUTES,
    CLOUD_DATA_STALE_MINIMUM_MINUTES,
    DEFAULT_SCAN_INTERVAL_SECONDS,
    DOMAIN,
    FILTER_RECENT_RUNTIME_DAYS,
)
from .filter_forecast import FilterForecast, build_filter_forecast
from .import_status import DismissAttempt, ImportRecord, ImportResult
from .profile import ProfileSensorReference, ScheduleProfile, schedule_profiles_by_ref
from .temperature import absolute_temperature_value
from .thermostat_settings import (
    ThermostatSettingsSnapshot,
    build_thermostat_settings_snapshots,
)

_LOGGER = logging.getLogger(__name__)
_SUMMARY_TEMPORAL_CONTEXT_ATTEMPTS = 2

if TYPE_CHECKING:
    from .runtime import BeestatStatisticsConfigEntry


@dataclass(frozen=True, slots=True)
class ThermostatRuntimeSummary:
    """Derived daily runtime summary values for one Beestat thermostat."""

    latest_date: date | None
    lag_days: int | None
    filter_forecast: FilterForecast


@dataclass(frozen=True, slots=True)
class ThermostatMetadata:
    """Beestat thermostat metadata useful as native HA status."""

    data_begin: datetime | None
    data_end: datetime | None
    data_lag_minutes: int | None
    current_climate_ref: str | None
    current_climate_name: str | None
    scheduled_climate_ref: str | None
    scheduled_climate_name: str | None
    next_scheduled_climate_ref: str | None
    next_scheduled_climate_name: str | None
    next_scheduled_at: datetime | None
    schedule_profiles: tuple[ScheduleProfile, ...]
    active_sensor_count: int | None
    active_alert_count: int
    active_alerts: tuple[dict[str, Any], ...]
    current_profile_sensors: tuple[ProfileSensorReference, ...] = ()

    @property
    def current_profile_sensor_names(self) -> tuple[str, ...]:
        return tuple(
            sensor.name or "Unnamed sensor" for sensor in self.current_profile_sensors
        )


@dataclass(frozen=True, slots=True)
class SensorMetadata:
    """Beestat sensor metadata useful for source diagnostics."""

    sensor_id: int
    thermostat_id: int | None
    name: str | None
    identifier: str | None
    sensor_type: str | None
    in_use: bool | None
    inactive: bool
    deleted: bool


@dataclass(frozen=True, slots=True)
class RoomTemperatureSpread:
    """Local temperatures for the sensors participating in the current profile."""

    value: float | None
    unit: str | None
    participating_sensor_count: int
    valid_sensor_count: int
    participating_sensor_names: tuple[str, ...]
    unavailable_sensor_names: tuple[str, ...]
    hottest_sensor_name: str | None
    coldest_sensor_name: str | None


@dataclass(frozen=True, slots=True)
class BeestatRuntimeData:
    """Latest Beestat runtime summary readback."""

    config: BeestatConfig
    fetched_at: datetime
    projected_at: datetime
    sync_success_at: datetime | None
    metadata_sync_success_at: datetime | None
    summary_rows: tuple[dict[str, Any], ...]
    summary_rows_full: bool
    summary_window_start: date | None
    summary_window_end: date | None
    thermostat_rows: tuple[dict[str, Any], ...]
    sensor_rows: tuple[dict[str, Any], ...]
    thermostats: dict[int, ThermostatRuntimeSummary]
    thermostat_metadata: dict[int, ThermostatMetadata]
    sensor_metadata: dict[int, SensorMetadata]
    thermostat_settings: dict[int, ThermostatSettingsSnapshot] = dataclass_field(
        default_factory=dict
    )
    room_temperature_spreads: dict[int, RoomTemperatureSpread] = dataclass_field(
        default_factory=dict
    )


class BeestatRuntimeDataCoordinator(DataUpdateCoordinator[BeestatRuntimeData]):
    """Coordinate Beestat runtime sync/read calls for sensors and imports."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: BeestatStatisticsConfigEntry,
        client: BeestatClient,
        *,
        local_tz: ZoneInfo,
        scan_interval_seconds: int = DEFAULT_SCAN_INTERVAL_SECONDS,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_runtime",
            config_entry=config_entry,
        )
        self._client = client
        self._refresh_lock = asyncio.Lock()
        self._closed = False
        self._beestat_config_entry = config_entry
        self._local_tz = local_tz
        self._power_statistics = PowerStatisticsCache(hass, local_tz)
        self._cloud_data_stale_threshold_minutes = cloud_data_stale_threshold_minutes(
            scan_interval_seconds
        )
        self.last_error: str | None = None
        self.last_error_at: datetime | None = None
        self._operation_errors: dict[str, tuple[str, datetime]] = {}
        self._refresh_error_exc: Exception | None = None
        self.import_record = ImportRecord()
        self.hourly_history_revision: str | None = None
        self.hourly_history_status: str = "idle"
        self.last_filter_alert_dismiss: DismissAttempt | None = None
        self._cancel_projection_boundary: Callable[[], None] | None = None
        config_entry.async_on_unload(self._async_cancel_projection_boundary)
        config_entry.async_on_unload(self._async_mark_closed)

    @callback
    def _async_mark_closed(self) -> None:
        """Reject work retained by callers after the config entry unloads."""

        self._closed = True

    @property
    def is_closed(self) -> bool:
        """Return whether this runtime has relinquished its config-entry ownership."""

        return self._closed

    @property
    def status(self) -> str:
        """Return a compact operator status."""

        if self.last_error is not None:
            return "error"
        if self.data is None:
            return "unknown"
        return "ok"

    @property
    def local_tz(self) -> ZoneInfo:
        """Return the Home Assistant local time zone used for Beestat dates."""

        return self._local_tz

    @property
    def cloud_data_stale_threshold_minutes(self) -> int:
        """Return the cadence-aware Beestat source-lag threshold."""

        return self._cloud_data_stale_threshold_minutes

    @property
    def beestat_config_entry(self) -> BeestatStatisticsConfigEntry:
        """Return the non-optional config entry supplied at construction."""

        return self._beestat_config_entry

    @callback
    def async_rebuild_runtime_from_cached_rows(self) -> None:
        """Rebuild derived state after a local change without I/O.

        Cached rows say nothing about Beestat, so a failed refresh stays failed.
        """

        data = self.data
        if data is None:
            return
        self.data = self._build_cached_runtime_data(data, datetime.now(UTC))
        self.async_update_listeners()
        self._async_schedule_projection_boundary()

    @callback
    def async_set_updated_data(self, data: BeestatRuntimeData) -> None:
        """Publish source data and replace its local projection deadline."""

        super().async_set_updated_data(data)
        self._async_schedule_projection_boundary(data)

    @callback
    def _async_refresh_finished(self) -> None:
        """Schedule cached projections after framework-owned refreshes too."""

        if self.last_update_success and not self._closed:
            self._async_schedule_projection_boundary()

    @callback
    def _async_schedule_projection_boundary(
        self,
        data: BeestatRuntimeData | None = None,
        *,
        now: datetime | None = None,
    ) -> None:
        """Schedule the earliest I/O-free cached projection boundary."""

        self._async_cancel_projection_boundary()
        if data is None:
            data = self.data
        if data is None:
            return
        deadline = _next_projection_deadline(
            data,
            self._local_tz,
            self.cloud_data_stale_threshold_minutes,
        )
        if now is None:
            now = datetime.now(UTC)
        if deadline <= now:
            self._async_rebuild_projection_from_cached(now)
            return
        self._cancel_projection_boundary = async_track_point_in_utc_time(
            self.hass,
            self._async_handle_projection_boundary,
            deadline,
        )

    @callback
    def _async_cancel_projection_boundary(self) -> None:
        """Cancel the config-entry-owned cached projection callback."""

        if self._cancel_projection_boundary is None:
            return
        cancel = self._cancel_projection_boundary
        self._cancel_projection_boundary = None
        cancel()

    @callback
    def _async_handle_projection_boundary(self, _scheduled_at: datetime) -> None:
        """Rebuild a due projection using the actual callback evaluation time."""

        self._async_rebuild_projection_from_cached(datetime.now(UTC))

    @callback
    def _async_rebuild_projection_from_cached(self, now: datetime) -> None:
        """Rebuild elapsed projections from cached rows without external I/O."""

        self._cancel_projection_boundary = None
        data = self.data
        if data is None:
            return
        projected = self._build_cached_runtime_data(data, now)
        if _projection_changed(data, projected):
            self.data = projected
            self.async_update_listeners()
        self._async_schedule_projection_boundary(projected, now=now)

    async def _async_update_data(self) -> BeestatRuntimeData:
        try:
            try:
                return await self._async_fetch_runtime_data(skip_sync=False)
            except BeestatSyncRejectedError:
                if self.data is not None:
                    raise
                _LOGGER.warning(
                    "Beestat declined startup synchronization; reading available data"
                )
                return await self._async_fetch_runtime_data(skip_sync=True)
        except BeestatAuthError:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="beestat_auth_failed",
            ) from None
        except Exception:  # noqa: BLE001 - translate at the coordinator boundary
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="beestat_request_failed",
            ) from None

    async def async_refresh_runtime(
        self,
        *,
        skip_sync: bool = False,
        summary_window: bool = False,
    ) -> BeestatRuntimeData:
        """Refresh Beestat runtime summary data and notify coordinator entities."""

        if self._closed:
            raise asyncio.CancelledError
        return await self._beestat_config_entry.async_create_background_task(
            self.hass,
            self._async_refresh_runtime(
                skip_sync=skip_sync,
                summary_window=summary_window,
            ),
            f"{DOMAIN}_runtime_refresh",
        )

    async def _async_refresh_runtime(
        self,
        *,
        skip_sync: bool,
        summary_window: bool,
    ) -> BeestatRuntimeData:
        """Refresh in an entry-owned task that is cancelled during unload."""

        try:
            data = await self._async_fetch_runtime_data(
                skip_sync=skip_sync,
                summary_window=summary_window,
            )
        except Exception as err:
            safe_error: Exception = err
            if not isinstance(err, BeestatApiError):
                safe_error = UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="beestat_request_failed",
                )
            self.async_set_update_error(safe_error)
            self._refresh_error_exc = safe_error
            if isinstance(err, BeestatAuthError):
                self._beestat_config_entry.async_start_reauth_if_available(self.hass)
            if safe_error is err:
                raise
            raise safe_error from None
        self.async_set_updated_data(data)
        return data

    async def async_dismiss_filter_alerts(self, thermostat_id: int) -> int:
        """Dismiss active Beestat filter alerts for one thermostat."""

        if self._closed:
            raise asyncio.CancelledError
        return await self._beestat_config_entry.async_create_background_task(
            self.hass,
            self._async_dismiss_filter_alerts(thermostat_id),
            f"{DOMAIN}_dismiss_filter_alerts",
        )

    async def _async_dismiss_filter_alerts(self, thermostat_id: int) -> int:
        """Dismiss alerts only while the requesting config entry remains loaded."""

        attempt = DismissAttempt(datetime.now(UTC), thermostat_id)
        self.last_filter_alert_dismiss = attempt
        data = self.data
        if data is None:
            self.async_update_listeners()
            return 0
        row = rows_by_thermostat_id(data.thermostat_rows).get(thermostat_id)
        if row is None:
            self.async_update_listeners()
            return 0

        guids = _filter_alert_guids(row)
        attempt = replace(attempt, matched=len(guids))
        self.last_filter_alert_dismiss = attempt
        dismissed = 0
        try:
            for guid in guids:
                await self._client.async_dismiss_alert(thermostat_id, guid)
                dismissed += 1
        except Exception as err:
            self.last_filter_alert_dismiss = replace(
                attempt, dismissed=dismissed, error=self._client.redact_error(err)
            )
            self.async_update_listeners()
            raise

        self.last_filter_alert_dismiss = replace(attempt, dismissed=dismissed)
        self.async_update_listeners()
        return dismissed

    @callback
    def async_record_import_result(self, result: ImportResult) -> None:
        """Record the latest Recorder import for diagnostic entities."""

        self._clear_operation_error("import")
        self.import_record = ImportRecord(result, datetime.now(UTC))
        self.async_update_listeners()

    @callback
    def async_record_import_error(self, err: Exception) -> None:
        """Record a failed Recorder import for diagnostic entities."""

        self.import_record = replace(self.import_record, failed=True)
        if err is not self._refresh_error_exc:
            # The import's own refresh failure is already recorded as "refresh"
            # and only a successful refresh may clear it.
            self._async_record_error(err, "import")

    async def _async_fetch_runtime_data(
        self,
        *,
        skip_sync: bool,
        summary_window: bool = False,
    ) -> BeestatRuntimeData:
        """Serialize acquisition and its pending-boundary writes for this entry."""

        async with self._refresh_lock:
            if self._closed:
                raise asyncio.CancelledError
            return await self._async_fetch_runtime_data_locked(
                skip_sync=skip_sync,
                summary_window=summary_window,
            )

    async def _async_fetch_runtime_data_locked(
        self,
        *,
        skip_sync: bool,
        summary_window: bool,
    ) -> BeestatRuntimeData:
        try:
            sync_success_at = self.data.sync_success_at if self.data else None
            metadata_sync_success_at = (
                self.data.metadata_sync_success_at if self.data else None
            )
            if not skip_sync:
                await self._client.async_sync_resource("runtime")
                await self._client.async_sync_resource("thermostat")
                await self._client.async_sync_resource("sensor")
                now = datetime.now(UTC)
                sync_success_at = now
                metadata_sync_success_at = now
            thermostat_rows = await self._client.async_read_id("thermostat")
            sensor_rows = await self._client.async_read_id("sensor")
            thermostat_rows_tuple = _effective_resource_rows(
                thermostat_rows,
                "thermostat_id",
                "id",
            )
            sensor_rows_tuple = _effective_resource_rows(
                sensor_rows,
                "sensor_id",
                "id",
            )
            thermostat_settings: dict[int, ThermostatSettingsSnapshot] = {}
            try:
                ecobee_thermostat_rows = await self._client.async_read_id(
                    "ecobee_thermostat"
                )
            except Exception as err:  # noqa: BLE001 - optional metadata fails closed
                _LOGGER.warning(
                    "Beestat Ecobee settings projection remains unavailable (%s)",
                    exception_fingerprint(err),
                )
            else:
                thermostat_settings = build_thermostat_settings_snapshots(
                    thermostat_rows_tuple,
                    ecobee_thermostat_rows,
                )
            summary_rows_full = True
            summary_window_start = None
            summary_window_end = None
            config = build_beestat_config(
                self.hass,
                thermostat_rows_tuple,
                sensor_rows_tuple,
                entry_runtime_config_data(self._beestat_config_entry),
            )
            if summary_window:
                for _attempt in range(_SUMMARY_TEMPORAL_CONTEXT_ATTEMPTS):
                    query_day = self._local_today()
                    summary_start = self._summary_window_start(
                        config,
                        thermostat_rows_tuple,
                        query_day,
                    )
                    try:
                        rows = await self._client.async_read_runtime_thermostat_summary(
                            summary_start.isoformat(),
                            query_day.isoformat(),
                        )
                    except BeestatAuthError:
                        raise
                    except BeestatApiError:
                        _LOGGER.warning(
                            "Falling back to full Beestat summary status read "
                            "after windowed read failed"
                        )
                        rows = await self._client.async_read_id(
                            "runtime_thermostat_summary"
                        )
                        break

                    if self._local_today() == query_day:
                        summary_rows_full = False
                        summary_window_start = summary_start
                        summary_window_end = query_day
                        break
                else:
                    _LOGGER.info(
                        "Falling back to full Beestat summary status read after "
                        "the local date changed repeatedly during refresh"
                    )
                    rows = await self._client.async_read_id(
                        "runtime_thermostat_summary"
                    )
            else:
                rows = await self._client.async_read_id("runtime_thermostat_summary")
            await self._async_refresh_power_statistics(config, thermostat_rows_tuple)
            data = self._build_runtime_data(
                rows,
                thermostat_rows_tuple,
                sensor_rows_tuple,
                sync_success_at,
                metadata_sync_success_at,
                summary_rows_full,
                summary_window_start,
                summary_window_end,
                evaluated_at=datetime.now(UTC),
                thermostat_settings=thermostat_settings,
            )
        except Exception as err:
            self._async_record_error(err)
            raise

        self._clear_operation_error("refresh")
        return data

    @callback
    def _async_record_error(self, err: Exception, operation: str = "refresh") -> None:
        """Record an error message safe for Home Assistant state."""

        self._operation_errors[operation] = (
            self._client.redact_error(err),
            datetime.now(UTC),
        )
        self._publish_operation_errors()
        self.async_update_listeners()

    @callback
    def _clear_operation_error(self, operation: str) -> None:
        """Clear only the error left by an operation that has now succeeded."""

        self._operation_errors.pop(operation, None)
        self._publish_operation_errors()

    @callback
    def _publish_operation_errors(self) -> None:
        """Expose the newest error among operations not yet recovered."""

        if not self._operation_errors:
            self.last_error = None
            self.last_error_at = None
            return
        self.last_error, self.last_error_at = max(
            self._operation_errors.values(), key=lambda error: error[1]
        )

    def _local_today(self) -> date:
        return datetime.now(UTC).astimezone(self._local_tz).date()

    def _build_cached_runtime_data(
        self, data: BeestatRuntimeData, evaluated_at: datetime
    ) -> BeestatRuntimeData:
        return self._build_runtime_data(
            data.summary_rows,
            data.thermostat_rows,
            data.sensor_rows,
            data.sync_success_at,
            data.metadata_sync_success_at,
            data.summary_rows_full,
            data.summary_window_start,
            data.summary_window_end,
            evaluated_at=evaluated_at,
            fetched_at=data.fetched_at,
            thermostat_settings=data.thermostat_settings,
        )

    def _build_runtime_data(
        self,
        rows: Iterable[dict[str, Any]],
        thermostat_rows: Iterable[dict[str, Any]],
        sensor_rows: Iterable[dict[str, Any]],
        sync_success_at: datetime | None,
        metadata_sync_success_at: datetime | None,
        summary_rows_full: bool,
        summary_window_start: date | None,
        summary_window_end: date | None,
        *,
        evaluated_at: datetime | None = None,
        fetched_at: datetime | None = None,
        thermostat_settings: dict[int, ThermostatSettingsSnapshot] | None = None,
    ) -> BeestatRuntimeData:
        projected_at = evaluated_at or datetime.now(UTC)
        local_tz = self._local_tz
        source_fetched_at = fetched_at or projected_at
        today = projected_at.astimezone(local_tz).date()
        rows_tuple = _effective_summary_rows(rows)
        thermostat_rows_tuple = _effective_resource_rows(
            thermostat_rows,
            "thermostat_id",
            "id",
        )
        sensor_rows_tuple = _effective_resource_rows(
            sensor_rows,
            "sensor_id",
            "id",
        )
        config = build_beestat_config(
            self.hass,
            thermostat_rows_tuple,
            sensor_rows_tuple,
            entry_runtime_config_data(self._beestat_config_entry),
        )
        summaries: dict[int, ThermostatRuntimeSummary] = {}
        sensor_metadata = _build_sensor_metadata(sensor_rows_tuple)
        thermostat_row_by_id = rows_by_thermostat_id(thermostat_rows_tuple)

        for thermostat in config.thermostats:
            thermostat_row = thermostat_row_by_id.get(thermostat.thermostat_id, {})
            thermostat_rows = [
                row
                for row in rows_tuple
                if row_resource_id(row, "thermostat_id") == thermostat.thermostat_id
            ]
            latest_date = latest_iso_date(thermostat_rows)
            lag_days = (today - latest_date).days if latest_date is not None else None
            changed_date, changed_source = self._filter_changed_date(
                thermostat, thermostat_row
            )
            summaries[thermostat.thermostat_id] = ThermostatRuntimeSummary(
                latest_date=latest_date,
                lag_days=max(lag_days, 0) if lag_days is not None else None,
                filter_forecast=build_filter_forecast(
                    thermostat,
                    thermostat_rows,
                    changed_date=changed_date,
                    changed_source=changed_source,
                    today=today,
                    local_tz=local_tz,
                    blower_hours=(
                        self._power_statistics.blower_hours(
                            thermostat.filter_power_entity_id,
                            thermostat.filter_blower_power_w,
                        )
                        if thermostat.filter_power_entity_id
                        else {}
                    ),
                ),
            )

        thermostat_metadata = _build_thermostat_metadata(
            thermostat_row_by_id,
            sensor_metadata,
            projected_at,
            local_tz,
            config.thermostats,
        )
        return BeestatRuntimeData(
            config=config,
            fetched_at=source_fetched_at,
            projected_at=projected_at,
            sync_success_at=sync_success_at,
            metadata_sync_success_at=metadata_sync_success_at,
            summary_rows=rows_tuple,
            summary_rows_full=summary_rows_full,
            summary_window_start=summary_window_start,
            summary_window_end=summary_window_end,
            thermostat_rows=thermostat_rows_tuple,
            sensor_rows=sensor_rows_tuple,
            thermostats=summaries,
            thermostat_metadata=thermostat_metadata,
            sensor_metadata=sensor_metadata,
            thermostat_settings=thermostat_settings or {},
            room_temperature_spreads=_build_room_temperature_spreads(
                self.hass,
                config,
                thermostat_metadata,
                sensor_metadata,
            ),
        )

    async def _async_refresh_power_statistics(
        self,
        config: BeestatConfig,
        thermostat_rows: tuple[dict[str, Any], ...],
    ) -> None:
        """Read furnace power statistics for the days the filter forecast uses."""

        powered = [t for t in config.thermostats if t.filter_power_entity_id]
        if not powered:
            return
        today = self._local_today()
        thermostat_row_by_id = rows_by_thermostat_id(thermostat_rows)
        first_days: dict[str, date] = {}
        for thermostat in powered:
            entity_id = cast(str, thermostat.filter_power_entity_id)
            first = self._filter_first_day(
                thermostat,
                thermostat_row_by_id.get(thermostat.thermostat_id, {}),
                today,
            )
            first_days[entity_id] = min(first, first_days.get(entity_id, first))
        await self._power_statistics.async_refresh(first_days, datetime.now(UTC))

    def _summary_window_start(
        self,
        config: BeestatConfig,
        thermostat_rows: tuple[dict[str, Any], ...],
        today: date,
    ) -> date:
        """Return the earliest summary day needed for native status sensors."""

        thermostat_row_by_id = rows_by_thermostat_id(thermostat_rows)
        return min(
            (
                self._filter_first_day(
                    thermostat,
                    thermostat_row_by_id.get(thermostat.thermostat_id, {}),
                    today,
                )
                for thermostat in config.thermostats
            ),
            default=today - timedelta(days=FILTER_RECENT_RUNTIME_DAYS),
        )

    def _filter_first_day(
        self,
        thermostat: ConfiguredThermostat,
        thermostat_row: dict[str, Any],
        today: date,
    ) -> date:
        """Return the earliest day the filter forecast reads for one thermostat."""

        start = today - timedelta(days=FILTER_RECENT_RUNTIME_DAYS)
        changed_date, _ = self._filter_changed_date(thermostat, thermostat_row)
        return start if changed_date is None else min(start, changed_date)

    @staticmethod
    def _filter_changed_date(
        thermostat: ConfiguredThermostat,
        thermostat_row: dict[str, Any],
    ) -> tuple[date | None, str | None]:
        if thermostat.filter_changed_date is not None:
            return thermostat.filter_changed_date, "home_assistant"
        if changed_date := _beestat_filter_changed_date(thermostat_row):
            return changed_date, "beestat"
        return None, None


def _projection_changed(
    current: BeestatRuntimeData,
    projected: BeestatRuntimeData,
) -> bool:
    """Return whether a cached time projection changes entity-visible state."""

    return (
        current.config != projected.config
        or current.thermostats != projected.thermostats
        or current.thermostat_metadata != projected.thermostat_metadata
    )


def _next_projection_deadline(
    data: BeestatRuntimeData,
    local_tz: ZoneInfo,
    stale_threshold_minutes: int,
) -> datetime:
    """Return the earliest cached schedule, quality, or local-date boundary."""

    projection_at = data.projected_at
    deadlines = [_next_local_midnight(projection_at, local_tz)]
    for metadata in data.thermostat_metadata.values():
        if (
            metadata.next_scheduled_at is not None
            and metadata.next_scheduled_at > projection_at
        ):
            deadlines.append(metadata.next_scheduled_at)
        if metadata.data_end is None:
            continue
        stale_at = _cloud_data_stale_deadline(
            metadata.data_end,
            stale_threshold_minutes,
        )
        if stale_at > projection_at:
            deadlines.append(stale_at)
    return min(deadlines)


def _next_local_midnight(now: datetime, local_tz: ZoneInfo) -> datetime:
    """Return the next local calendar boundary as an absolute UTC instant."""

    local_day = now.astimezone(local_tz).date() + timedelta(days=1)
    return datetime.combine(local_day, time.min, tzinfo=local_tz).astimezone(UTC)


def _build_sensor_metadata(
    rows: tuple[dict[str, Any], ...],
) -> dict[int, SensorMetadata]:
    metadata: dict[int, SensorMetadata] = {}
    for row in rows:
        sensor_id = row_resource_id(row, "sensor_id", "id")
        if sensor_id is None:
            continue
        metadata[sensor_id] = SensorMetadata(
            sensor_id=sensor_id,
            thermostat_id=row_resource_id(row, "thermostat_id"),
            name=string_or_none(row.get("name")),
            identifier=string_or_none(row.get("identifier")),
            sensor_type=string_or_none(row.get("type")),
            in_use=optional_bool(row.get("in_use")),
            inactive=as_bool(row.get("inactive")),
            deleted=as_bool(row.get("deleted")),
        )
    return metadata


def _build_thermostat_metadata(
    thermostat_row_by_id: dict[int, dict[str, Any]],
    sensor_metadata: dict[int, SensorMetadata],
    fetched_at: datetime,
    local_tz: ZoneInfo,
    thermostats: tuple[ConfiguredThermostat, ...],
) -> dict[int, ThermostatMetadata]:
    metadata: dict[int, ThermostatMetadata] = {}
    for thermostat in thermostats:
        row = thermostat_row_by_id.get(thermostat.thermostat_id, {})
        data_begin = parse_source_datetime(row.get("data_begin"))
        data_end = parse_source_datetime(row.get("data_end"))
        eligible_sensors = tuple(
            item
            for item in sensor_metadata.values()
            if item.thermostat_id == thermostat.thermostat_id
            and not item.inactive
            and not item.deleted
        )
        active_sensor_count = (
            None
            if any(item.in_use is None for item in eligible_sensors)
            else sum(item.in_use is True for item in eligible_sensors)
        )
        profiles_by_ref = schedule_profiles_by_ref(row.get("program"))
        current_ref, current_name, current_profile_sensors = _current_profile(
            row, profiles_by_ref=profiles_by_ref
        )
        schedule = _schedule_snapshot(
            row, fetched_at, local_tz, profiles_by_ref=profiles_by_ref
        )
        active_alerts = _active_alerts(row)
        metadata[thermostat.thermostat_id] = ThermostatMetadata(
            data_begin=data_begin,
            data_end=data_end,
            data_lag_minutes=_lag_minutes(fetched_at, data_end),
            current_climate_ref=current_ref,
            current_climate_name=current_name,
            scheduled_climate_ref=schedule["scheduled_ref"],
            scheduled_climate_name=schedule["scheduled_name"],
            next_scheduled_climate_ref=schedule["next_ref"],
            next_scheduled_climate_name=schedule["next_name"],
            next_scheduled_at=schedule["next_at"],
            schedule_profiles=schedule["profiles"],
            active_sensor_count=active_sensor_count,
            active_alert_count=len(active_alerts),
            active_alerts=active_alerts,
            current_profile_sensors=current_profile_sensors,
        )
    return metadata


def _build_room_temperature_spreads(
    hass: HomeAssistant,
    config: BeestatConfig,
    thermostat_metadata: dict[int, ThermostatMetadata],
    sensor_metadata: dict[int, SensorMetadata],
) -> dict[int, RoomTemperatureSpread]:
    """Build profile-aware spreads from identity-proven mapped local sources."""

    target_unit = _canonical_temperature_unit(hass.config.units.temperature_unit)
    metadata_by_identifier: dict[str, list[SensorMetadata]] = {}
    for beestat_sensor in sensor_metadata.values():
        if beestat_sensor.identifier is None:
            continue
        metadata_by_identifier.setdefault(beestat_sensor.identifier.strip(), []).append(
            beestat_sensor
        )
    configured_by_id: dict[int, list[ConfiguredSensor]] = {}
    for sensor in config.sensors:
        configured_by_id.setdefault(sensor.sensor_id, []).append(sensor)

    projections: dict[int, RoomTemperatureSpread] = {}
    for thermostat in config.thermostats:
        thermostat_details = thermostat_metadata.get(thermostat.thermostat_id)
        if thermostat_details is None or not thermostat_details.current_profile_sensors:
            continue
        participants = _unique_profile_sensors(
            thermostat_details.current_profile_sensors
        )
        valid: list[tuple[str, float]] = []
        unavailable: list[str] = []
        participating_names: list[str] = []
        resolved_unit = target_unit
        for participant in participants:
            participant_metadata = _profile_sensor_metadata(
                participant.identifier,
                metadata_by_identifier,
                thermostat.thermostat_id,
            )
            configured = (
                configured_by_id.get(participant_metadata.sensor_id, [])
                if participant_metadata is not None
                else []
            )
            source = configured[0] if len(configured) == 1 else None
            display_name = (
                source.name
                if source is not None
                else participant.name or "Unnamed sensor"
            )
            participating_names.append(display_name)
            if (
                participant_metadata is None
                or participant_metadata.inactive
                or participant_metadata.deleted
                or source is None
                or source.thermostat_id != thermostat.thermostat_id
                or source.temperature_entity_id is None
            ):
                unavailable.append(display_name)
                continue
            state = hass.states.get(source.temperature_entity_id)
            reading = _temperature_state_value(state, resolved_unit)
            if reading is None:
                unavailable.append(display_name)
                continue
            value, source_unit = reading
            if resolved_unit is None:
                resolved_unit = source_unit
            valid.append((source.name, value))

        hottest = max(valid, key=lambda item: item[1]) if valid else None
        coldest = min(valid, key=lambda item: item[1]) if valid else None
        spread = (
            round(hottest[1] - coldest[1], 2)
            if hottest is not None and coldest is not None and len(valid) >= 2
            else None
        )
        projections[thermostat.thermostat_id] = RoomTemperatureSpread(
            value=finite_float_or_none(spread),
            unit=resolved_unit,
            participating_sensor_count=len(participating_names),
            valid_sensor_count=len(valid),
            participating_sensor_names=tuple(participating_names),
            unavailable_sensor_names=tuple(unavailable),
            hottest_sensor_name=hottest[0] if hottest is not None else None,
            coldest_sensor_name=coldest[0] if coldest is not None else None,
        )
    return projections


def _temperature_state_value(
    state: Any,
    target_unit: str | None,
) -> tuple[float, str] | None:
    if state is None:
        return None
    value = finite_float_or_none(getattr(state, "state", None))
    attributes = getattr(state, "attributes", None)
    if (
        not isinstance(attributes, dict)
        or attributes.get("device_class", "temperature") != "temperature"
    ):
        return None
    source_unit = _canonical_temperature_unit(attributes.get("unit_of_measurement"))
    if source_unit is None:
        return None
    value = absolute_temperature_value(value, source_unit)
    if value is None:
        return None
    destination = target_unit or source_unit
    converted = TemperatureConverter.convert(value, source_unit, destination)
    return (
        (converted, destination)
        if converted is not None and isfinite(converted)
        else None
    )


def _canonical_temperature_unit(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().upper().replace(" ", "")
    if normalized in {"°F", "F", "DEGREESF", "FAHRENHEIT"}:
        return "°F"
    if normalized in {"°C", "C", "DEGREESC", "CELSIUS"}:
        return "°C"
    if normalized in {"K", "°K", "KELVIN"}:
        return "K"
    return None


def _unique_profile_sensors(
    values: tuple[ProfileSensorReference, ...],
) -> tuple[ProfileSensorReference, ...]:
    """Deduplicate identity-proven participants without collapsing equal names."""

    unique: list[ProfileSensorReference] = []
    seen_identifiers: set[str] = set()
    for value in values:
        identifier = value.identifier.strip() if value.identifier is not None else None
        if identifier is not None and identifier in seen_identifiers:
            continue
        if identifier is not None:
            seen_identifiers.add(identifier)
        unique.append(value)
    return tuple(unique)


def _profile_sensor_metadata(
    identifier: str | None,
    metadata_by_identifier: dict[str, list[SensorMetadata]],
    thermostat_id: int,
) -> SensorMetadata | None:
    """Resolve one climate capability identifier within its thermostat owner."""

    if identifier is None or not (normalized := identifier.strip()):
        return None
    exact = [
        item
        for item in metadata_by_identifier.get(normalized, [])
        if item.thermostat_id == thermostat_id
    ]
    if len(exact) == 1:
        return exact[0]
    if exact:
        return None
    base, separator, capability = normalized.rpartition(":")
    if not separator or not base or not capability or ":" not in base:
        return None
    candidates = [
        item
        for item in metadata_by_identifier.get(base, [])
        if item.thermostat_id == thermostat_id
    ]
    return candidates[0] if len(candidates) == 1 else None


def _beestat_filter_changed_date(row: dict[str, Any]) -> date | None:
    filters = row.get("filters")
    candidates = _find_changed_dates(filters)
    return max(candidates) if candidates else None


def _find_changed_dates(value: Any) -> list[date]:
    dates: list[date] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if "changed" in str(key).lower() and (
                parsed := parse_iso_date_prefix(item)
            ):
                dates.append(parsed)
            elif isinstance(item, (dict, list)):
                dates.extend(_find_changed_dates(item))
    elif isinstance(value, list):
        for item in value:
            dates.extend(_find_changed_dates(item))
    return dates


def _current_profile(
    row: dict[str, Any],
    *,
    profiles_by_ref: dict[str, ScheduleProfile] | None = None,
) -> tuple[str | None, str | None, tuple[ProfileSensorReference, ...]]:
    program = row.get("program")
    if not isinstance(program, dict):
        return None, None, ()
    current_ref = string_or_none(program.get("currentClimateRef"))
    if profiles_by_ref is None:
        profiles_by_ref = schedule_profiles_by_ref(program)
    if profile := profiles_by_ref.get(current_ref or ""):
        return current_ref, profile.name, profile.sensor_references
    return current_ref, current_ref, ()


def _schedule_snapshot(
    row: dict[str, Any],
    fetched_at: datetime,
    local_tz: ZoneInfo,
    *,
    profiles_by_ref: dict[str, ScheduleProfile] | None = None,
) -> dict[str, Any]:
    program = row.get("program")
    if not isinstance(program, dict):
        return _empty_schedule_snapshot()

    if profiles_by_ref is None:
        profiles_by_ref = schedule_profiles_by_ref(program)
    profiles = tuple(profiles_by_ref.values())
    schedule = program.get("schedule")
    if not _valid_schedule(schedule):
        return {**_empty_schedule_snapshot(), "profiles": profiles}

    tz = _row_timezone(row, local_tz)
    local_now = fetched_at.astimezone(tz)
    scheduled_ref = _schedule_ref(schedule, local_now)
    scheduled_profile = profiles_by_ref.get(scheduled_ref or "")
    next_ref, next_at = _next_schedule_transition(
        schedule,
        local_now,
        scheduled_ref,
    )
    next_profile = profiles_by_ref.get(next_ref or "")
    return {
        "scheduled_ref": scheduled_ref,
        "scheduled_name": _profile_name(scheduled_profile, scheduled_ref),
        "next_ref": next_ref,
        "next_name": _profile_name(next_profile, next_ref),
        "next_at": next_at.astimezone(UTC) if next_at else None,
        "profiles": profiles,
    }


def _empty_schedule_snapshot() -> dict[str, Any]:
    return {
        "scheduled_ref": None,
        "scheduled_name": None,
        "next_ref": None,
        "next_name": None,
        "next_at": None,
        "profiles": (),
    }


def _valid_schedule(value: Any) -> bool:
    if not isinstance(value, list) or len(value) != 7:
        return False
    return all(isinstance(day, list) and len(day) >= 48 for day in value)


def _row_timezone(row: dict[str, Any], fallback: ZoneInfo) -> ZoneInfo:
    for field in ("timezone", "time_zone", "timeZone"):
        value = string_or_none(row.get(field))
        if value is None:
            continue
        try:
            return ZoneInfo(value)
        except ZoneInfoNotFoundError, ValueError:
            continue
    return fallback


def _schedule_ref(schedule: Any, local_time: datetime) -> str | None:
    """Read Ecobee's Monday-first schedule at a local half-hour slot."""

    slot = local_time.hour * 2 + local_time.minute // 30
    return string_or_none(schedule[local_time.weekday()][slot])


def _next_schedule_transition(
    schedule: Any,
    local_now: datetime,
    current_ref: str | None,
) -> tuple[str | None, datetime | None]:
    now_utc = local_now.astimezone(UTC)
    first = local_now.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    # Construct local boundaries, then round-trip both folds through UTC. This
    # skips nonexistent spring slots and retains both actual fall-back instants,
    # including half-hour DST shifts and non-whole-hour UTC offsets.
    candidates: set[datetime] = set()
    for offset in range(9 * 48):
        boundary = first + timedelta(minutes=30 * offset)
        for fold in (0, 1):
            instant = boundary.replace(tzinfo=local_now.tzinfo, fold=fold).astimezone(
                UTC
            )
            if (
                now_utc < instant <= now_utc + timedelta(days=8)
                and instant.astimezone(local_now.tzinfo).replace(tzinfo=None)
                == boundary
            ):
                candidates.add(instant)
    for candidate_utc in sorted(candidates):
        candidate_local = candidate_utc.astimezone(local_now.tzinfo)
        candidate_ref = _schedule_ref(schedule, candidate_local)
        if candidate_ref is not None and candidate_ref != current_ref:
            return candidate_ref, candidate_local
    return None, None


def _profile_name(profile: ScheduleProfile | None, ref: str | None) -> str | None:
    if profile is not None:
        return profile.name
    return ref


def _active_alert_rows(row: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield undismissed, unacknowledged source alerts in their source order."""

    alerts = row.get("alerts")
    if not isinstance(alerts, list):
        return

    for alert in alerts:
        if not isinstance(alert, dict):
            continue
        if as_bool(alert.get("dismissed")):
            continue
        if str(alert.get("acknowledgement", "")).lower() == "acknowledged":
            continue
        yield alert


def _filter_alert_guids(row: dict[str, Any]) -> tuple[str, ...]:
    guids: list[str] = []
    for alert in _active_alert_rows(row):
        if not is_filter_alert(alert):
            continue
        guid = string_or_none(alert.get("guid"))
        if guid is not None:
            guids.append(guid)
    return tuple(dict.fromkeys(guids))


def _active_alerts(row: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    return tuple(
        {
            "code": alert.get("code"),
            "type": alert.get("type"),
            "severity": alert.get("severity"),
            "timestamp": alert.get("timestamp")
            or _join_date_time(alert.get("date"), alert.get("time")),
            "text": alert.get("text"),
        }
        for alert in map(normalize_alert, _active_alert_rows(row))
    )


def _join_date_time(date_value: Any, time_value: Any) -> str | None:
    if not isinstance(date_value, str):
        return None
    if not isinstance(time_value, str):
        return date_value
    return f"{date_value} {time_value}"


def _lag_minutes(now: datetime, then: datetime | None) -> int | None:
    if then is None:
        return None
    return max(round((now - then).total_seconds() / 60), 0)


def cloud_data_stale_threshold_minutes(scan_interval_seconds: int) -> int:
    """Return a lag threshold that permits one normal poll plus source grace."""

    scan_minutes = max((scan_interval_seconds + 59) // 60, 0)
    return max(
        CLOUD_DATA_STALE_MINIMUM_MINUTES,
        scan_minutes + CLOUD_DATA_STALE_GRACE_MINUTES,
    )


def _cloud_data_stale_deadline(
    data_end: datetime,
    threshold_minutes: int,
) -> datetime:
    """Return when rounded cloud lag first exceeds the shared threshold."""

    try:
        return data_end + timedelta(
            minutes=threshold_minutes,
            seconds=30,
            microseconds=1,
        )
    except OverflowError:
        return datetime.max.replace(tzinfo=UTC)


def _effective_resource_rows(
    rows: Iterable[dict[str, Any]],
    *id_fields: str,
) -> tuple[dict[str, Any], ...]:
    """Return one usable resource row per ID, with the last source row effective."""

    effective: dict[int, dict[str, Any]] = {}
    for row in rows:
        row_id = row_resource_id(row, *id_fields)
        if row_id is not None:
            effective[row_id] = row
    return tuple(row for row in effective.values() if not as_bool(row.get("deleted")))


def _effective_summary_rows(
    rows: Iterable[dict[str, Any]],
) -> tuple[dict[str, Any], ...]:
    """Return one usable daily summary per identity, with the last row effective."""

    effective: dict[tuple[int, date], dict[str, Any]] = {}
    for row in rows:
        thermostat_id = row_resource_id(row, "thermostat_id")
        local_day = parse_iso_date_prefix(row.get("date"))
        if thermostat_id is not None and local_day is not None:
            effective[(thermostat_id, local_day)] = row
    return tuple(row for row in effective.values() if not as_bool(row.get("deleted")))
